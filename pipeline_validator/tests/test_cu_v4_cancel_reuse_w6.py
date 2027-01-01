"""Card V4-16 (AT-07) pure-Python unit & negative-control tests.

Verifies:
1. All 4 versioned V4-16 scenario YAMLs under verification/scenarios/w6/.
2. ProgramResidencyManager.tile_live_identities & partial-slot epoch advancement across
   ResetDomain Phase 4 (RESET_DOMAIN) and idempotent TileGroup.reset().
3. AdmissionCoordinator.advance_exec_epochs (partial/full slot, fail-closed rejection).
4. ProgramService stale PROGRAM_INVALIDATE(E) non-eviction of E+1 install.
5. check_v4_cancel_reset_reuse positive acceptance and ALL 13 traceability counterexample
   negative controls (each failing closed with its exact counterexample tag).
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_terminal_credits import check_v4_cancel_reset_reuse
from pipeline_validator.config import HardwareConfig
from pipeline_validator.cosim.admission import AdmissionCoordinator
from pipeline_validator.cosim.cu_budget import _approved_capacity
from pipeline_validator.cosim.program_service import ProgramImage, ProgramService, ProgramServiceError
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.memory.allocator import MemoryInvariantError
from pipeline_validator.runtime.fault_ring import FaultCode, FaultDomain, FaultRecord
from pipeline_validator.runtime.program_table import (
  ProgramIdentity,
  ProgramResidencyManager,
  ResidencyStorage,
)
from pipeline_validator.runtime.reset_domain import ResetDomain, ResetRequest, ResetState
from pipeline_validator.tile_group import TileGroup

W6_SCENARIOS = REPO_ROOT / "hardware/coral_nexus/verification/scenarios/w6"
SCENARIO_FILES = (
  "v4_cancel_reuse_n1.yaml",
  "v4_cancel_reuse_n2.yaml",
  "v4_cancel_reuse_n3.yaml",
  "v4_cancel_reuse_n4_bilateral.yaml",
)


def _valid_report(instances: int = 4) -> dict[str, Any]:
  return {
    "verdict": "PASS",
    "timeout_seen": False,
    "full_tile_rtl": True,
    "same_dut_continuous": True,
    "instances": instances,
    "provider": f"cu_exec_v4_n{instances}",
    "sim_session_ids": {"gen1": "0x55aa1000", "reset": "0x55aa1000", "gen2": "0x55aa1000"},
    "port_reset_called": False,
    "window_edges": {
      "gen1_start": 100,
      "gen1_end": 800,
      "reset_start": 805,
      "reset_end": 950,
      "gen2_start": 960,
      "gen2_end": 2200,
      "total_posedges": 2205,
    },
    "seq_continuity": {
      "t2g_seq_gap_seen": 0,
      "credits_conserved": True,
      "gen1_g2t_ctrl_seq_end": 40,
      "gen2_g2t_ctrl_seq_start": 41,
      "gen1_t2g_ctrl_seq_end": 35,
      "gen2_t2g_ctrl_seq_start": 36,
    },
    "reset_phases": [
      {"phase": "FREEZE_ISSUE", "ack_edge": 820, "run_generation": 1, "evidence_mask": 0, "pending_to_reset": 0},
      {"phase": "CANCEL_UNISSUED", "ack_edge": 840, "run_generation": 1, "evidence_mask": 0, "pending_to_reset": 0},
      {
        "phase": "DRAIN",
        "ack_edge": 860,
        "run_generation": 1,
        "evidence_mask": 0x3F,
        "pending_to_reset": 0,
        "outstanding_at_drain": 0,
      },
      {"phase": "MARK_EVENTS", "ack_edge": 880, "run_generation": 1, "evidence_mask": 0, "pending_to_reset": 0},
      {
        "phase": "INVALIDATE_RESIDENCY",
        "ack_edge": 900,
        "run_generation": 1,
        "evidence_mask": 0,
        "pending_to_reset": 0,
        "rtl_inv_mask": 0x3,
        "py_inv_mask": 0x3,
      },
      {"phase": "REBUILD_CREDIT", "ack_edge": 920, "run_generation": 1, "evidence_mask": 0, "pending_to_reset": 0},
      {"phase": "RESUME_DONE", "ack_edge": 950, "run_generation": 1, "evidence_mask": 0, "pending_to_reset": 0},
    ],
    "gen1_owners": [
      {
        "ctx_slot": 0,
        "ctx_generation": 1,
        "run_generation": 1,
        "accepted": 4,
        "completed": 2,
        "confirmed_cancelled": 2,
        "outstanding": 0,
        "accept_after_freeze": False,
        "false_wake_count": 0,
        "cross_owner_or_gen_obligation": False,
        "first_edge": 120,
        "last_edge": 790,
      }
    ],
    "gen2_owners": [
      {
        "ctx_slot": 0,
        "ctx_generation": 2,
        "run_generation": 2,
        "accepted": 6,
        "completed": 6,
        "confirmed_cancelled": 0,
        "outstanding": 0,
        "accept_after_freeze": False,
        "false_wake_count": 0,
        "cross_owner_or_gen_obligation": False,
        "first_edge": 1000,
        "last_edge": 2180,
      }
    ],
    "move_keys": {"gen1_max": 3, "gen2_min": 4},
    "w1_conservation": {
      "used_pairs_end": 0,
      "used_terminals_end": 0,
      "reserves": 2,
      "releases": 2,
      "peak_pairs": min(2, instances),
      "peak_terminals": 2 * min(2, instances) + 4,
      "double_return_detected": False,
      "last_use_double_return": False,
    },
    "immutability": {"gen1_y_sentinel_intact": True, "ev_done_overwritten": 0},
    "slot_reuse": [
      {
        "gen1_ctx_slot": 0,
        "gen2_ctx_slot": 0,
        "gen1_ctx_generation": 1,
        "gen2_ctx_generation": 2,
        "gen1_frame_generation": 1,
        "gen2_frame_generation": 2,
        "gen1_bank_base": [0, 0, 0, 0],
        "gen2_bank_base": [0, 0, 0, 0],
        "gen1_bank_bytes": [2048, 2048, 2048, 2048],
        "gen2_bank_bytes": [2048, 2048, 2048, 2048],
        "gen1_program_epoch": 5,
        "gen2_program_epoch": 6,
        "invalidated_in_reset": True,
        "gen2_cold_install_verified": True,
      }
    ],
    "late_echoes": {
      "inject_edge": 1100,
      "any_echo_accepted": False,
      "stale_cancels_delta": 1,
      "stale_retires_delta": 1,
      "reset_req_rejects_delta": 1,
      "wire_ev_refused_delta": 1,
      "stale_mem_rsps_delta": 1,
      "stale_bind_rejected": True,
      "group_last_use_rejected_delta": 1,
      "group_reset_ack_rejected_delta": 1,
    },
    "gen2_result": {"bitwise_exact": True, "faults": [], "proto_err": 0, "fatal_code": 0},
    "paired_normal_passive_checked": True,
    "paired_normal_passive_equal": True,
    "cancel_reuse_anchors": {
      "gen1_accept": 120,
      "cancel_trigger": 400,
      "cancel_wire": 405,
      "gen1_settle": 800,
      "reset_phases": {
        "FREEZE_ISSUE": 820,
        "CANCEL_UNISSUED": 840,
        "DRAIN": 860,
        "MARK_EVENTS": 880,
        "INVALIDATE_RESIDENCY": 900,
        "REBUILD_CREDIT": 920,
        "RESUME_DONE": 950,
      },
      "gen2_install_e_plus_1": 980,
      "gen2_admit": 1000,
      "late_echo_inject": 1100,
      "gen2_complete": 2200,
    },
  }


def test_v4_16_scenario_yamls_well_formed() -> None:
  seen_ids = set()
  seen_points: set[str] = set()
  for name in SCENARIO_FILES:
    path = W6_SCENARIOS / name
    assert path.is_file(), f"missing V4-16 scenario {path}"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["schema"] == "cn_v4_cancel_reuse_scenario/v1"
    assert doc["card"] == "V4-16"
    assert doc["at_row"] == "AT-07"
    assert doc["same_dut_continuous"] is True
    assert doc["seven_phase_reset"] is True
    assert doc["forbid_bench_only_or_two_cold_starts"] is True
    assert len(doc["late_echo_boundaries"]) == 8
    seen_ids.add(doc["id"])
    seen_points.update(doc["cancellation_points"])
  assert seen_ids == {
    "cancel_reset_reuse_n1",
    "cancel_reset_reuse_n2",
    "cancel_reset_reuse_n3",
    "cancel_reset_reuse_n4_bilateral",
  }
  assert {
    "pending_or_accepted_move",
    "active_mac",
    "old_am_drain_vtmv",
    "cross_line_split_preload",
    "preload_partial_write",
    "w6_backpressure",
    "inflight_matrix_last_use_receipt",
    "ctx0_first_cancel",
    "ctx1_first_cancel",
    "bilateral_simultaneous_cancel_and_poison",
  } <= seen_points


def test_partial_slot_program_table_and_admission_epoch_sync() -> None:
  """Partial-slot RESET advances ONLY installed Slot A (E->E+1) while keeping uninstalled Slot B at E."""
  cfg = HardwareConfig()
  storage = ResidencyStorage(origin_bytes=0, slot_bytes=4096, slot_count=2, capacity_bytes=8192)
  mgr = ProgramResidencyManager(cfg, storage=storage)
  svc = ProgramService()
  mgr.attach(0, svc)

  img_a = ProgramImage(1, 1, bytes([0x11] * 32), 5, b"\x00" * 64)
  img_b = ProgramImage(2, 1, bytes([0x22] * 32), 5, b"\x00" * 64)
  id_a = mgr.register_image(img_a, slot=0)
  id_b = mgr.register_image(img_b, slot=1)

  # Only Slot A is installed in Gen 1; Slot B stays unloaded.
  dec = mgr.acquire(id_a, 0, holder="t0")
  assert dec.kind == "pending"
  assert mgr.tile_live_identities(0) == {id_a: 5}

  # Set up AdmissionCoordinator with both Slot A and Slot B at epoch 5.
  group = TileGroup(cfg, context_count=2)
  adm = AdmissionCoordinator(group, context_count=2)
  cap = _approved_capacity("cu_c2_n4")
  bud_a = cap.budget(id_a, 5, 2)
  bud_b = cap.budget(id_b, 5, 2)
  from pipeline_validator.cosim.admission import _ExecPrograms

  adm._exec_programs[0] = _ExecPrograms(capacity=cap, budgets={(id_a, 5): bud_a, (id_b, 5): bud_b})

  # Phase 4 RESET_DOMAIN advances ONLY live Slot A (5 -> 6), leaving Slot B at 5.
  adm.advance_exec_epochs(0, {id_a: 6})
  mgr.invalidate_tile(0)
  assert mgr.program_epoch(id_a, 0) == 6
  assert mgr.program_epoch(id_b, 0) == 5
  assert (id_a, 6) in adm._exec_programs[0].budgets
  assert (id_a, 5) not in adm._exec_programs[0].budgets
  assert (id_b, 5) in adm._exec_programs[0].budgets

  # Subsequent idempotent invalidate_group() (as called by TileGroup.reset()) MUST NOT double-bump!
  mgr.invalidate_group()
  assert mgr.program_epoch(id_a, 0) == 6
  assert mgr.program_epoch(id_b, 0) == 5

  # Fail-closed checks on advance_exec_epochs
  with pytest.raises(MemoryInvariantError):
    adm.advance_exec_epochs(0, {id_a: 6})  # non-advancing
  with pytest.raises(MemoryInvariantError):
    adm.advance_exec_epochs(0, {ProgramIdentity(99, 1, bytes([0x99] * 32)): 6})  # unknown identity


def test_reset_domain_phase4_drives_partial_slot_advance() -> None:
  """ResetDomain.step() at RESET_DOMAIN snapshots tile_live_identities and calls advance_exec_epochs."""
  cfg = HardwareConfig()
  group = TileGroup(cfg, context_count=2)
  c = 0
  while not group.profile_controller.initialized:
    group.profile_controller.step(c)
    c += 1
  storage = ResidencyStorage(origin_bytes=0, slot_bytes=4096, slot_count=2, capacity_bytes=8192)
  group.program_table.configure_storage(storage)
  svc = ProgramService()
  group.program_table.attach(0, svc)

  img_a = ProgramImage(1, 1, bytes([0xA1] * 32), 7, b"\x00" * 64)
  img_b = ProgramImage(2, 1, bytes([0xB2] * 32), 7, b"\x00" * 64)
  id_a = group.program_table.register_image(img_a, slot=0)
  id_b = group.program_table.register_image(img_b, slot=1)
  group.program_table.acquire(id_a, 0, holder="t0")

  from pipeline_validator.cosim.admission import _ExecPrograms

  cap = _approved_capacity("cu_c2_n4")
  bud_a = cap.budget(id_a, 7, 2)
  bud_b = cap.budget(id_b, 7, 2)
  group.admission._exec_programs[0] = _ExecPrograms(
    capacity=cap, budgets={(id_a, 7): bud_a, (id_b, 7): bud_b}
  )

  rd = ResetDomain(cfg)
  rec = FaultRecord(code=FaultCode.RESET_DURING_EXECUTION, tile_id=0, desc_id=0)
  rd.begin(ResetRequest(domain=FaultDomain.GROUP, tile_id=-1, fault_record=rec), cycle=10)
  rd.state = ResetState.RESET_DOMAIN
  rd.step(11, group)

  assert group.program_table.program_epoch(id_a, 0) == 8
  assert group.program_table.program_epoch(id_b, 0) == 7
  assert (id_a, 8) in group.admission._exec_programs[0].budgets
  assert (id_a, 7) not in group.admission._exec_programs[0].budgets
  assert (id_b, 7) in group.admission._exec_programs[0].budgets


def test_program_service_stale_invalidate_e_never_evicts_e_plus_1() -> None:
  """Late PROGRAM_INVALIDATE(E) after reset/reinstall at E+1 is rejected and preserves E+1."""
  svc = ProgramService()
  img = ProgramImage(1, 1, bytes([0x33] * 32), 5, b"\x00" * 64)
  svc.register_image(img, hbm_iova=0x1000)

  # Gen 1 arm at epoch 5 -> reset drops record & advances epoch to 6
  svc.handle_install(
    BoundaryMessage(
      "PROGRAM_INSTALL",
      "PROGRAM",
      "G2T",
      {
        "program_id": 1,
        "version": 1,
        "package_hash": img.package_hash,
        "program_epoch": 5,
        "slot": 0,
        "text_bytes": 64,
      },
    )
  )
  svc.reset()

  # Gen 2 arm at epoch 6
  svc.handle_install(
    BoundaryMessage(
      "PROGRAM_INSTALL",
      "PROGRAM",
      "G2T",
      {
        "program_id": 1,
        "version": 1,
        "package_hash": img.package_hash,
        "program_epoch": 6,
        "slot": 0,
        "text_bytes": 64,
      },
    )
  )
  # Stale PROGRAM_INVALIDATE(epoch=5) MUST be rejected and leave epoch-6 install untouched!
  with pytest.raises(ProgramServiceError) as exc_info:
    svc.handle_invalidate(
      BoundaryMessage(
        "PROGRAM_INVALIDATE",
        "PROGRAM",
        "G2T",
        {"program_id": 1, "version": 1, "package_hash": img.package_hash, "program_epoch": 5},
      )
    )
  assert exc_info.value.code == "INVALIDATE_WITHOUT_INSTALL"
  snap = svc.snapshot()
  assert "p1:v1:e6" in snap["installs"]
  assert snap["installs"]["p1:v1:e6"]["invalidating"] is False


def test_checker_positive_accepts_valid_continuous_report() -> None:
  rep = _valid_report(instances=4)
  out = check_v4_cancel_reset_reuse(rep)
  assert out["verdict"] == "PASS"
  assert out["instances"] == 4
  assert out["reset_phases"] == 7


@pytest.mark.parametrize(
  ("counterexample", "mutator"),
  [
    ("bench_only_substitute", lambda r: r.update(full_tile_rtl=False)),
    ("two_cold_starts_stitched", lambda r: r.update(port_reset_called=True)),
    ("timeout_treated_as_reset", lambda r: r.update(timeout_seen=True)),
    ("old_echo_contaminates_new_gen", lambda r: r["gen2_result"].update(bitwise_exact=False)),
    (
      "late_obligation_crosses_owner_or_gen",
      lambda r: r["gen2_owners"][0].update(cross_owner_or_gen_obligation=True),
    ),
    ("duplicate_credit_return", lambda r: r["w1_conservation"].update(double_return_detected=True)),
    ("reset_bypassing_drain", lambda r: r["reset_phases"][2].update(evidence_mask=0x1F)),
    (
      "last_use_receipt_double_return_on_cancel",
      lambda r: r["w1_conservation"].update(last_use_double_return=True),
    ),
    ("unclosed_terminal_credit", lambda r: r["gen1_owners"][0].update(outstanding=1)),
    ("false_wake_on_cancelled_event", lambda r: r["gen1_owners"][0].update(false_wake_count=1)),
    (
      "ctx0_or_ctx1_partial_write_after_cancel",
      lambda r: r["immutability"].update(gen1_y_sentinel_intact=False),
    ),
    ("forged_old_echo_accepted", lambda r: r["late_echoes"].update(stale_cancels_delta=0)),
    ("separate_simulator_instance_restart", lambda r: r["sim_session_ids"].update(gen2="0x99990000")),
  ],
)
def test_checker_rejects_all_13_traceability_counterexamples(counterexample: str, mutator: Any) -> None:
  rep = copy.deepcopy(_valid_report(instances=4))
  mutator(rep)
  with pytest.raises(CaptureError) as exc_info:
    check_v4_cancel_reset_reuse(rep)
  assert counterexample in str(exc_info.value), (
    f"expected {counterexample!r} in error, got {exc_info.value!r}"
  )


def test_checker_rejects_extra_edge_and_mask_violations() -> None:
  # Non-monotonic move_key across Gen 1 -> Gen 2
  rep = copy.deepcopy(_valid_report(4))
  rep["move_keys"] = {"gen1_max": 5, "gen2_min": 5}
  with pytest.raises(CaptureError, match="two_cold_starts_stitched"):
    check_v4_cancel_reset_reuse(rep)

  # EV_DONE overwritten
  rep = copy.deepcopy(_valid_report(4))
  rep["immutability"]["ev_done_overwritten"] = 1
  with pytest.raises(CaptureError, match="ctx0_or_ctx1_partial_write_after_cancel"):
    check_v4_cancel_reset_reuse(rep)

  # Late echo injected before RESUME_DONE
  rep = copy.deepcopy(_valid_report(4))
  rep["late_echoes"]["inject_edge"] = 940
  with pytest.raises(CaptureError, match="reset_bypassing_drain"):
    check_v4_cancel_reset_reuse(rep)

  # RTL vs Python INVALIDATE_RESIDENCY mask mismatch
  rep = copy.deepcopy(_valid_report(4))
  rep["reset_phases"][4]["py_inv_mask"] = 0x1
  with pytest.raises(CaptureError, match="INVALIDATE_RESIDENCY"):
    check_v4_cancel_reset_reuse(rep)

  # Physical Frame bank_base changed across same-slot reuse
  rep = copy.deepcopy(_valid_report(4))
  rep["slot_reuse"][0]["gen2_bank_base"] = [64, 0, 0, 0]
  with pytest.raises(CaptureError, match="physical Frame bank range"):
    check_v4_cancel_reset_reuse(rep)

  # Gen 1 obligation extending past DRAIN ACK
  rep = copy.deepcopy(_valid_report(4))
  rep["gen1_owners"][0]["last_edge"] = 861
  with pytest.raises(CaptureError, match="late_obligation_crosses_owner_or_gen"):
    check_v4_cancel_reset_reuse(rep)

  # Vacuous Gen 2 owner (zero accepted/completed actions)
  rep = copy.deepcopy(_valid_report(4))
  rep["gen2_owners"][0].update(accepted=0, completed=0)
  with pytest.raises(CaptureError, match="vacuous Gen 2 owner"):
    check_v4_cancel_reset_reuse(rep)


def test_checker_partial_slot_reused_slots_count_and_echo7_schema_valid() -> None:
  """CONCERN-2 & BLOCKER-1 regression: reused_slots counts only Gen1->Gen2 reused slots,
  and schema_version=1 / phase_generation=1 receipts exercise stale TaskKey & gen-mismatch guards."""
  from pipeline_validator.cosim import native_cu
  from pipeline_validator.cosim.tile_port import CuLastUseReceipt, TaskKey
  from pipeline_validator.tests.test_cu_admission import _accept, _hold, _start

  for pt in ("cross_line_split_preload", "preload_partial_write", "w6_backpressure"):
    assert pt in native_cu._V4_CANCEL_POINTS

  # Partial-slot report: Slot 0 reused, Slot 1 newly installed in Gen 2 -> reused_slots == 1
  rep = copy.deepcopy(_valid_report(3))
  rep["reset_phases"][4]["rtl_inv_mask"] = 0x1
  rep["reset_phases"][4]["py_inv_mask"] = 0x1
  peer = copy.deepcopy(rep["slot_reuse"][0])
  peer.update(
    reused_from_gen1=False,
    gen1_ctx_slot=1,
    gen2_ctx_slot=1,
    gen1_ctx_generation=0,
    gen2_ctx_generation=0,
    gen1_frame_generation=0,
    gen2_frame_generation=1,
    gen1_bank_base=[0, 0, 0, 0],
    gen1_bank_bytes=[0, 0, 0, 0],
    gen2_program_epoch=peer["gen1_program_epoch"],
    invalidated_in_reset=False,
  )
  rep["slot_reuse"].append(peer)
  out = check_v4_cancel_reset_reuse(rep)
  assert out["verdict"] == "PASS"
  assert out["reused_slots"] == 1
  assert out["total_gen2_slots"] == 2

  # Real AdmissionCoordinator on N=3 with an ACCEPTED Gen-2 ticket
  run, ports = _start(target="cu_c2_n3", pairs=1, grids=1, participants=1)
  adm = run.group.admission
  t2 = _hold(run, ports[0])
  _accept(run, ports[0], t2)
  assert t2.cu_budget is not None and t2.arena_alloc_gen is not None
  snap_before = adm.cu_budget_snapshot(0)

  # Echo #7a: schema_version=1, phase_generation=1 with unknown Gen-1 TaskKey -> strictly "stale"
  g1_key = TaskKey(
    launch_generation=99, root_launch_generation=99, dispatch_ordinal=0, task_id=99, context_handle=0
  )
  r_stale = CuLastUseReceipt(
    schema_version=1,
    task_key=g1_key,
    tile_id=0,
    ctx_slot=t2.ctx_slot,
    ctx_generation=t2.ctx_generation,
    program_epoch=t2.cu_budget.program_epoch,
    frame_generation=t2.arena_alloc_gen,
    phase_generation=1,
    ticket_key=t2.txn_id,
    release_seq=1,
    granted_pairs=1,
    released_pairs=1,
    released_terminal_credits=2,
  )
  assert adm.handle_matrix_last_use(0, r_stale, run.cycle) == "stale"
  assert adm.stats["last_use_stale"] == 1
  assert adm.stats["last_use_rejected"] == 0

  # Echo #7b: schema_version=1, phase_generation=1 with live Gen-2 TaskKey + stale gen -> "rejected"
  r_gen_mismatch = CuLastUseReceipt(
    schema_version=1,
    task_key=t2.key,
    tile_id=0,
    ctx_slot=t2.ctx_slot,
    ctx_generation=t2.ctx_generation + 1,
    program_epoch=t2.cu_budget.program_epoch,
    frame_generation=t2.arena_alloc_gen,
    phase_generation=1,
    ticket_key=t2.txn_id,
    release_seq=1,
    granted_pairs=1,
    released_pairs=1,
    released_terminal_credits=2,
  )
  assert adm.handle_matrix_last_use(0, r_gen_mismatch, run.cycle) == "rejected"
  assert adm.stats["last_use_stale"] == 1
  assert adm.stats["last_use_rejected"] == 1
  assert t2.last_use_locked is False
  assert adm.cu_budget_snapshot(0) == snap_before


def test_checker_r02_mark_self_attestation_and_nonzero_mark_and_wait_guards() -> None:
  """R02: reject self-attested MARK, support verified non-zero MARK, and enforce WAIT/abort/state guards."""
  # 1. Self-attested MARK_EVENTS (`fake_mark`: setting both pending_to_reset and expected_pending_to_reset)
  rep = copy.deepcopy(_valid_report(4))
  rep["reset_phases"][3]["pending_to_reset"] = 2
  rep["reset_phases"][3]["expected_pending_to_reset"] = 2
  with pytest.raises(CaptureError, match="self-attested MARK_EVENTS expected_pending_to_reset"):
    check_v4_cancel_reset_reuse(rep)

  # Even with pending_to_reset == 0, smuggled expected_pending_to_reset is rejected.
  rep = copy.deepcopy(_valid_report(4))
  rep["reset_phases"][3]["expected_pending_to_reset"] = 0
  with pytest.raises(CaptureError, match="self-attested MARK_EVENTS expected_pending_to_reset"):
    check_v4_cancel_reset_reuse(rep)

  # 2. Genuine non-zero MARK_EVENTS passes ONLY when caller supplies reconstructed expected_mark_pending
  #    and Gen-1 owner marked_reset sums to it.
  rep = copy.deepcopy(_valid_report(4))
  rep["reset_phases"][3]["pending_to_reset"] = 2
  rep["gen1_owners"][0]["marked_reset"] = 2
  assert check_v4_cancel_reset_reuse(rep, expected_mark_pending=2)["verdict"] == "PASS"

  # Without matching expected_mark_pending (default 0) -> FAIL.
  with pytest.raises(CaptureError, match="pending_to_reset=2 != expected 0"):
    check_v4_cancel_reset_reuse(rep)

  # With mismatched Gen-1 marked_reset sum -> FAIL.
  rep_bad_sum = copy.deepcopy(rep)
  rep_bad_sum["gen1_owners"][0]["marked_reset"] = 1
  with pytest.raises(CaptureError, match="marked_reset sum=1 != MARK_EVENTS pending_to_reset=2"):
    check_v4_cancel_reset_reuse(rep_bad_sum, expected_mark_pending=2)

  # 3. Gen-2 cancelled/error actions are forbidden.
  rep = copy.deepcopy(_valid_report(4))
  rep["gen2_owners"][0]["completed"] = 5
  rep["gen2_owners"][0]["confirmed_cancelled"] = 1
  with pytest.raises(CaptureError, match="Gen 2 owner has cancelled/error actions"):
    check_v4_cancel_reset_reuse(rep)

  # 4. R02 owner-level WAIT/abort/freeze-state/cross-stream violation flags all fail closed.
  for fld, msg in (
    ("bad_wait_state_count", "WAIT release w6_state"),
    ("missing_wait_count", "missing WAIT release"),
    ("missing_abort_count", "missing closure task_abort"),
    ("bad_terminal_state_count", "terminal state violates freeze boundary"),
    ("terminal_mismatch_count", "cross-stream alloc/terminal/closure mismatch"),
  ):
    rep = copy.deepcopy(_valid_report(4))
    rep["gen1_owners"][0][fld] = 1
    with pytest.raises(CaptureError, match=msg):
      check_v4_cancel_reset_reuse(rep)

  # 5. Invalid replayed_mem_rsp_header (wrong generation or out-of-Gen-1 edge) -> FAIL.
  rep = copy.deepcopy(_valid_report(4))
  rep["late_echoes"]["replayed_mem_rsp_header"] = {
    "edge": 900,
    "txn_id": 1,
    "slice_id": 0,
    "binding_generation": 1,
    "visibility": 0,
    "status": 0,
  }
  with pytest.raises(CaptureError, match="replayed_mem_rsp_header"):
    check_v4_cancel_reset_reuse(rep)
