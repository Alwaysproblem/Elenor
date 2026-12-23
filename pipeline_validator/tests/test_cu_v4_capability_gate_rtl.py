"""Card V4-24 live N=1..4 Hard Capability Blocker Gate RTL suite.

Enforces hard `integrity_verdict == "PASS"` AND `capability_verdict == "PASS"` across:
  1. V4-22 full-pool rotating PRELOAD pipeline (`AT-05a L1`, `AT-05a L2` triple LMD, `AT-05`,
     `AT-02b`) on `N=1, 2, 3, 4` (uninjected) plus single-stimulus causality Controls A-H.
  2. V4-23 concurrent MAC & `FOUR_MAC` (`AT-01 N=1..4 + N=2 refusal`, `AT-02 1+1 / 2+1 sym+asym /
     2+2 FOUR_MAC` uninjected default + Slot Swap + reverse `[1, 0]` + context-scoped backpressure).

Runs parallel-safely under `pytest -n 4` by writing one per-case JSON under
`CAP_OUT_ROOT/cases/<case_id>.json`; call `aggregate_capability_summary()` (or run this file as a
script with `--aggregate`) to materialize and verify `CAP_OUT_ROOT/summary.json`.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
import json
import os
import shutil
import struct
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_multi_check, cu_pipeline_check
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from pipeline_validator.cosim import abi as cn_abi, cu_exec_abi as cu_exec
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests import test_cu_v4_multi_mac_rtl as mm, test_cu_v4_pipeline_rtl as pp
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

CAP_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
CAP_BUILD_ROOT: Path | None = Path(CAP_BUILD_ROOT_ENV) if CAP_BUILD_ROOT_ENV else None
_CAP_OUT_ENV = os.environ.get("CN_CU_V4_CAP_OUT_ROOT")
CAP_OUT_ROOT = (
  Path(_CAP_OUT_ENV)
  if _CAP_OUT_ENV
  else (
    CAP_BUILD_ROOT.parent / "capability_gate"
    if CAP_BUILD_ROOT is not None
    else REPO_ROOT / "out/coral_nexus/V4-24/attempt-001/capability_gate"
  )
)
CAP_LIVE_ROOT = CAP_OUT_ROOT / "pytest_live"
CAP_CASES_ROOT = CAP_OUT_ROOT / "cases"

EXPECTED_CASE_IDS = (
  "pipe_n1_full_pool",
  "pipe_n2_1plus1_full_pool",
  "pipe_n3_2plus1_full_pool",
  "pipe_n4_2plus2_full_pool",
  "pipe_controls_abcd_n1",
  "pipe_controls_abcd_n4",
  "pipe_controls_ef_n1",
  "pipe_controls_ef_n4",
  "pipe_control_g_n1",
  "pipe_control_g_n4",
  "pipe_control_h_n2",
  "pipe_control_h_n4",
  "mac_at01_n1",
  "mac_at01_n2_and_refusal",
  "mac_at01_n3",
  "mac_at01_n4",
  "mac_at02_n2_1plus1",
  "mac_at02_n3_2plus1",
  "mac_at02_n4_2plus2_four_mac",
  "mac_at02_n4_reverse_and_backpressure",
)


def _have_builds(*ns: int) -> bool:
  return CAP_BUILD_ROOT is not None and all(
    (CAP_BUILD_ROOT / f"v4_n{n}/libcn_cosim.so").is_file() for n in ns
  )


def _requires_n(*ns: int) -> pytest.MarkDecorator:
  label = ",".join(f"v4_n{n}" for n in ns)
  reason = (
    "CN_CU_V4_BUILD_ROOT not set (run inside coral-nexus-builder:c002 with CN_CU_V4_BUILD_ROOT=...)"
    if CAP_BUILD_ROOT is None
    else f"Requires {label} builds under {CAP_BUILD_ROOT}"
  )
  return pytest.mark.skipif(not _have_builds(*ns), reason=reason)


def _cap_lib_and_receipt(n: int) -> tuple[Path, str]:
  assert CAP_BUILD_ROOT is not None
  d = CAP_BUILD_ROOT / f"v4_n{n}"
  lib = d / "libcn_cosim.so"
  meta = d / "build_meta.json"
  assert lib.is_file(), f"missing V4-24 library {lib}"
  assert meta.is_file(), f"missing V4-24 build receipt {meta}"
  return lib, hashlib.sha256(meta.read_bytes()).hexdigest()


def _write_case_json(case_id: str, payload: Mapping[str, Any]) -> Path:
  CAP_CASES_ROOT.mkdir(parents=True, exist_ok=True)
  tmp = CAP_CASES_ROOT / f".{case_id}.{os.getpid()}.tmp"
  dst = CAP_CASES_ROOT / f"{case_id}.json"
  tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  tmp.replace(dst)
  return dst


def _assert_pipe_capability_pass(diag: Mapping[str, Any], *, label: str) -> None:
  assert diag["integrity_verdict"] == "PASS", f"{label}: integrity failed: {diag}"
  assert diag["capability_verdict"] == "PASS", (
    f"{label}: capability failed: blockers={diag.get('blockers')} "
    f"l1={diag.get('at05a_l1')} l2={diag.get('at05a_l2')} "
    f"triple={diag.get('per_instance_triple_lmd')} md={diag.get('per_instance_md')}"
  )


def _assert_mac_capability_pass(diag: Mapping[str, Any], *, label: str) -> None:
  assert diag["integrity_verdict"] == "PASS", f"{label}: integrity failed: {diag}"
  assert diag["capability_verdict"] == "PASS", (
    f"{label}: capability failed: blockers={diag.get('blockers')} "
    f"intersection={diag.get('mac_intersection')} four_mac={diag.get('four_mac_capability')}"
  )


# ---------------------------------------------------------------------------
# 1. V4-22 Full-Pool Pipeline Hard Capability Gates (N=1..4, Uninjected)
# ---------------------------------------------------------------------------


@_requires_n(1)
def test_v4_24_cap_pipe_n1_full_pool() -> None:
  work = CAP_LIVE_ROOT / "pipe_n1_full_pool"
  rel_dir, pols = pp._build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
  inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=11, inject_of=True)
  lr = _cap_lib_and_receipt(1)

  results: dict[str, Any] = {}
  for slot in ("A", "B"):
    cap_dir, _launch, _rep = pp._run_v4_uninjected(
      work / f"slot_{slot}",
      rel_dir,
      n=1,
      mode="ctx0",
      slots_by_context={0: slot},
      inputs_by_ctx={0: inp0},
      expected_by_ctx={0: exp0},
      epoch=24101 if slot == "A" else 24102,
      lib_receipt=lr,
    )
    diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
      cap_dir,
      instances=1,
      policies_by_slot=pols,
      slot_by_owner=pp._slot_by_owner_from_window(cap_dir, {0: slot}),
      pool_layout="1",
    )
    _assert_pipe_capability_pass(diag, label=f"pipe_n1_slot_{slot}")
    assert diag["shared_full_pool_grant_window"]
    results[f"slot_{slot}"] = diag
  _write_case_json(
    "pipe_n1_full_pool",
    {
      "case_id": "pipe_n1_full_pool",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": results,
    },
  )


@_requires_n(2)
def test_v4_24_cap_pipe_n2_1plus1_full_pool() -> None:
  work = CAP_LIVE_ROOT / "pipe_n2_1plus1_full_pool"
  rel_dir, pols = pp._build_repo_release(work, 2, {"A": "cu_v4_pipe3_s1_n2.yaml"})
  inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=21, inject_of=True)
  inp1, exp1 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=29, inject_nx=True)
  lr = _cap_lib_and_receipt(2)

  cap_dir, _launch, _rep = pp._run_v4_uninjected(
    work / "rot_010",
    rel_dir,
    n=2,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24201,
    lib_receipt=lr,
  )
  diag_010 = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=2,
    policies_by_slot=pols,
    slot_by_owner=pp._slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="1+1",
  )
  _assert_pipe_capability_pass(diag_010, label="pipe_n2_rot_010")

  inv_doc = copy.deepcopy(yaml.safe_load((H / "kernels/bindings/cu_v4_pipe3_s1_n2.yaml").read_bytes()))
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 0
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][2]["first_group"] = 1
  rel_inv, pols_inv = pp._build_repo_release(work / "inv_build", 2, {"A": inv_doc})
  cap_inv, _l2, _r2 = pp._run_v4_uninjected(
    work / "rot_101",
    rel_inv,
    n=2,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24202,
    lib_receipt=lr,
  )
  diag_101 = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_inv,
    instances=2,
    policies_by_slot=pols_inv,
    slot_by_owner=pp._slot_by_owner_from_window(cap_inv, {0: "A", 1: "B"}),
    pool_layout="1+1_inv101",
  )
  _assert_pipe_capability_pass(diag_101, label="pipe_n2_rot_101")
  _write_case_json(
    "pipe_n2_1plus1_full_pool",
    {
      "case_id": "pipe_n2_1plus1_full_pool",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": {"rot_010": diag_010, "rot_101": diag_101},
    },
  )


@_requires_n(3)
def test_v4_24_cap_pipe_n3_2plus1_full_pool() -> None:
  work = CAP_LIVE_ROOT / "pipe_n3_2plus1_full_pool"
  rel_dir, pols = pp._build_repo_release(
    work, 3, {"A": "cu_v4_pipe3_s2_n3.yaml", "B": "cu_v4_pipe3_s1_n3.yaml"}
  )
  inp0, exp0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=31, inject_of=True)
  inp1, exp1 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=37, inject_nx=True)
  lr = _cap_lib_and_receipt(3)

  cap_dir, _launch, _rep = pp._run_v4_uninjected(
    work / "run",
    rel_dir,
    n=3,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24301,
    lib_receipt=lr,
  )
  diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=3,
    policies_by_slot=pols,
    slot_by_owner=pp._slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="2+1",
  )
  _assert_pipe_capability_pass(diag, label="pipe_n3_2plus1")
  _write_case_json(
    "pipe_n3_2plus1_full_pool",
    {
      "case_id": "pipe_n3_2plus1_full_pool",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": diag,
    },
  )


@_requires_n(4)
def test_v4_24_cap_pipe_n4_2plus2_full_pool() -> None:
  work = CAP_LIVE_ROOT / "pipe_n4_2plus2_full_pool"
  rel_dir, pols = pp._build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
  inp0, exp0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=41, inject_of=True)
  inp1, exp1 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=47, inject_nx=True)
  lr = _cap_lib_and_receipt(4)

  cap_dir, _launch, _rep = pp._run_v4_uninjected(
    work / "run",
    rel_dir,
    n=4,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24401,
    lib_receipt=lr,
  )
  diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=pp._slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="2+2",
  )
  _assert_pipe_capability_pass(diag, label="pipe_n4_2plus2")
  _write_case_json(
    "pipe_n4_2plus2_full_pool",
    {
      "case_id": "pipe_n4_2plus2_full_pool",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": diag,
    },
  )


# ---------------------------------------------------------------------------
# 2. V4-22 Controls A-H Causality Hard Gate (N=1, N=2, N=4)
# ---------------------------------------------------------------------------


def _run_controls_abcd(n: int) -> None:
  work = CAP_LIVE_ROOT / f"pipe_controls_abcd_n{n}"
  lr = _cap_lib_and_receipt(n)
  if n == 1:
    rel_dir, pols = pp._build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
    mode, slots_ctx = "ctx0", {0: "A"}
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=51, inject_of=True)
    inps, exps = {0: inp0}, {0: exp0}
    y0_foff, c0_ev, c1_ev = 6144, 3, 6
  else:
    rel_dir, pols = pp._build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    mode, slots_ctx = "dual", {0: "A", 1: "B"}
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=53, inject_of=True)
    inp1, exp1 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=59, inject_nx=True)
    inps, exps = {0: inp0, 1: inp1}, {0: exp0, 1: exp1}
    y0_foff, c0_ev, c1_ev = 12288, 1, 2

  base_dir, _, _ = pp._run_v4_pair_injected(
    work / "base",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24500 + n * 10,
    lib_receipt=lr,
  )
  base_m = pp._extract_control_milestones(
    base_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev
  )
  results: dict[str, Any] = {}

  ca_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_a",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24501 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_read",
      "action": 0,
      "operand": base_m["a0_last_vle_op_seq"],
      "hold": 250,
    },
    lib_receipt=lr,
  )
  ca_m = pp._extract_control_milestones(ca_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_a"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_read_a0", baseline_metrics=base_m, delayed_metrics=ca_m, min_shift=150
  )

  ctrl_b_hold = max(250, (int(base_m["c2_first_l"]) - int(base_m["c0_operand_release"])) + 300)
  cb_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_b",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24502 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_consume",
      "action": 0,
      "operand": base_m["c0_last_mac_op_seq"],
      "hold": ctrl_b_hold,
    },
    lib_receipt=lr,
  )
  cb_m = pp._extract_control_milestones(cb_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_b"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_consume_c0_mac", baseline_metrics=base_m, delayed_metrics=cb_m, min_shift=150
  )
  results["control_b"]["hold_cycles"] = ctrl_b_hold

  cc_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_c",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24503 + n * 10,
    inject={"kind": "hold_drain", "action": 0, "operand": base_m["c0_last_drain_op_seq"], "hold": 350},
    lib_receipt=lr,
  )
  cc_diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cc_dir,
    instances=n,
    policies_by_slot=pols,
    slot_by_owner=pp._slot_by_owner_from_window(cc_dir, slots_ctx),
    pool_layout="1" if n == 1 else "2+2",
  )
  assert cc_diag["integrity_verdict"] == "PASS"
  if n == 1:
    held_ctx, held_inst, held_lslot = 0, 0, 0
    cc_m = pp._extract_control_milestones(
      cc_dir, n=1, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev
    )
    b_dur, d_dur = base_m["c0_drain_duration"], cc_m["c0_drain_duration"]
  else:
    held = pp._find_held_drain_instance(cc_dir)
    assert held is not None
    held_ctx, held_inst, _cnt, d_dur = held
    base_held = pp._find_held_drain_instance(base_dir)
    assert base_held is not None
    b_dur = base_held[3]
    held_lslot = int(cc_diag["per_instance_triple_lmd"]["by_instance"][str(held_inst)]["logical_slot"])
    cc_m = pp._extract_control_milestones(
      cc_dir,
      n=4,
      ctx_slot=held_ctx,
      y0_foff=y0_foff,
      c0_ev=4 if held_lslot == 1 else 1,
      c1_ev=5 if held_lslot == 1 else 2,
      c2_chain=5 if held_lslot == 1 else 2,
      c2_ev=6 if held_lslot == 1 else 3,
    )
  md_cnt = len(cc_diag["per_instance_md"]["by_instance"][str(held_inst)]["md_edges"])
  results["control_c"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_consume_c0_drain",
    baseline_metrics={"c0_drain_duration": b_dur},
    delayed_metrics={
      "c0_drain_duration": d_dur,
      "md_edges_count": md_cnt,
      "c0_wait_release": cc_m["c0_wait_release"],
      "c2_chain_open": cc_m["c2_chain_open"],
    },
    min_shift=150,
  )

  cd_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_d",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24504 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_write",
      "action": 0,
      "operand": base_m["c0_last_vse_op_seq"],
      "hold": 250,
    },
    lib_receipt=lr,
  )
  cd_m = pp._extract_control_milestones(cd_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_d"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_write_y0", baseline_metrics=base_m, delayed_metrics=cd_m, min_shift=150
  )

  for key, res in results.items():
    assert res["verdict"] == "PASS", f"pipe_controls_abcd_n{n} {key}: {res}"
  _write_case_json(
    f"pipe_controls_abcd_n{n}",
    {
      "case_id": f"pipe_controls_abcd_n{n}",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": results,
    },
  )


@_requires_n(1)
def test_v4_24_cap_pipe_controls_abcd_n1() -> None:
  _run_controls_abcd(1)


@_requires_n(4)
def test_v4_24_cap_pipe_controls_abcd_n4() -> None:
  _run_controls_abcd(4)


def _run_controls_ef(n: int) -> None:
  work = CAP_LIVE_ROOT / f"pipe_controls_ef_n{n}"
  lr = _cap_lib_and_receipt(n)
  if n == 1:
    rel_dir, _pols = pp._build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
    mode, slots_ctx = "ctx0", {0: "A"}
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=61, inject_of=True)
    inps, exps = {0: inp0}, {0: exp0}
    y0_foff, c0_ev, c1_ev, last_y_off = 6144, 3, 6, 1024
  else:
    rel_dir, _pols = pp._build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    mode, slots_ctx = "dual", {0: "A", 1: "B"}
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=67, inject_of=True)
    inp1, exp1 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=71, inject_nx=True)
    inps, exps = {0: inp0, 1: inp1}, {0: exp0, 1: exp1}
    y0_foff, c0_ev, c1_ev, last_y_off = 12288, 1, 2, 2560

  base_dir, _, _ = pp._run_v4_pair_injected(
    work / "base",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24600 + n * 10,
    lib_receipt=lr,
  )
  base_m = pp._extract_control_milestones(
    base_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev
  )

  ce_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_e",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24601 + n * 10,
    inject={
      "kind": "delay_write",
      "ctx_slot": 0,
      "handle": "y",
      "l2_offset": 0,
      "byte_length": 512,
      "edges": 500,
    },
    lib_receipt=lr,
  )
  ce_m = pp._extract_control_milestones(ce_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  res_e = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_write_y0", baseline_metrics=base_m, delayed_metrics=ce_m
  )

  cf_dir, _, _ = pp._run_v4_pair_injected(
    work / "ctrl_f",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=24602 + n * 10,
    inject={
      "kind": "delay_write",
      "ctx_slot": 0,
      "handle": "y",
      "l2_offset": last_y_off,
      "byte_length": 512,
      "edges": 350,
    },
    lib_receipt=lr,
  )
  cf_m = pp._extract_control_milestones(cf_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  res_f = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_write_final_y", baseline_metrics=base_m, delayed_metrics=cf_m, min_shift=200
  )
  assert res_e["verdict"] == "PASS" and res_f["verdict"] == "PASS", (res_e, res_f)
  _write_case_json(
    f"pipe_controls_ef_n{n}",
    {
      "case_id": f"pipe_controls_ef_n{n}",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": {"control_e": res_e, "control_f": res_f},
    },
  )


@_requires_n(1)
def test_v4_24_cap_pipe_controls_ef_n1() -> None:
  _run_controls_ef(1)


@_requires_n(4)
def test_v4_24_cap_pipe_controls_ef_n4() -> None:
  _run_controls_ef(4)


def _run_control_g(n: int) -> None:
  work = CAP_LIVE_ROOT / f"pipe_control_g_n{n}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_24_ctrlg_n{n}"
  rel_dir, _, _ = _build_custom_v4_release(
    work, name, pp._ctrl_g_mlir(name), pp._ctrl_g_asm(name, n), pp._ctrl_g_binding(name, n), n
  )
  inp1, exp1 = pp._make_pipe3_inputs_and_oracle(1, ctx_seed=73, inject_of=True)
  p_extra, _ = pp._make_block_ab(2, ctx_seed=79)
  p_pad, _ = pp._make_block_ab(3, ctx_seed=81)
  inp_full = {"A": inp1["A"] + p_extra + p_pad, "B": inp1["B"]}
  cg_dir, _, _ = pp._run_v4_pair_injected(
    work / "run",
    rel_dir,
    n=n,
    mode="ctx0",
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp_full},
    expected_by_ctx={0: exp1},
    epoch=24700 + n,
    inject={
      "kind": "delay_read",
      "ctx_slot": 0,
      "handle": "a",
      "l2_offset": 1024,
      "byte_length": 1024,
      "edges": 500,
    },
    lib_receipt=_cap_lib_and_receipt(n),
  )
  cg_m = pp._extract_control_milestones(
    cg_dir, n=n, ctx_slot=0, y0_foff=4096, c0_ev=3, c1_ev=3, a2_l2_off=1024
  )
  res = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_read_own_disjoint_a2", baseline_metrics={}, delayed_metrics=cg_m
  )
  assert res["verdict"] == "PASS", res
  _write_case_json(
    f"pipe_control_g_n{n}",
    {
      "case_id": f"pipe_control_g_n{n}",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": res,
    },
  )


@_requires_n(1)
def test_v4_24_cap_pipe_control_g_n1() -> None:
  _run_control_g(1)


@_requires_n(4)
def test_v4_24_cap_pipe_control_g_n4() -> None:
  _run_control_g(4)


def _run_control_h(n: int) -> None:
  work = CAP_LIVE_ROOT / f"pipe_control_h_n{n}"
  if n == 2:
    rel_dir, _ = pp._build_repo_release(work, 2, {"A": "cu_v4_pipe3_s1_n2.yaml"})
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=83, inject_of=True)
    inp1, exp1 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=89, inject_nx=True)
    y0_foff, c0_ev, c1_ev = 6144, 3, 6
    peer_l2_delay, peer_move_key = 2944, (2048, 3072)
  else:
    rel_dir, _ = pp._build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=97, inject_of=True)
    inp1, exp1 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=101, inject_nx=True)
    y0_foff, c0_ev, c1_ev = 12288, 1, 2
    peer_l2_delay, peer_move_key = 6016, (5120, 8192)
  ch_dir, _, _ = pp._run_v4_pair_injected(
    work / "run",
    rel_dir,
    n=n,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24800 + n,
    inject={
      "kind": "delay_read",
      "ctx_slot": 1,
      "handle": "b",
      "l2_offset": peer_l2_delay,
      "byte_length": 128,
      "edges": 3500,
    },
    lib_receipt=_cap_lib_and_receipt(n),
  )
  m0 = pp._extract_control_milestones(ch_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  m1 = pp._extract_control_milestones(ch_dir, n=n, ctx_slot=1, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  peer_mv = m1["in_moves_by_key"][peer_move_key]
  res = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_read_peer_move",
    baseline_metrics={},
    delayed_metrics={
      "peer_move_submit": peer_mv["submit"],
      "own_c0_end_retire": m0["c0_end_retire"],
      "own_c0_wait_release": m0["c0_wait_release"],
      "peer_move_local_close": peer_mv["local_close"],
    },
  )
  assert res["verdict"] == "PASS", res
  _write_case_json(
    f"pipe_control_h_n{n}",
    {
      "case_id": f"pipe_control_h_n{n}",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": res,
    },
  )


@_requires_n(2)
def test_v4_24_cap_pipe_control_h_n2() -> None:
  _run_control_h(2)


@_requires_n(4)
def test_v4_24_cap_pipe_control_h_n4() -> None:
  _run_control_h(4)


# ---------------------------------------------------------------------------
# 3. V4-23 Concurrent MAC & FOUR_MAC Hard Capability Gates (AT-01, AT-02)
# ---------------------------------------------------------------------------


@_requires_n(1)
def test_v4_24_cap_mac_at01_n1() -> None:
  work = CAP_LIVE_ROOT / "mac_at01_n1"
  rel, pol = mm._build_repo_release(work, 1, {"A": "cu_v4_mac_s1_n1.yaml"})
  inp, exp = mm._make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=11, inject_of=True)
  cap, _ = mm._run_v4_live(
    work / "run",
    rel,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp},
    expected_by_ctx={0: exp},
    epoch=24901,
    lib_receipt=_cap_lib_and_receipt(1),
  )
  diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap,
    instances=1,
    policies_by_slot=pol,
    slot_by_owner=mm._slot_by_owner_from_window(cap, {0: "A"}),
    topology="1",
    task_limit=1,
  )
  _assert_mac_capability_pass(diag, label="mac_at01_n1")
  _write_case_json(
    "mac_at01_n1",
    {"case_id": "mac_at01_n1", "integrity_verdict": "PASS", "capability_verdict": "PASS", "results": diag},
  )


@_requires_n(2)
def test_v4_24_cap_mac_at01_n2_and_refusal() -> None:
  work = CAP_LIVE_ROOT / "mac_at01_n2_and_refusal"
  rel2, pol2 = mm._build_repo_release(work, 2, {"A": "cu_v4_mac_s1_n2.yaml"})
  inp2, exp2 = mm._make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=13, inject_nx=True)
  lr2 = _cap_lib_and_receipt(2)
  cap2, _ = mm._run_v4_live(
    work / "run",
    rel2,
    n=2,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp2},
    expected_by_ctx={0: exp2},
    epoch=24902,
    lib_receipt=lr2,
  )
  diag2 = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap2,
    instances=2,
    policies_by_slot=pol2,
    slot_by_owner=mm._slot_by_owner_from_window(cap2, {0: "A"}),
    topology="single_1",
    task_limit=1,
  )
  _assert_mac_capability_pass(diag2, label="mac_at01_n2")

  # Live C-ABI + Python refusal of task_pairs=2 > task_limit=1 on cu_c2_n2
  assert isinstance(rel2, Path)
  cfg_n2_path = H / "configs/cu_c2_n2.yaml"
  cfg_n2 = mm._load_yaml(cfg_n2_path)
  prog_n2 = compile_cu(rel2, "A", cfg_n2_path, cfg_n2, epoch=24909, pins=(0,))
  p0, p1 = prog_n2.projections
  assert p0.v4_commit is not None and p1.v4_commit is not None
  mut_tbl = bytearray(p0.table_bytes)
  struct.pack_into("<Q", mut_tbl, 24, 2)
  mut_tbl_bytes = bytes(mut_tbl)
  bad_commit = copy.copy(p0.v4_commit)
  object.__setattr__(bad_commit, "table", mut_tbl_bytes)
  object.__setattr__(bad_commit, "expected_table_sha256", hashlib.sha256(mut_tbl_bytes).digest())
  bad_p0 = replace(p0, table_bytes=mut_tbl_bytes, v4_commit=bad_commit)
  lib_n2, rsha_n2 = lr2
  abi_n2 = cn_abi.load(lib_n2)
  session = cu_exec.CuExecSession(abi_n2, target=cfg_n2, table_version=4, receipt_sha256=rsha_n2)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  try:
    with pytest.raises(cu_exec.CuExecError) as py_exc:
      session.bind((bad_p0, p1), cfg=begin_cfg)
    assert py_exc.value.code == "EXEC_TASK_QUOTA" and abi_n2._sim is None
    caps = session.negotiate()
    assert session._provider_caps_sha256 is not None
    v4_commits = (bad_commit, p1.v4_commit)
    setups = (cn_abi.CnProgramSetup * 2)()
    v4_pins = (cu_exec._V4Pin * 2)()
    for idx, cmt in enumerate(v4_commits):
      setups[idx] = cu_exec.exec_counted_setup(cmt.identity)
      v4_pins[idx].setup = setups[idx]
      v4_pins[idx].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.expected_table_sha256)
      v4_pins[idx].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.progress_sha256)
      v4_pins[idx].table_bytes = len(cmt.table)
      v4_pins[idx].table_version = cu_exec.EXEC_V4_ABI_VERSION
      v4_pins[idx].reserved0 = 0
      v4_pins[idx].reserved1 = 0
    commit_rows, commit_keep = cu_exec.CuTransport._commit_rows(v4_commits, v4=True)
    begin_cfg.setup_count = 2
    begin_cfg.setups = ctypes.cast(setups, ctypes.POINTER(cn_abi.CnProgramSetup))
    sim_ptr = ctypes.c_void_p()
    bind_rc = int(
      session._bind_fn(
        cu_exec.EXEC_V4_ABI_VERSION,
        ctypes.byref(caps),
        ctypes.sizeof(cu_exec.CnCuExecCapsV1),
        ctypes.byref(begin_cfg),
        ctypes.sizeof(cn_abi.CnBeginCfg),
        commit_rows,
        ctypes.sizeof(cu_exec.CnCuTrustedCommitC),
        v4_pins,
        ctypes.sizeof(cu_exec._V4Pin),
        2,
        ctypes.byref(sim_ptr),
      )
    )
    del commit_keep
    assert bind_rc == cn_abi.CN_OK and sim_ptr.value
    abi_n2._sim = sim_ptr
    envelopes = [
      cu_exec.CuSetupEnvelope(
        cmt.identity,
        body=cmt.policy,
        provider_caps_sha256=session._provider_caps_sha256,
        target_caps_sha256=cmt.target_caps_sha256,
      )
      for cmt in v4_commits
    ]
    env_rows, env_keep = cu_exec.CuTransport._envelope_rows(envelopes)
    v4_uploads = (cu_exec._V4Upload * 2)()
    v4_table_keep: list[Any] = []
    for idx, (env_row, cmt) in enumerate(zip(env_rows, v4_commits, strict=True)):
      buf = (ctypes.c_uint8 * len(cmt.table)).from_buffer_copy(cmt.table)
      v4_table_keep.append(buf)
      v4_uploads[idx].envelope = env_row
      v4_uploads[idx].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      v4_uploads[idx].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.progress_sha256)
      v4_uploads[idx].table_bytes = len(cmt.table)
      v4_uploads[idx].table_version = cu_exec.EXEC_V4_ABI_VERSION
      v4_uploads[idx].reserved0 = 0
      v4_uploads[idx].reserved1 = 0
    attach_rc = int(
      session._attach_fn(
        abi_n2._sim, cu_exec.EXEC_V4_ABI_VERSION, v4_uploads, ctypes.sizeof(cu_exec._V4Upload), 2
      )
    )
    del env_keep, v4_table_keep
    assert attach_rc == cn_abi.CN_ERR_RANGE
    rej_code, rej_name = session.last_reject()
    assert rej_name == "table_exceeds_12008_bytes_or_1501_words_or_count_cap"
    assert int(abi_n2.status().posedge_count) == 0
    refusal = {
      "verdict": "PASS",
      "python_client_reject": py_exc.value.code,
      "cabi_attach_rc": attach_rc,
      "reject_code": rej_code,
      "reject_name": rej_name,
      "posedge_count": 0,
    }
  finally:
    abi_n2.destroy()
  _write_case_json(
    "mac_at01_n2_and_refusal",
    {
      "case_id": "mac_at01_n2_and_refusal",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": {"n2_single_1": diag2, "n2_request_two_vme_rejected": refusal},
    },
  )


def _run_mac_at01_single_2(n: int) -> None:
  work = CAP_LIVE_ROOT / f"mac_at01_n{n}"
  rel, pol = mm._build_repo_release(work, n, {"A": f"cu_v4_mac_s2_n{n}.yaml"})
  inp, exp = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=20 + n, inject_of=True)
  cap, _ = mm._run_v4_live(
    work / "run",
    rel,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp},
    expected_by_ctx={0: exp},
    epoch=24910 + n,
    lib_receipt=_cap_lib_and_receipt(n),
  )
  diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap,
    instances=n,
    policies_by_slot=pol,
    slot_by_owner=mm._slot_by_owner_from_window(cap, {0: "A"}),
    topology="single_2",
    task_limit=2,
  )
  _assert_mac_capability_pass(diag, label=f"mac_at01_n{n}")
  _write_case_json(
    f"mac_at01_n{n}",
    {
      "case_id": f"mac_at01_n{n}",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": diag,
    },
  )


@_requires_n(3)
def test_v4_24_cap_mac_at01_n3() -> None:
  _run_mac_at01_single_2(3)


@_requires_n(4)
def test_v4_24_cap_mac_at01_n4() -> None:
  _run_mac_at01_single_2(4)


@_requires_n(2)
def test_v4_24_cap_mac_at02_n2_1plus1() -> None:
  work = CAP_LIVE_ROOT / "mac_at02_n2_1plus1"
  rel, pol = mm._build_repo_release(work, 2, {"A": "cu_v4_mac_s1_n2.yaml"})
  inp0, exp0 = mm._make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=31, inject_of=True)
  inp1, exp1 = mm._make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=37, inject_nx=True)
  cap, _ = mm._run_v4_live(
    work / "run",
    rel,
    n=2,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24921,
    lib_receipt=_cap_lib_and_receipt(2),
  )
  diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap,
    instances=2,
    policies_by_slot=pol,
    slot_by_owner=mm._slot_by_owner_from_window(cap, {0: "A", 1: "B"}),
    topology="1+1",
    task_limit=1,
  )
  _assert_mac_capability_pass(diag, label="mac_at02_n2_1plus1")
  _write_case_json(
    "mac_at02_n2_1plus1",
    {
      "case_id": "mac_at02_n2_1plus1",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": diag,
    },
  )


@_requires_n(3)
def test_v4_24_cap_mac_at02_n3_2plus1() -> None:
  work = CAP_LIVE_ROOT / "mac_at02_n3_2plus1"
  lr3 = _cap_lib_and_receipt(3)

  rels_sym, pols_sym = mm._build_repo_release(
    work / "sym", 3, {"A": "cu_v4_mac_s2_n3.yaml", "B": "cu_v4_mac_s1_n3.yaml"}
  )
  inp0, exp0 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=41, inject_of=True)
  inp1, exp1 = mm._make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=43, inject_nx=True)
  cap_sym, _ = mm._run_v4_live(
    work / "sym/run",
    rels_sym,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24931,
    lib_receipt=lr3,
  )
  diag_sym = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_sym,
    instances=3,
    policies_by_slot=pols_sym,
    slot_by_owner=mm._slot_by_owner_from_window(cap_sym, {0: "A", 1: "B"}),
    topology="2+1",
    task_limit=2,
  )
  _assert_mac_capability_pass(diag_sym, label="mac_at02_n3_sym")

  rels_asym, pols_asym = mm._build_repo_release(
    work / "asym", 3, {"A": "cu_v4_mac_s2_n3.yaml", "B": "cu_v4_mac_asym_s1_n3.yaml"}
  )
  inp0a, exp0a = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=47, inject_of=True)
  inp1a, exp1a = mm._make_mac_inputs_and_oracle(k_chains=[32, 96], ctx_seed=53, inject_nx=True)
  cap_asym, _ = mm._run_v4_live(
    work / "asym/run",
    rels_asym,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0a, 1: inp1a},
    expected_by_ctx={0: exp0a, 1: exp1a},
    epoch=24932,
    lib_receipt=lr3,
  )
  diag_asym = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_asym,
    instances=3,
    policies_by_slot=pols_asym,
    slot_by_owner=mm._slot_by_owner_from_window(cap_asym, {0: "A", 1: "B"}),
    topology="2+1",
    task_limit=2,
  )
  _assert_mac_capability_pass(diag_asym, label="mac_at02_n3_asym")
  assert diag_asym["dual_am_capacity"]["max_live_am_banks"] >= 4
  conts = diag_asym["dual_am_capacity"]["asymmetric_continuations"]
  assert len(conts) == 1 and conts[0]["continued_after_short_chain"] is True

  _write_case_json(
    "mac_at02_n3_2plus1",
    {
      "case_id": "mac_at02_n3_2plus1",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": {"symmetric_2plus1": diag_sym, "asymmetric_dual_am_2plus1": diag_asym},
    },
  )


@_requires_n(4)
def test_v4_24_cap_mac_at02_n4_2plus2_four_mac() -> None:
  work = CAP_LIVE_ROOT / "mac_at02_n4_2plus2_four_mac"
  rel, pols = mm._build_repo_release(work, 4, {"A": "cu_v4_mac_s2_n4.yaml"})
  inp0, exp0 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=59, inject_of=True)
  inp1, exp1 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=61, inject_nx=True)
  lr4 = _cap_lib_and_receipt(4)

  out_bundle: dict[str, Any] = {}
  for tag, slots_ctx, ep in (
    ("burst_preload_default", {0: "A", 1: "B"}, 24941),
    ("burst_preload_slot_swap", {0: "B", 1: "A"}, 24942),
  ):
    cap, _ = mm._run_v4_live(
      work / tag,
      rel,
      n=4,
      mode="dual",
      pins=[0, 1],
      slots_by_context=slots_ctx,
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=ep,
      lib_receipt=lr4,
    )
    diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
      cap,
      instances=4,
      policies_by_slot=pols,
      slot_by_owner=mm._slot_by_owner_from_window(cap, slots_ctx),
      topology="2+2",
      task_limit=2,
    )
    _assert_mac_capability_pass(diag, label=f"mac_at02_n4_{tag}")
    out_bundle[tag] = diag

  _write_case_json(
    "mac_at02_n4_2plus2_four_mac",
    {
      "case_id": "mac_at02_n4_2plus2_four_mac",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": out_bundle,
    },
  )


@_requires_n(4)
def test_v4_24_cap_mac_at02_n4_reverse_and_backpressure() -> None:
  work = CAP_LIVE_ROOT / "mac_at02_n4_reverse_and_backpressure"
  rel, pols = mm._build_repo_release(work, 4, {"A": "cu_v4_mac_s2_n4.yaml"})
  inp0, exp0 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=83, inject_of=True)
  inp1, exp1 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=89, inject_nx=True)
  lr4 = _cap_lib_and_receipt(4)

  cap_fwd, _ = mm._run_v4_live(
    work / "fwd",
    rel,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24961,
    lib_receipt=lr4,
  )
  diag_fwd = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_fwd,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=mm._slot_by_owner_from_window(cap_fwd, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  _assert_mac_capability_pass(diag_fwd, label="mac_at02_n4_fwd")
  fwd_m = mm._extract_inbound_and_mac_edges(cap_fwd, target_ctx=1, peer_ctx=0)

  cap_rev, _ = mm._run_v4_live(
    work / "rev",
    rel,
    n=4,
    mode="dual",
    pins=[1, 0],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24962,
    lib_receipt=lr4,
  )
  diag_rev = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_rev,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=mm._slot_by_owner_from_window(cap_rev, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  _assert_mac_capability_pass(diag_rev, label="mac_at02_n4_rev")
  ctrl_rev = cu_multi_check.v4_evaluate_multi_control(
    "reverse_submit", baseline_diag=diag_fwd, control_diag=diag_rev
  )
  assert ctrl_rev["verdict"] == "PASS", ctrl_rev

  cap_bp, _ = mm._run_v4_live(
    work / "bp_ctx1",
    rel,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=24963,
    inject={
      "kind": "delay_read",
      "ctx_slot": 1,
      "handle": "b",
      "l2_offset": 8128,
      "byte_length": 64,
      "edges": 3000,
    },
    lib_receipt=lr4,
  )
  with pytest.raises(
    CaptureError, match="artificial_fixed_delay_or_injected_alignment_used_to_sign_capability"
  ):
    cu_multi_check.v4_diagnose_concurrent_mac_capture(
      cap_bp,
      instances=4,
      policies_by_slot=pols,
      slot_by_owner=mm._slot_by_owner_from_window(cap_bp, {0: "A", 1: "B"}),
      topology="2+2",
      injected=False,
      task_limit=2,
    )
  diag_bp = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_bp,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=mm._slot_by_owner_from_window(cap_bp, {0: "A", 1: "B"}),
    topology="2+2",
    injected=True,
    task_limit=2,
  )
  assert diag_bp["integrity_verdict"] == "PASS"
  assert diag_bp["injected_run"] is True and diag_bp["capability_verdict"] == "FAIL"
  bp_m = mm._extract_inbound_and_mac_edges(cap_bp, target_ctx=1, peer_ctx=0)
  ctrl_bp = cu_multi_check.v4_evaluate_multi_control(
    "single_side_backpressure",
    baseline_diag=diag_fwd,
    control_diag=diag_bp,
    baseline_metrics=fwd_m,
    control_metrics={"target_ctx": 1, **bp_m},
    min_shift=150,
  )
  assert ctrl_bp["verdict"] == "PASS", ctrl_bp

  _write_case_json(
    "mac_at02_n4_reverse_and_backpressure",
    {
      "case_id": "mac_at02_n4_reverse_and_backpressure",
      "integrity_verdict": "PASS",
      "capability_verdict": "PASS",
      "results": {
        "forward": diag_fwd,
        "reverse_submit": ctrl_rev,
        "reverse_submit_diag": diag_rev,
        "single_side_backpressure": ctrl_bp,
        "single_side_backpressure_diag": diag_bp,
      },
    },
  )


# ---------------------------------------------------------------------------
# 4. Parallel-Safe Summary Aggregator (merges cases/*.json -> summary.json)
# ---------------------------------------------------------------------------


def aggregate_capability_summary(cap_out_root: Path = CAP_OUT_ROOT) -> dict[str, Any]:
  cases_dir = cap_out_root / "cases"
  cases: dict[str, Any] = {}
  missing: list[str] = []
  failed: list[str] = []
  for cid in EXPECTED_CASE_IDS:
    p = cases_dir / f"{cid}.json"
    if not p.is_file():
      missing.append(cid)
      continue
    doc = json.loads(p.read_text(encoding="utf-8"))
    cases[cid] = doc
    if doc.get("integrity_verdict") != "PASS" or doc.get("capability_verdict") != "PASS":
      failed.append(cid)
  overall = "PASS" if (not missing and not failed) else "FAIL"
  summary = {
    "schema": "cn_v4_24_capability_gate_summary/v1",
    "card_id": "V4-24",
    "signoff_scope": "hard_capability_gate",
    "expected_cases": list(EXPECTED_CASE_IDS),
    "present_count": len(cases),
    "missing_cases": missing,
    "failed_cases": failed,
    "overall_integrity_verdict": overall,
    "overall_capability_verdict": overall,
    "cases": cases,
  }
  out_path = cap_out_root / "summary.json"
  out_path.parent.mkdir(parents=True, exist_ok=True)
  out_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return summary


def main() -> int:
  parser = argparse.ArgumentParser(description="Aggregate V4-24 hard capability gate per-case JSONs.")
  parser.add_argument("--out-root", type=Path, default=CAP_OUT_ROOT)
  args = parser.parse_args()
  summary = aggregate_capability_summary(args.out_root)
  print(
    json.dumps(
      {
        "present_count": summary["present_count"],
        "expected_count": len(EXPECTED_CASE_IDS),
        "missing_cases": summary["missing_cases"],
        "failed_cases": summary["failed_cases"],
        "overall_capability_verdict": summary["overall_capability_verdict"],
      }
    )
  )
  return 0 if summary["overall_capability_verdict"] == "PASS" else 1


if __name__ == "__main__":
  raise SystemExit(main())
