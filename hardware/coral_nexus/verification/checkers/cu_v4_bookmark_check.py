"""Independent offline semantic verifier for V4-27 derived bookmarks (D1, D2, D3).

Strictly independent of producer code (`run_v4_archive.py`,
`cu_v4_derived_trace.extract_raw_capture_facts`) and external archive manifests/witnesses so
`_verify_bookmarks` acts as a real local semantic gate:

- Verdict precedence (`Plan §9.3`): `input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)`.
  - Missing files, missing raw lines, or missing mandatory roster rows -> `INCOMPLETE`.
  - Wrong semantic values, ordering, baseline shift, owner, instance/track, or duplicates -> `FAIL`.
  - Wrong identity, cross-run path substitution, label relabeling, tampered pre-registration,
    symlinks, or stream identity mismatch -> `input_error`.
- D1: Whole-task hold dual anchors (`LAST_USE_WHOLE_TASK_CONTROL*` + `LAST_USE_WHOLE_TASK_PEER_OPEN*`)
  independently verified from `w1_budget.jsonl(.gz)` + `manifest.json`/`window.json` (full 8-tuple
  owner/TaskKey + exact generation + ticket/frame_generation + quota held to blocker `tile_retire` +
  zero early `MATRIX_LAST_USE` + zero sneak peer open + unique earliest peer `tile_phase_open`).
- D2: Four `END_SCOPE` / `END_SCOPE_HELD` anchors independently verified from raw `edges.jsonl(.gz)`,
  `w1_budget.jsonl(.gz)`, `case_index.json`, and admissions (exact C0 `end=1`, `line_index`, `instance`,
  `track`, `owner`, `phase`, `op_seq`, active lease grant; prevents same-edge peer-instance substitution).
- D3: Non-self-reported pre-registered contracts for `ctrl_f_delay_write_final_y_n1/n4` and
  `ctrl_c_hold_c0_drain_n4` (exact target ctx/direction/txn/event, real baseline delta >= min_shift,
  WAIT/OUTPUT_READY and C2 AM0 non-preemption), 11+11 continuous cancel/reset/reuse JSON anchors
  cross-checked against `services.json` AND `boundary.json` (separating boundary handshakes from
  `services.json` aggregate late-echo counters), static null-edge JSON counterexamples, and strict
  generic JSONL checks (instance/track parity, exact generation without 16-bit guessing, cross-run
  protection, anti-relabeling, anti-duplication).
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from hardware.coral_nexus.verification.checkers.cu_v4_derived_contracts import (
  CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
  CONTROLLED_LMD_OBSERVATION_KIND,
  OFFICIAL_ARCHIVE_RUN_CONTRACTS,
  REAL_DUT_LMD_OBSERVATION_KIND,
  verify_ex5_coordinate_bookmarks,
  verify_lmd_adjacent_counterexample,
  verify_real_dut_lmd_adjacent_bookmark,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_TRACE_PROCESSOR_BIN,
  iter_jsonl_lines,
  load_policy_from_path,
  policy_chain_block_map,
  sha256_file,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import REQUIRED_ARCH_ORACLE_CONTRACTS
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (
  CANCEL_PRECAPTURE_SPECS,
  REQUIRED_ARCH_ROW_CONTRACTS,
)

FullOwner = tuple[int, int, int, int, int, int, int, int]
Finding = tuple[str, str]

_FORBIDDEN_HOST_PREFIXES: tuple[str, ...] = ("/home/", "/Users/", "/tmp/", "file:///")
_RE_SINGLE_OWNER = re.compile(r"^ctx(\d+)_gen(\d+)$")
_RE_VME_TRACK = re.compile(r"^VME (\d+) / ")
_RE_BF16_HEX = re.compile(r"^0x[0-9a-fA-F]{4}$")

_CANCEL_RESET_PHASE_ORDER: tuple[str, ...] = (
  "FREEZE_ISSUE",
  "CANCEL_UNISSUED",
  "DRAIN",
  "MARK_EVENTS",
  "INVALIDATE_RESIDENCY",
  "REBUILD_CREDIT",
  "RESUME_DONE",
)
_CANCEL_DRAIN_FULL_MASK = 0x3F
_W1_LIFECYCLE_KINDS: frozenset[str] = frozenset(
  {
    "group_plan",
    "group_admit",
    "group_retire",
    "group_rollback",
    "tile_phase_open",
    "tile_phase_release",
    "tile_retire",
    "tile_matrix_last_use_commit",
  }
)
_STRICT_BOUND_ROLES: frozenset[str] = frozenset(
  {
    "d1_whole_task_hold",
    "d1_whole_task_peer_open",
    "d2_end_scope",
    "d3_ctrl_c",
    "d3_ctrl_f",
    "d3_cancel_reuse",
    "d3_cancel_late_echo",
    "d3_static_ex5_ce",
    "d3_static_backpressure",
    "core_last_use_ex5_mid",
  }
)
_STATIC_EX5_CE_RELPATH = "derived/ex5_counterexamples.json"
_STATIC_AT02A_HOLD_RELPATH = (
  "v4_25/architecture/at02a_v4_quota_and_deadlock_controls/wait_for_future_release.json"
)
_PIPE_CONTROLS_INDEX_RELPATH = "v4_25/architecture/pipe_controls/case_index.json"
_END_SCOPE_INDEX_RELPATH = "v4_25/architecture/repair_p1_05_narrowed_end_scope/case_index.json"


@dataclass(frozen=True)
class OfficialBookmarkSpec:
  """Authoritative pre-registered binding for one official bookmark anchor."""

  bookmark: str
  family: str
  kind: str
  case: str
  mode: str
  run: str
  raw_capture_relpath: str | None
  raw_relpaths: tuple[str, ...]
  role: str
  mandatory: bool = True


@dataclass(frozen=True)
class WholeTaskRunSpec:
  """Pre-registered D1 N=3 whole-task hold control pair."""

  run_id: str
  case: str
  mode: str
  suffix: str
  raw_capture_relpath: str
  instances: int

  @property
  def control_bookmark(self) -> str:
    return f"LAST_USE_WHOLE_TASK_CONTROL{self.suffix}"

  @property
  def peer_open_bookmark(self) -> str:
    return f"LAST_USE_WHOLE_TASK_PEER_OPEN{self.suffix}"


@dataclass(frozen=True)
class PipeControlContract:
  """Non-self-reported pre-registered contract for one D3 pressure control."""

  control_name: str
  run_id: str
  control_kind: str
  instances: int
  target_ctx_slot: int
  baseline_relpath: str
  baseline_capture_relpath: str
  min_shift_floor: int
  bookmark_name: str
  family: str
  kind: str


@dataclass(frozen=True)
class CancelRunSpec:
  """Pre-registered contract for one of the 11 continuous cancel/reset/reuse runs."""

  run_id: str
  case: str
  mode: str
  instances: int
  raw_capture_relpath: str
  is_canonical: bool

  @property
  def reuse_bookmark(self) -> str:
    return "CANCEL_REUSE" if self.is_canonical else f"CANCEL_REUSE/{self.mode}"

  @property
  def late_echo_bookmark(self) -> str:
    return "CANCEL_LATE_ECHO_REJECTED" if self.is_canonical else f"CANCEL_LATE_ECHO_REJECTED/{self.mode}"


@dataclass(frozen=True)
class CaptureAdmissions:
  """Parsed manifest + window admissions for one raw capture directory."""

  manifest_sha256: str
  last_edge: int
  admitted_full_owners: dict[FullOwner, int | None]


@dataclass(frozen=True)
class WholeTaskAnalysis:
  """Independently derived D1 whole-task hold blocker/peer anchors."""

  compressed: str | None
  blocker_owner: FullOwner
  peer_owner: FullOwner
  retire_edge: int
  retire_line: int
  peer_open_edge: int
  peer_open_line: int


@dataclass(frozen=True)
class EndScopeAnalysis:
  """Independently derived D2 narrowed END-scope C0 anchor."""

  compressed: str | None
  target_owner: FullOwner
  edge: int
  raw_line: int
  line_index: int
  instance: int
  phase_generation: int
  op_seq: int


@dataclass(frozen=True)
class OutboundAckRecord:
  """Independently extracted final outbound remote_write_ack for one target owner."""

  owner: FullOwner
  txn_id: str
  submit_edge: int
  local_close_edge: int | None
  remote_ack_edge: int
  remote_ack_line: int
  l2_offset: int | None
  frame_offset: int | None
  terminal_store_edge: int | None
  wait_release_edge: int | None


@dataclass(frozen=True)
class CtrlCDrainAnalysis:
  """Independently extracted C0 drain & C2 AM0 wait metrics for ctrl_c."""

  owner: FullOwner
  instance: int
  c0_chain: int
  c2_chain: int | None
  last_drain_edge: int
  lines_at_last_drain: tuple[int, ...]
  c2_first_mac_edge: int | None
  c2_earliest_am0_edge: int | None
  c0_last_by_chain: dict[int, int]
  c2_first_mac_by_chain: dict[int, int]
  c2_to_c0: dict[int, int]


@dataclass(frozen=True)
class CancelRunAnalysis:
  """Independently authenticated cancel/reset/reuse anchors from services.json + boundary.json."""

  cancel_trigger: int
  late_echo_inject: int


def _stream_relpaths(cap_rel: str, sub_rel: str) -> tuple[str, str]:
  return (f"{cap_rel}/{sub_rel}", f"{cap_rel}/{sub_rel}.gz")


def _build_whole_task_runs() -> dict[str, WholeTaskRunSpec]:
  specs = (
    WholeTaskRunSpec(
      run_id="repair_p2_01_last_use_w1_reclaim/n3_whole_task",
      case="repair_p2_01_last_use_w1_reclaim",
      mode="n3_whole_task",
      suffix="/repair_p2_01_last_use_w1_reclaim",
      raw_capture_relpath="v4_25/architecture/repair_p2_01_last_use_w1_reclaim/n3_whole_task",
      instances=3,
    ),
    WholeTaskRunSpec(
      run_id="profile/control_w1_last_use/n3_whole_task/cold/rep1",
      case="control_w1_last_use",
      mode="n3_whole_task_cold_rep1",
      suffix="",
      raw_capture_relpath="v4_26/profile/runs/control_w1_last_use/n3_whole_task/cold/rep1",
      instances=3,
    ),
  )
  return {s.run_id: s for s in specs}


def _build_pipe_control_contracts() -> dict[str, PipeControlContract]:
  pc_groups = REQUIRED_ARCH_ORACLE_CONTRACTS["pipe_controls"]["groups"]
  n1_g = pc_groups["n1"]
  n4_g = pc_groups["n4"]
  assert "ctrl_c_hold_c0_drain_n4" in n4_g["controls"]
  assert "ctrl_f_delay_write_final_y_n1" in n1_g["controls"]
  assert "ctrl_f_delay_write_final_y_n4" in n4_g["controls"]
  n1_base = str(n1_g["baseline_row"])
  n4_base = str(n4_g["baseline_row"])
  specs = (
    PipeControlContract(
      control_name="ctrl_c_hold_c0_drain_n4",
      run_id="pipe_controls/ctrl_c_hold_c0_drain_n4",
      control_kind="hold_consume_c0_drain",
      instances=int(n4_g["instances"]),
      target_ctx_slot=0,
      baseline_relpath=f"architecture/{n4_base}/full_pool",
      baseline_capture_relpath=f"v4_25/architecture/{n4_base}/full_pool",
      min_shift_floor=150,
      bookmark_name="LMD_DELAYED_DRAIN_AM0_WAIT",
      family="LMD_DELAYED_DRAIN_AM0_WAIT",
      kind="counterexample",
    ),
    PipeControlContract(
      control_name="ctrl_f_delay_write_final_y_n1",
      run_id="pipe_controls/ctrl_f_delay_write_final_y_n1",
      control_kind="delay_write_final_y",
      instances=int(n1_g["instances"]),
      target_ctx_slot=0,
      baseline_relpath=f"architecture/{n1_base}/full_pool",
      baseline_capture_relpath=f"v4_25/architecture/{n1_base}/full_pool",
      min_shift_floor=200,
      bookmark_name="Y_VISIBLE_ACK_DELAYED",
      family="Y_VISIBLE_ACK_DELAYED",
      kind="counterexample",
    ),
    PipeControlContract(
      control_name="ctrl_f_delay_write_final_y_n4",
      run_id="pipe_controls/ctrl_f_delay_write_final_y_n4",
      control_kind="delay_write_final_y",
      instances=int(n4_g["instances"]),
      target_ctx_slot=0,
      baseline_relpath=f"architecture/{n4_base}/full_pool",
      baseline_capture_relpath=f"v4_25/architecture/{n4_base}/full_pool",
      min_shift_floor=200,
      bookmark_name="Y_VISIBLE_ACK_DELAYED",
      family="Y_VISIBLE_ACK_DELAYED",
      kind="counterexample",
    ),
  )
  return {s.control_name: s for s in specs}


def _build_cancel_runs() -> dict[str, CancelRunSpec]:
  out: dict[str, CancelRunSpec] = {}
  canonical = "cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison"
  for cdir, cp_map in CANCEL_PRECAPTURE_SPECS.items():
    for cp, cspec in cp_map.items():
      rid = f"{cdir}/{cp}"
      out[rid] = CancelRunSpec(
        run_id=rid,
        case=cdir,
        mode=cp,
        instances=int(cspec["instances"]),
        raw_capture_relpath=f"v4_25/architecture/{cdir}/{cp}",
        is_canonical=(rid == canonical),
      )
  assert len(out) == 11, f"expected 11 cancel runs, got {len(out)}"
  return out


OFFICIAL_WHOLE_TASK_RUNS: dict[str, WholeTaskRunSpec] = _build_whole_task_runs()
OFFICIAL_PIPE_CONTROL_CONTRACTS: dict[str, PipeControlContract] = _build_pipe_control_contracts()
OFFICIAL_PIPE_CONTROL_BY_RUN: dict[str, PipeControlContract] = {
  c.run_id: c for c in OFFICIAL_PIPE_CONTROL_CONTRACTS.values()
}
OFFICIAL_CANCEL_RUNS: dict[str, CancelRunSpec] = _build_cancel_runs()
OFFICIAL_END_SCOPE_LEGS: dict[str, tuple[str, str, str, bool]] = {
  "baseline": ("END_SCOPE/baseline", "END_SCOPE", "positive", False),
  "related_store_held": ("END_SCOPE_HELD", "END_SCOPE_HELD", "counterexample", False),
  "disjoint_p_delayed": ("END_SCOPE/disjoint_p_delayed", "END_SCOPE", "positive", False),
  "peer_ctx1_move_delayed": ("END_SCOPE/peer_ctx1_move_delayed", "END_SCOPE", "positive", True),
}


def _build_official_bookmark_specs() -> tuple[OfficialBookmarkSpec, ...]:
  specs: list[OfficialBookmarkSpec] = []

  def _add(
    *,
    bookmark: str,
    family: str,
    kind: str,
    case: str,
    mode: str,
    run: str,
    cap_rel: str | None,
    raw_relpaths: tuple[str, ...],
    role: str,
    mandatory: bool = True,
  ) -> None:
    specs.append(
      OfficialBookmarkSpec(
        bookmark=bookmark,
        family=family,
        kind=kind,
        case=case,
        mode=mode,
        run=run,
        raw_capture_relpath=cap_rel,
        raw_relpaths=raw_relpaths,
        role=role,
        mandatory=mandatory,
      )
    )

  # 1. D1: 2 whole-task runs x 2 paired anchors = 4 mandatory bookmarks
  for wt in OFFICIAL_WHOLE_TASK_RUNS.values():
    w1_rels = _stream_relpaths(wt.raw_capture_relpath, "passive/probe/w1_budget.jsonl")
    _add(
      bookmark=wt.control_bookmark,
      family="LAST_USE_COUNTEREXAMPLE",
      kind="counterexample",
      case=wt.case,
      mode=wt.mode,
      run=wt.run_id,
      cap_rel=wt.raw_capture_relpath,
      raw_relpaths=w1_rels,
      role="d1_whole_task_hold",
    )
    _add(
      bookmark=wt.peer_open_bookmark,
      family="LAST_USE_COUNTEREXAMPLE",
      kind="counterexample",
      case=wt.case,
      mode=wt.mode,
      run=wt.run_id,
      cap_rel=wt.raw_capture_relpath,
      raw_relpaths=w1_rels,
      role="d1_whole_task_peer_open",
    )

  # 2. D2: 4 narrowed END scope legs = 4 mandatory bookmarks
  for leg, (bm_name, fam, kind, _is_peer) in OFFICIAL_END_SCOPE_LEGS.items():
    rid = f"repair_p1_05_narrowed_end_scope/{leg}"
    cap = f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{leg}"
    _add(
      bookmark=bm_name,
      family=fam,
      kind=kind,
      case="repair_p1_05_narrowed_end_scope",
      mode=leg,
      run=rid,
      cap_rel=cap,
      raw_relpaths=_stream_relpaths(cap, "passive/edges.jsonl"),
      role="d2_end_scope",
    )

  # 3. D3 pressure controls: ctrl_c (n4) + ctrl_f (n1, n4) = 3 mandatory bookmarks
  for pc in OFFICIAL_PIPE_CONTROL_CONTRACTS.values():
    cap = f"v4_25/architecture/pipe_controls/{pc.control_name}"
    if pc.control_kind == "hold_consume_c0_drain":
      rels = _stream_relpaths(cap, "passive/probe/stall_and_am.jsonl")
      role = "d3_ctrl_c"
    else:
      rels = _stream_relpaths(cap, "passive/probe/mfe_w6.jsonl")
      role = "d3_ctrl_f"
    _add(
      bookmark=pc.bookmark_name,
      family=pc.family,
      kind=pc.kind,
      case="pipe_controls",
      mode=pc.control_name,
      run=pc.run_id,
      cap_rel=cap,
      raw_relpaths=rels,
      role=role,
    )

  # 4. D3 cancel/reset/reuse JSON anchors: 11 CANCEL_REUSE + 11 CANCEL_LATE_ECHO_REJECTED = 22 mandatory
  for cr in OFFICIAL_CANCEL_RUNS.values():
    svc_rel = (f"{cr.raw_capture_relpath}/passive/services.json",)
    _add(
      bookmark=cr.reuse_bookmark,
      family="CANCEL_REUSE",
      kind="positive",
      case=cr.case,
      mode=cr.mode,
      run=cr.run_id,
      cap_rel=cr.raw_capture_relpath,
      raw_relpaths=svc_rel,
      role="d3_cancel_reuse",
    )
    _add(
      bookmark=cr.late_echo_bookmark,
      family="CANCEL_LATE_ECHO_REJECTED",
      kind="counterexample",
      case=cr.case,
      mode=cr.mode,
      run=cr.run_id,
      cap_rel=cr.raw_capture_relpath,
      raw_relpaths=svc_rel,
      role="d3_cancel_late_echo",
    )

  # 5. D3 static / null-edge JSON counterexamples (2 mandatory + LMD_STITCHED_ONLY handled as paired choice)
  _add(
    bookmark="EX5_WRONG_TRANSPOSE_AND_ROUNDING_FIRST_DIFF",
    family="EX5_COUNTEREXAMPLE",
    kind="counterexample",
    case="cu_n4_matmul_add_matmul",
    mode="dual",
    run="cu_n4_matmul_add_matmul/dual",
    cap_rel=None,
    raw_relpaths=(_STATIC_EX5_CE_RELPATH,),
    role="d3_static_ex5_ce",
  )
  _add(
    bookmark="LAST_USE_RECEIPT_BACKPRESSURE_HOLD",
    family="LAST_USE_COUNTEREXAMPLE",
    kind="counterexample",
    case="at02a_v4_quota_and_deadlock_controls",
    mode="wait_for_future_release",
    run="at02a_v4_quota_and_deadlock_controls",
    cap_rel=None,
    raw_relpaths=(_STATIC_AT02A_HOLD_RELPATH,),
    role="d3_static_backpressure",
  )
  # Controlled synthetic LMD_STITCHED_ONLY (mandatory unless real-DUT LMD_STITCHED_ONLY present)
  _add(
    bookmark="LMD_STITCHED_ONLY",
    family="LMD_STITCHED_ONLY",
    kind="counterexample",
    case="lmd_adjacent_controlled_counterexample",
    mode="t_only_LM_t_plus_1_only_MD",
    run="controlled_lmd_adjacent_t_lm_t1_md",
    cap_rel=None,
    raw_relpaths=(CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,),
    role="d3_lmd_stitched",
    mandatory=False,
  )
  _add(
    bookmark="LMD_STITCHED_ONLY",
    family="LMD_STITCHED_ONLY",
    kind="counterexample",
    case="triple_lmd_n4_2plus2",
    mode="full_pool",
    run="triple_lmd_n4_2plus2/full_pool",
    cap_rel="v4_25/architecture/triple_lmd_n4_2plus2/full_pool",
    raw_relpaths=_stream_relpaths(
      "v4_25/architecture/triple_lmd_n4_2plus2/full_pool", "passive/probe/stall_and_am.jsonl"
    ),
    role="d3_lmd_stitched",
    mandatory=False,
  )

  # 6. Core positive & diagnostic JSONL anchors from the 108-run roster
  fm_cap = "v4_25/architecture/four_mac_n4_2plus2/default_2plus2"
  fm_rels = _stream_relpaths(fm_cap, "passive/probe/stall_and_am.jsonl")
  _add(
    bookmark="FOUR_MAC",
    family="FOUR_MAC",
    kind="positive",
    case="four_mac_n4_2plus2",
    mode="default_2plus2",
    run="four_mac_n4_2plus2/default_2plus2",
    cap_rel=fm_cap,
    raw_relpaths=fm_rels,
    role="core_four_mac",
  )
  _add(
    bookmark="FOUR_MAC_PARTIAL_GRANT",
    family="FOUR_MAC_PARTIAL_GRANT",
    kind="counterexample",
    case="four_mac_n4_2plus2",
    mode="default_2plus2",
    run="four_mac_n4_2plus2/default_2plus2",
    cap_rel=fm_cap,
    raw_relpaths=fm_rels,
    role="core_four_mac_partial",
  )

  for tcase, n_inst in (
    ("triple_lmd_n1", 1),
    ("triple_lmd_n2_1plus1", 2),
    ("triple_lmd_n3_2plus1", 3),
    ("triple_lmd_n4_2plus2", 4),
  ):
    rid = f"{tcase}/full_pool"
    cap = f"v4_25/architecture/{tcase}/full_pool"
    st_rels = _stream_relpaths(cap, "passive/probe/stall_and_am.jsonl")
    for inst_i in range(n_inst):
      _add(
        bookmark=f"LMD/{inst_i}",
        family=f"LMD/{inst_i}",
        kind="positive",
        case=tcase,
        mode="full_pool",
        run=rid,
        cap_rel=cap,
        raw_relpaths=st_rels,
        role="core_lmd",
      )
    if tcase in ("triple_lmd_n1", "triple_lmd_n4_2plus2"):
      _add(
        bookmark="Y_VISIBLE" if tcase == "triple_lmd_n4_2plus2" else f"Y_VISIBLE/{rid}",
        family="Y_VISIBLE",
        kind="positive",
        case=tcase,
        mode="full_pool",
        run=rid,
        cap_rel=cap,
        raw_relpaths=_stream_relpaths(cap, "passive/probe/mfe_w6.jsonl"),
        role="core_y_visible",
      )
    if tcase == "triple_lmd_n4_2plus2":
      for diag_name in ("LMD_NONADJACENT_PAIRWISE_ONLY", "LMD_WRONG_INSTANCE"):
        _add(
          bookmark=diag_name,
          family=diag_name,
          kind="counterexample",
          case=tcase,
          mode="full_pool",
          run=rid,
          cap_rel=cap,
          raw_relpaths=st_rels,
          role="core_lmd_diag",
          mandatory=False,
        )

  # Formal 20 examples Y_VISIBLE + LAST_USE + LAST_USE_EX5_MID_PHASE_NO_RELEASE
  for ex in (
    "cu_n4_pow",
    "cu_n4_matmul",
    "cu_n4_matmul_kloop",
    "cu_n4_matmul_relu",
    "cu_n4_matmul_add_matmul",
  ):
    for mode in ("ctx0", "ctx1", "dual", "slot_swap"):
      rid = f"{ex}/{mode}"
      cap = f"v4_25/runs/{ex}/{mode}"
      _add(
        bookmark=f"Y_VISIBLE/{rid}",
        family="Y_VISIBLE",
        kind="positive",
        case=ex,
        mode=mode,
        run=rid,
        cap_rel=cap,
        raw_relpaths=_stream_relpaths(cap, "passive/probe/mfe_w6.jsonl"),
        role="core_y_visible",
      )
      if (ex == "cu_n4_matmul_relu" and mode in ("ctx0", "ctx1", "dual")) or (
        ex == "cu_n4_matmul_add_matmul" and mode == "dual"
      ):
        w1_rels = _stream_relpaths(cap, "passive/probe/w1_budget.jsonl")
        _add(
          bookmark=f"LAST_USE/{rid}",
          family="LAST_USE",
          kind="positive",
          case=ex,
          mode=mode,
          run=rid,
          cap_rel=cap,
          raw_relpaths=w1_rels,
          role="core_last_use",
        )
        if ex == "cu_n4_matmul_add_matmul" and mode == "dual":
          _add(
            bookmark="LAST_USE_EX5_MID_PHASE_NO_RELEASE",
            family="LAST_USE_COUNTEREXAMPLE",
            kind="counterexample",
            case=ex,
            mode=mode,
            run=rid,
            cap_rel=cap,
            raw_relpaths=w1_rels,
            role="core_last_use_ex5_mid",
          )

  # Positive N=3 LAST_USE runs
  _add(
    bookmark="LAST_USE",
    family="LAST_USE",
    kind="positive",
    case="repair_p2_01_last_use_w1_reclaim",
    mode="n3_peer_wake",
    run="repair_p2_01_last_use_w1_reclaim/n3_peer_wake",
    cap_rel="v4_25/architecture/repair_p2_01_last_use_w1_reclaim/n3_peer_wake",
    raw_relpaths=_stream_relpaths(
      "v4_25/architecture/repair_p2_01_last_use_w1_reclaim/n3_peer_wake", "passive/probe/w1_budget.jsonl"
    ),
    role="core_last_use",
  )
  _add(
    bookmark="LAST_USE/profile/control_w1_last_use/n3_last_use/cold/rep1",
    family="LAST_USE",
    kind="positive",
    case="control_w1_last_use",
    mode="n3_last_use_cold_rep1",
    run="profile/control_w1_last_use/n3_last_use/cold/rep1",
    cap_rel="v4_26/profile/runs/control_w1_last_use/n3_last_use/cold/rep1",
    raw_relpaths=_stream_relpaths(
      "v4_26/profile/runs/control_w1_last_use/n3_last_use/cold/rep1", "passive/probe/w1_budget.jsonl"
    ),
    role="core_last_use",
  )
  return tuple(specs)


OFFICIAL_BOOKMARK_SPECS: tuple[OfficialBookmarkSpec, ...] = _build_official_bookmark_specs()
SPEC_BY_RUN_BOOKMARK: dict[tuple[str, str], OfficialBookmarkSpec] = {
  (s.run, s.bookmark): s for s in OFFICIAL_BOOKMARK_SPECS
}
SPECS_BY_RUN: dict[str, tuple[OfficialBookmarkSpec, ...]] = {}
SPECS_BY_BOOKMARK: dict[str, tuple[OfficialBookmarkSpec, ...]] = {}
_tmp_by_run: dict[str, list[OfficialBookmarkSpec]] = defaultdict(list)
_tmp_by_bm: dict[str, list[OfficialBookmarkSpec]] = defaultdict(list)
for _sp in OFFICIAL_BOOKMARK_SPECS:
  _tmp_by_run[_sp.run].append(_sp)
  _tmp_by_bm[_sp.bookmark].append(_sp)
for _k, _v in _tmp_by_run.items():
  SPECS_BY_RUN[_k] = tuple(_v)
for _k, _v in _tmp_by_bm.items():
  SPECS_BY_BOOKMARK[_k] = tuple(_v)

_RUN_ID_BY_CAP_REL: dict[str, str] = {
  str(v["raw_capture_relpath"]): k for k, v in OFFICIAL_ARCHIVE_RUN_CONTRACTS.items()
}
_STATIC_JSON_SPEC_BY_PATH: dict[str, OfficialBookmarkSpec] = {
  _STATIC_EX5_CE_RELPATH: SPEC_BY_RUN_BOOKMARK[
    ("cu_n4_matmul_add_matmul/dual", "EX5_WRONG_TRANSPOSE_AND_ROUNDING_FIRST_DIFF")
  ],
  _STATIC_AT02A_HOLD_RELPATH: SPEC_BY_RUN_BOOKMARK[
    ("at02a_v4_quota_and_deadlock_controls", "LAST_USE_RECEIPT_BACKPRESSURE_HOLD")
  ],
}
REQUIRED_BOOKMARK_FAMILIES: tuple[str, ...] = (
  "FOUR_MAC",
  "LMD/0",
  "LMD/1",
  "LMD/2",
  "LMD/3",
  "EX5/TK",
  "END_SCOPE",
  "LAST_USE",
  "CANCEL_REUSE",
  "Y_VISIBLE",
)
REQUIRED_COUNTEREXAMPLE_FAMILIES: tuple[str, ...] = (
  "FOUR_MAC_PARTIAL_GRANT",
  "LMD_STITCHED_ONLY",
  "LMD_DELAYED_DRAIN_AM0_WAIT",
  "EX5_COUNTEREXAMPLE",
  "END_SCOPE_HELD",
  "LAST_USE_COUNTEREXAMPLE",
  "CANCEL_LATE_ECHO_REJECTED",
  "Y_VISIBLE_ACK_DELAYED",
)


# ---------------------------------------------------------------------------
# Strict low-level parsers (zero bool-as-int, zero 16-bit generation guessing)
# ---------------------------------------------------------------------------
def _is_exact_int(val: Any) -> TypeGuard[int]:
  return isinstance(val, int) and not isinstance(val, bool)


def _parse_nonneg_int(val: Any) -> int | None:
  if val is None or isinstance(val, bool):
    return None
  if isinstance(val, int):
    return val if val >= 0 else None
  if isinstance(val, str):
    s = val.strip()
    if not s:
      return None
    try:
      out = int(s, 16) if s.startswith(("0x", "0X")) else int(s, 10)
    except ValueError:
      return None
    return out if out >= 0 else None
  return None


def _parse_owner_pair(obj: Any) -> tuple[int, int] | None:
  if not isinstance(obj, Mapping):
    return None
  ctx = _parse_nonneg_int(obj.get("ctx_slot"))
  gen = _parse_nonneg_int(obj.get("ctx_generation"))
  if ctx is None or gen is None:
    return None
  return (ctx, gen)


def _parse_full_owner(obj: Any) -> FullOwner | None:
  if not isinstance(obj, Mapping):
    return None
  ctx = _parse_nonneg_int(obj.get("ctx_slot"))
  gen = _parse_nonneg_int(obj.get("ctx_generation"))
  tile_id = _parse_nonneg_int(obj.get("tile_id", 0))
  tk = obj.get("task_key")
  if ctx is None or gen is None or tile_id is None or not isinstance(tk, Mapping):
    return None
  lg = _parse_nonneg_int(tk.get("launch_generation"))
  rlg = _parse_nonneg_int(tk.get("root_launch_generation"))
  disp = _parse_nonneg_int(tk.get("dispatch_ordinal"))
  tid = _parse_nonneg_int(tk.get("task_id"))
  ch = _parse_nonneg_int(tk.get("context_handle"))
  if lg is None or rlg is None or disp is None or tid is None or ch is None:
    return None
  return (tile_id, ctx, gen, lg, rlg, disp, tid, ch)


def _task_key_from_mapping(m: Mapping[str, Any]) -> tuple[int, int, int, int, int] | None:
  lg = _parse_nonneg_int(m.get("launch_generation"))
  rlg = _parse_nonneg_int(m.get("root_launch_generation"))
  disp = _parse_nonneg_int(m.get("dispatch_ordinal"))
  tid = _parse_nonneg_int(m.get("task_id"))
  ch = _parse_nonneg_int(m.get("context_handle"))
  if lg is None or rlg is None or disp is None or tid is None or ch is None:
    return None
  return (lg, rlg, disp, tid, ch)


def _fmt_owner(ctx: int, gen: int) -> str:
  return f"ctx{ctx}_gen{gen}"


def _norm_hex_id(val: Any) -> str | None:
  iv = _parse_nonneg_int(val)
  return hex(iv) if iv is not None else None


def _is_valid_relpath(rel: str) -> bool:
  if not rel or rel.startswith("/") or ".." in Path(rel).parts:
    return False
  return not any(p in rel for p in _FORBIDDEN_HOST_PREFIXES)


def _official_run_for_raw_file(rfile: str) -> str | None:
  """Map a raw file under `<official_cap_rel>/passive/...` back to its official run_id."""
  marker = "/passive/"
  pos = rfile.find(marker)
  if pos <= 0:
    return None
  cap_rel = rfile[:pos]
  return _RUN_ID_BY_CAP_REL.get(cap_rel)


def _expected_compressed_for_path(rfile: str) -> str | None:
  return "gzip" if rfile.endswith(".gz") else None


# ---------------------------------------------------------------------------
# Cached per-verification context (zero duplicate full-file loads)
# ---------------------------------------------------------------------------
class _BookmarkCheckContext:
  """Scoped per-call caches for independent raw capture and JSON verification."""

  def __init__(
    self, root: Path, *, require_all_families: bool, trace_processor_bin: Path | None = None
  ) -> None:
    self.root = root
    self.root_res = root.resolve()
    self.require_all_families = require_all_families
    self.tp_bin = DEFAULT_TRACE_PROCESSOR_BIN if trace_processor_bin is None else trace_processor_bin
    self.sha_cache: dict[str, str] = {}
    self._json_cache: dict[str, tuple[Any, Finding | None]] = {}
    self._adm_cache: dict[str, tuple[CaptureAdmissions | None, list[Finding]]] = {}
    self._wt_cache: dict[str, tuple[WholeTaskAnalysis | None, list[Finding]]] = {}
    self._es_cache: dict[str, tuple[EndScopeAnalysis | None, list[Finding]]] = {}
    self._mfe_out_cache: dict[tuple[str, int], tuple[OutboundAckRecord | None, list[Finding]]] = {}
    self._ctrl_c_cache: dict[tuple[str, int], tuple[CtrlCDrainAnalysis | None, list[Finding]]] = {}
    self._cancel_cache: dict[str, tuple[CancelRunAnalysis | None, list[Finding]]] = {}

  def resolve_regular_file(self, rel: str, label: str) -> tuple[Path | None, Finding | None]:
    if not _is_valid_relpath(rel):
      return None, ("input_error", f"{label}: invalid or forbidden path {rel!r}")
    fp = self.root / rel
    if fp.is_symlink():
      return None, ("input_error", f"{label}: symlink forbidden: {rel}")
    if not fp.exists():
      return None, ("INCOMPLETE", f"{label}: missing required file {rel}")
    if not fp.is_file():
      return None, ("input_error", f"{label}: not a regular file: {rel}")
    st = os.lstat(fp)
    if not stat.S_ISREG(st.st_mode):
      return None, ("input_error", f"{label}: non-regular file mode: {rel}")
    if not fp.resolve().is_relative_to(self.root_res):
      return None, ("input_error", f"{label}: path escapes archive root: {rel}")
    return fp, None

  def file_sha256(self, rel: str, fp: Path) -> str:
    got = self.sha_cache.get(rel)
    if got is None:
      got = sha256_file(fp)
      self.sha_cache[rel] = got
    return got

  def load_json_mapping(self, rel: str, label: str) -> tuple[Mapping[str, Any] | None, Finding | None]:
    cached = self._json_cache.get(rel)
    if cached is not None:
      obj, err = cached
      if err is not None:
        return None, (err[0], f"{label}: {err[1]}")
      if not isinstance(obj, Mapping):
        return None, ("FAIL", f"{label}: expected JSON object in {rel}")
      return obj, None
    fp, path_err = self.resolve_regular_file(rel, label)
    if path_err is not None or fp is None:
      return None, path_err
    try:
      doc = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      self._json_cache[rel] = (None, ("FAIL", f"malformed JSON {rel}: {exc}"))
      return None, ("FAIL", f"{label}: malformed JSON {rel}: {exc}")
    self._json_cache[rel] = (doc, None)
    if not isinstance(doc, Mapping):
      return None, ("FAIL", f"{label}: expected JSON object in {rel}")
    return doc, None

  def resolve_stream_rel(self, cap_rel: str, sub_rel: str, label: str) -> tuple[str | None, Finding | None]:
    plain = f"{cap_rel}/{sub_rel}"
    gz = f"{plain}.gz"
    for cand in (plain, gz):
      fp = self.root / cand
      if fp.is_symlink():
        return None, ("input_error", f"{label}: symlink forbidden for stream {cand}")
      if fp.exists():
        _rfp, err = self.resolve_regular_file(cand, label)
        if err is not None:
          return None, err
        return cand, None
    return None, ("INCOMPLETE", f"{label}: missing required stream {plain}(.gz)")

  def load_capture_admissions(
    self, cap_rel: str, label: str
  ) -> tuple[CaptureAdmissions | None, list[Finding]]:
    cached = self._adm_cache.get(cap_rel)
    if cached is not None:
      return cached[0], list(cached[1])
    errs: list[Finding] = []
    man_rel = f"{cap_rel}/passive/manifest.json"
    win_rel = f"{cap_rel}/passive/window.json"
    man_fp, man_err = self.resolve_regular_file(man_rel, f"{label}.manifest")
    if man_err is not None or man_fp is None:
      res: tuple[CaptureAdmissions | None, list[Finding]] = (None, [man_err or ("INCOMPLETE", man_rel)])
      self._adm_cache[cap_rel] = res
      return res
    man_doc, man_jerr = self.load_json_mapping(man_rel, f"{label}.manifest")
    win_doc, win_jerr = self.load_json_mapping(win_rel, f"{label}.window")
    if man_jerr is not None:
      errs.append(man_jerr)
    if win_jerr is not None:
      errs.append(win_jerr)
    if man_doc is None or win_doc is None:
      res = (None, errs)
      self._adm_cache[cap_rel] = res
      return res

    man_sha = self.file_sha256(man_rel, man_fp)
    last_edge = 0
    st = win_doc.get("status")
    st0 = st.get("0") if isinstance(st, Mapping) else None
    if isinstance(st0, Mapping) and _is_exact_int(st0.get("posedge_count")):
      last_edge = int(st0["posedge_count"])
    if last_edge <= 0:
      svc_rel = f"{cap_rel}/passive/services.json"
      if (self.root / svc_rel).is_file():
        svc_doc, _ = self.load_json_mapping(svc_rel, f"{label}.services")
        we = svc_doc.get("window_edges") if isinstance(svc_doc, Mapping) else None
        if isinstance(we, Mapping) and _is_exact_int(we.get("total_posedges")):
          last_edge = int(we["total_posedges"])
    if last_edge <= 0:
      errs.append(("INCOMPLETE", f"{label}: missing valid posedge_count/last_edge in {win_rel}"))

    admitted: dict[FullOwner, int | None] = {}
    for src_name, src_doc in (("manifest", man_doc), ("window", win_doc)):
      adms = src_doc.get("admissions")
      if adms is None:
        continue
      if not isinstance(adms, Sequence) or isinstance(adms, (str, bytes)):
        errs.append(("FAIL", f"{label}: malformed admissions in {src_name}"))
        continue
      for adm in adms:
        if not isinstance(adm, Mapping):
          errs.append(("FAIL", f"{label}: non-mapping admission entry in {src_name}"))
          continue
        f_ow = _parse_full_owner(adm.get("owner"))
        if f_ow is None:
          continue
        fgen = adm.get("frame_generation")
        fgen_int = int(fgen) if _is_exact_int(fgen) else None
        if f_ow in admitted and admitted[f_ow] is not None and fgen_int is not None:
          if admitted[f_ow] != fgen_int:
            errs.append(
              (
                "FAIL",
                f"{label}: conflicting frame_generation for admitted owner {f_ow}: "
                f"{admitted[f_ow]} vs {fgen_int}",
              )
            )
        elif f_ow not in admitted or admitted[f_ow] is None:
          admitted[f_ow] = fgen_int

    if not admitted:
      errs.append(("INCOMPLETE", f"{label}: missing admitted full owners in {man_rel}/{win_rel}"))

    out = CaptureAdmissions(manifest_sha256=man_sha, last_edge=last_edge, admitted_full_owners=admitted)
    res = (out if not errs else None, errs)
    self._adm_cache[cap_rel] = res
    return res

  def verify_stream_header(
    self, hdr: Mapping[str, Any], manifest_sha256: str | None, *, expected_instances: int | None, label: str
  ) -> list[Finding]:
    errs: list[Finding] = []
    if expected_instances is not None and "instances" in hdr:
      got_n = hdr.get("instances")
      if not _is_exact_int(got_n) or got_n != expected_instances:
        errs.append(
          (
            "input_error",
            f"{label}: stream header instances={got_n!r} != pre-registered {expected_instances}",
          )
        )
    if manifest_sha256 is not None:
      got_rid = hdr.get("run_identity_digest")
      if not isinstance(got_rid, str) or got_rid != manifest_sha256:
        errs.append(
          (
            "input_error",
            f"{label}: stream header run_identity_digest {got_rid!r} != manifest sha256 "
            f"{manifest_sha256!r} (cross-run stream swap)",
          )
        )
    return errs


# ---------------------------------------------------------------------------
# D1: Independent whole-task hold verifier (blocker tile_retire + peer open)
# ---------------------------------------------------------------------------
def _analyze_whole_task_capture(
  ctx: _BookmarkCheckContext, wt: WholeTaskRunSpec, raw_file: str
) -> tuple[WholeTaskAnalysis | None, list[Finding]]:
  cache_k = f"{wt.run_id}|{raw_file}"
  cached = ctx._wt_cache.get(cache_k)
  if cached is not None:
    return cached[0], list(cached[1])

  label = f"D1({wt.run_id})"
  adm, adm_errs = ctx.load_capture_admissions(wt.raw_capture_relpath, label)
  if adm is None:
    res: tuple[WholeTaskAnalysis | None, list[Finding]] = (None, adm_errs)
    ctx._wt_cache[cache_k] = res
    return res

  fp, path_err = ctx.resolve_regular_file(raw_file, label)
  if path_err is not None or fp is None:
    res = (None, [path_err or ("INCOMPLETE", f"{label}: missing {raw_file}")])
    ctx._wt_cache[cache_k] = res
    return res

  if len(adm.admitted_full_owners) < 2:
    res = (
      None,
      [
        (
          "FAIL",
          f"{label}: whole-task hold requires >=2 distinct admitted full owners, "
          f"got {len(adm.admitted_full_owners)}",
        )
      ],
    )
    ctx._wt_cache[cache_k] = res
    return res

  errs: list[Finding] = []
  total_terminals: int | None = None
  prev_line = -1
  prev_seq = -1
  ordered_dut: list[dict[str, Any]] = []
  by_owner_kind: dict[tuple[FullOwner, str], list[dict[str, Any]]] = defaultdict(list)
  all_phase_opens: list[dict[str, Any]] = []
  saw_header = False

  for ln, raw in iter_jsonl_lines(fp):
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping):
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} non-object JSONL row"))
      break
    if ln == 1:
      saw_header = True
      errs.extend(
        ctx.verify_stream_header(obj, adm.manifest_sha256, expected_instances=wt.instances, label=label)
      )
      continue
    if obj.get("event") == "end" or obj.get("trailer") is True or obj.get("complete") is True:
      continue
    if "event_kind" not in obj:
      continue

    ek = obj.get("event_kind")
    if not isinstance(ek, str) or not ek.strip():
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} missing event_kind"))
      continue
    if "last_use" in ek.lower():
      errs.append(
        ("FAIL", f"{label}: {raw_file}:{ln} forbidden early MATRIX_LAST_USE event {ek!r} in whole-task run")
      )
      continue
    lu_locked = _parse_nonneg_int(obj.get("last_use_locked", 0))
    if lu_locked is None or lu_locked != 0:
      errs.append(
        ("FAIL", f"{label}: {raw_file}:{ln} forbidden last_use_locked={obj.get('last_use_locked')!r}")
      )
      continue

    seq = obj.get("seq")
    if not _is_exact_int(seq) or seq < 0:
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} invalid seq={seq!r}"))
      continue
    if ln <= prev_line or seq <= prev_seq:
      errs.append(
        (
          "FAIL",
          f"{label}: {raw_file}:{ln} non-monotonic W1 order "
          f"(line {ln}<={prev_line} or seq {seq}<={prev_seq})",
        )
      )
      continue
    prev_line = ln
    prev_seq = seq

    rp = obj.get("reserved_pairs")
    fp_cnt = obj.get("free_pairs")
    rt = obj.get("reserved_terminals")
    ft = obj.get("free_terminals")
    if not (
      _is_exact_int(rp)
      and _is_exact_int(fp_cnt)
      and _is_exact_int(rt)
      and _is_exact_int(ft)
      and rp >= 0
      and fp_cnt >= 0
      and rt >= 0
      and ft >= 0
    ):
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} invalid pair/terminal budget counters"))
      continue
    if rp + fp_cnt != wt.instances:
      errs.append(
        ("FAIL", f"{label}: {raw_file}:{ln} pair conservation violated ({rp}+{fp_cnt} != {wt.instances})")
      )
      continue
    term_sum = rt + ft
    if term_sum <= 0:
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} invalid terminal sum {rt}+{ft}"))
      continue
    if total_terminals is None:
      total_terminals = term_sum
    elif term_sum != total_terminals:
      errs.append(
        (
          "FAIL",
          f"{label}: {raw_file}:{ln} terminal conservation violated ({term_sum} != {total_terminals})",
        )
      )
      continue

    raw_edge = obj.get("edge")
    edge_int: int | None = None
    if raw_edge is not None:
      if not _is_exact_int(raw_edge) or not (1 <= raw_edge <= adm.last_edge):
        errs.append(
          ("FAIL", f"{label}: {raw_file}:{ln} out-of-range edge={raw_edge!r} (max {adm.last_edge})")
        )
        continue
      edge_int = raw_edge

    rec: dict[str, Any] = {
      "seq": seq,
      "raw_line": ln,
      "event_kind": ek,
      "edge": edge_int,
      "reserved_pairs": rp,
      "free_pairs": fp_cnt,
      "reserved_terminals": rt,
      "free_terminals": ft,
    }
    if edge_int is not None:
      ordered_dut.append(rec)

    if ek in _W1_LIFECYCLE_KINDS:
      f_ow = _parse_full_owner(obj.get("owner"))
      if f_ow is None or f_ow not in adm.admitted_full_owners:
        errs.append(
          (
            "FAIL",
            f"{label}: {raw_file}:{ln} lifecycle event {ek!r} has missing or unadmitted full_owner "
            f"{obj.get('owner')!r}",
          )
        )
        continue
      tkey = _parse_nonneg_int(obj.get("ticket_key"))
      if tkey is None:
        errs.append(("FAIL", f"{label}: {raw_file}:{ln} lifecycle event {ek!r} missing valid ticket_key"))
        continue
      if ek.startswith("tile_") and edge_int is None:
        errs.append(("FAIL", f"{label}: {raw_file}:{ln} DUT event {ek!r} missing integer edge"))
        continue
      rec["full_owner"] = f_ow
      rec["ticket_key"] = tkey
      by_owner_kind[(f_ow, ek)].append(rec)
      if ek == "tile_phase_open":
        all_phase_opens.append(rec)

  if not saw_header or not ordered_dut:
    errs.append(("INCOMPLETE", f"{label}: {raw_file} missing header or DUT W1 events"))
  if errs:
    res = (None, errs)
    ctx._wt_cache[cache_k] = res
    return res

  owner_life: dict[FullOwner, dict[str, Any]] = {}
  for f_ow, exp_fgen in adm.admitted_full_owners.items():
    admits = by_owner_kind.get((f_ow, "group_admit"), [])
    if len(admits) != 1:
      errs.append(("FAIL", f"{label}: owner {f_ow} expected exactly 1 group_admit, got {len(admits)}"))
      continue
    admit_ev = admits[0]
    admit_tkey = int(admit_ev["ticket_key"])
    rollbacks = {int(rb["ticket_key"]) for rb in by_owner_kind.get((f_ow, "group_rollback"), [])}
    if admit_tkey in rollbacks:
      errs.append(("FAIL", f"{label}: owner {f_ow} ticket 0x{admit_tkey:x} was rolled back"))
      continue
    plans = [p for p in by_owner_kind.get((f_ow, "group_plan"), []) if int(p["ticket_key"]) == admit_tkey]
    if not plans or not any(int(p["seq"]) < int(admit_ev["seq"]) for p in plans):
      errs.append(("FAIL", f"{label}: owner {f_ow} missing group_plan before group_admit"))
      continue
    g_rets = by_owner_kind.get((f_ow, "group_retire"), [])
    if len(g_rets) != 1 or int(g_rets[0]["ticket_key"]) != admit_tkey:
      errs.append(("FAIL", f"{label}: owner {f_ow} expected single group_retire matching ticket"))
      continue
    t_rets = by_owner_kind.get((f_ow, "tile_retire"), [])
    if len(t_rets) != 1:
      errs.append(("FAIL", f"{label}: owner {f_ow} expected exactly 1 tile_retire, got {len(t_rets)}"))
      continue
    t_ret_ev = t_rets[0]
    if exp_fgen is not None and int(t_ret_ev["ticket_key"]) != exp_fgen:
      errs.append(
        (
          "FAIL",
          f"{label}: owner {f_ow} tile_retire ticket_key={t_ret_ev['ticket_key']} "
          f"!= admitted frame_generation={exp_fgen}",
        )
      )
      continue
    opens = by_owner_kind.get((f_ow, "tile_phase_open"), [])
    rels = by_owner_kind.get((f_ow, "tile_phase_release"), [])
    if not opens or len(opens) != len(rels):
      errs.append(
        ("FAIL", f"{label}: owner {f_ow} unbalanced phase open/release ({len(opens)} vs {len(rels)})")
      )
      continue
    prev_s = int(admit_ev["seq"])
    prev_e = 0
    order_ok = True
    for op_ev, rl_ev in zip(opens, rels, strict=True):
      if not (prev_s < int(op_ev["seq"]) < int(rl_ev["seq"]) < int(t_ret_ev["seq"])):
        errs.append(("FAIL", f"{label}: owner {f_ow} out-of-order phase seq vs admit/retire"))
        order_ok = False
        break
      if not (prev_e < int(op_ev["edge"]) < int(rl_ev["edge"]) < int(t_ret_ev["edge"])):
        errs.append(("FAIL", f"{label}: owner {f_ow} out-of-order phase edge vs retire"))
        order_ok = False
        break
      prev_s = int(rl_ev["seq"])
      prev_e = int(rl_ev["edge"])
    if not order_ok:
      continue
    if not (int(t_ret_ev["seq"]) < int(g_rets[0]["seq"])):
      errs.append(("FAIL", f"{label}: owner {f_ow} tile_retire does not precede group_retire"))
      continue
    owner_life[f_ow] = {
      "admit": admit_ev,
      "ticket": admit_tkey,
      "opens": opens,
      "rels": rels,
      "tile_retire": t_ret_ev,
      "group_retire": g_rets[0],
    }

  if errs:
    res = (None, errs)
    ctx._wt_cache[cache_k] = res
    return res

  candidates: list[tuple[FullOwner, FullOwner]] = []
  for blocker_ow, b_life in owner_life.items():
    first_open_a = b_life["opens"][0]
    last_rel_a = b_life["rels"][-1]
    ret_a = b_life["tile_retire"]
    g_ret_a = b_life["group_retire"]
    admit_a = b_life["admit"]

    held_rp = int(last_rel_a["reserved_pairs"])
    held_fp = int(last_rel_a["free_pairs"])
    held_rt = int(last_rel_a["reserved_terminals"])
    held_ft = int(last_rel_a["free_terminals"])
    if held_rp <= 0 or held_rt <= 0:
      continue
    if int(first_open_a["reserved_pairs"]) < held_rp or int(admit_a["reserved_pairs"]) <= 0:
      continue
    open_seq_a = int(first_open_a["seq"])
    rel_seq_a = int(last_rel_a["seq"])
    ret_seq_a = int(ret_a["seq"])
    ret_edge_a = int(ret_a["edge"])

    quota_held = True
    for dev in ordered_dut:
      dseq = int(dev["seq"])
      if open_seq_a <= dseq < ret_seq_a:
        if int(dev["reserved_pairs"]) < held_rp or int(dev["reserved_terminals"]) < held_rt:
          quota_held = False
          break
      if rel_seq_a <= dseq < ret_seq_a:
        if int(dev["free_pairs"]) > held_fp or int(dev["free_terminals"]) > held_ft:
          quota_held = False
          break
    if not quota_held:
      continue
    if not (
      int(ret_a["reserved_pairs"]) < held_rp
      and int(ret_a["free_pairs"]) > held_fp
      and int(ret_a["reserved_terminals"]) < held_rt
      and int(ret_a["free_terminals"]) > held_ft
    ):
      continue

    open_edge_a = int(first_open_a["edge"])
    sneak_open = any(
      op["full_owner"] != blocker_ow
      and ((open_seq_a <= int(op["seq"]) <= ret_seq_a) or (open_edge_a <= int(op["edge"]) <= ret_edge_a))
      for op in all_phase_opens
    )
    if sneak_open:
      continue

    sub_opens = [
      op
      for op in all_phase_opens
      if op["full_owner"] != blocker_ow and int(op["seq"]) > ret_seq_a and int(op["edge"]) > ret_edge_a
    ]
    if not sub_opens:
      continue
    min_peer_edge = min(int(op["edge"]) for op in sub_opens)
    earliest_peers = [op for op in sub_opens if int(op["edge"]) == min_peer_edge]
    if len(earliest_peers) != 1:
      errs.append(("FAIL", f"{label}: ambiguous earliest peer tile_phase_open at edge {min_peer_edge}"))
      continue
    peer_open = earliest_peers[0]
    peer_ow: FullOwner = peer_open["full_owner"]
    p_life = owner_life[peer_ow]
    if p_life["opens"][0] is not peer_open:
      errs.append(
        (
          "FAIL",
          f"{label}: peer {peer_ow} had sneak tile_phase_open@{p_life['opens'][0]['edge']} "
          f"before blocker tile_retire@{ret_edge_a}",
        )
      )
      continue
    if p_life["ticket"] == b_life["ticket"]:
      errs.append(("FAIL", f"{label}: peer {peer_ow} reused blocker ticket"))
      continue
    peer_admit = p_life["admit"]
    if not (int(g_ret_a["seq"]) < int(peer_admit["seq"]) < int(peer_open["seq"])):
      errs.append(
        ("FAIL", f"{label}: peer group_admit not strictly between blocker group_retire and peer open")
      )
      continue
    peer_need_rp = int(peer_admit["reserved_pairs"])
    peer_need_rt = int(peer_admit["reserved_terminals"])
    unblocked = (held_fp < peer_need_rp <= int(ret_a["free_pairs"])) or (
      held_ft < peer_need_rt <= int(ret_a["free_terminals"])
    )
    if not unblocked:
      continue
    candidates.append((blocker_ow, peer_ow))

  if errs:
    res = (None, errs)
    ctx._wt_cache[cache_k] = res
    return res
  if len(candidates) != 1:
    res = (
      None,
      [
        ("FAIL", f"{label}: expected unique whole-task hold handoff, found {len(candidates)}: {candidates}")
      ],
    )
    ctx._wt_cache[cache_k] = res
    return res

  b_ow, p_ow = candidates[0]
  ret_a = owner_life[b_ow]["tile_retire"]
  p_open = owner_life[p_ow]["opens"][0]
  analysis = WholeTaskAnalysis(
    compressed=_expected_compressed_for_path(raw_file),
    blocker_owner=b_ow,
    peer_owner=p_ow,
    retire_edge=int(ret_a["edge"]),
    retire_line=int(ret_a["raw_line"]),
    peer_open_edge=int(p_open["edge"]),
    peer_open_line=int(p_open["raw_line"]),
  )
  res = (analysis, [])
  ctx._wt_cache[cache_k] = res
  return res


def _verify_d1_whole_task_run(
  ctx: _BookmarkCheckContext, wt: WholeTaskRunSpec, run_entries: Sequence[tuple[int, Mapping[str, Any]]]
) -> list[Finding]:
  errs: list[Finding] = []
  by_name: dict[str, list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)
  for idx, entry in run_entries:
    by_name[str(entry.get("bookmark", ""))].append((idx, entry))

  ctrl_list = by_name.get(wt.control_bookmark, [])
  peer_list = by_name.get(wt.peer_open_bookmark, [])
  if not ctrl_list:
    errs.append(
      (
        "INCOMPLETE",
        f"D1({wt.run_id}): missing required whole-task control bookmark {wt.control_bookmark!r}",
      )
    )
  if not peer_list:
    errs.append(
      (
        "INCOMPLETE",
        f"D1({wt.run_id}): missing required whole-task peer-open bookmark {wt.peer_open_bookmark!r}",
      )
    )

  # Pick raw_file from valid entries (must agree across paired anchors)
  allowed_rels = set(_stream_relpaths(wt.raw_capture_relpath, "passive/probe/w1_budget.jsonl"))
  raw_files: set[str] = set()
  raw_shas: set[str] = set()
  raw_comps: set[str | None] = set()
  for _idx, entry in [*ctrl_list, *peer_list]:
    rf = str(entry.get("raw_file", ""))
    if rf in allowed_rels:
      raw_files.add(rf)
      raw_shas.add(str(entry.get("raw_sha256", "")))
      comp = entry.get("compressed")
      raw_comps.add(comp if isinstance(comp, str) or comp is None else "__invalid__")
  if len(raw_files) > 1 or len(raw_shas) > 1 or len(raw_comps) > 1:
    errs.append(
      (
        "FAIL",
        f"D1({wt.run_id}): whole-task control and peer-open bookmarks disagree on "
        f"raw_file/raw_sha256/compressed: files={sorted(raw_files)}",
      )
    )
  if not raw_files:
    return errs

  raw_file = next(iter(raw_files))
  analysis, a_errs = _analyze_whole_task_capture(ctx, wt, raw_file)
  errs.extend(a_errs)
  if analysis is None:
    return errs

  b_owner_str = _fmt_owner(analysis.blocker_owner[1], analysis.blocker_owner[2])
  p_owner_str = _fmt_owner(analysis.peer_owner[1], analysis.peer_owner[2])
  b_track = f"Task ctx{analysis.blocker_owner[1]} (W1/phase/retire)"
  p_track = f"Task ctx{analysis.peer_owner[1]} (W1/phase/retire)"

  def _check_anchor(
    idx: int,
    entry: Mapping[str, Any],
    *,
    role_lbl: str,
    want_phase: str,
    want_edge: int,
    want_line: int,
    want_owner: str,
    want_track: str,
  ) -> None:
    bname = str(entry.get("bookmark", ""))
    if entry.get("phase") != want_phase:
      errs.append(("FAIL", f"D1 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != {want_phase!r}"))
    for null_fld in ("instance", "chain", "pc", "tag"):
      if entry.get(null_fld) is not None:
        errs.append(
          (
            "FAIL",
            f"D1 bookmark[{idx}] {bname!r}: field {null_fld!r} must be null, got {entry.get(null_fld)!r}",
          )
        )
    if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
      errs.append(("FAIL", f"D1 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))
    if entry.get("compressed") != analysis.compressed:
      errs.append(
        (
          "FAIL",
          f"D1 bookmark[{idx}] {bname!r}: compressed "
          f"{entry.get('compressed')!r} != {analysis.compressed!r}",
        )
      )
    got_edge = entry.get("edge")
    got_line = entry.get("raw_line")
    got_owner = entry.get("owner")
    got_track = entry.get("track")
    if (got_edge, got_line, got_owner) != (want_edge, want_line, want_owner):
      errs.append(
        (
          "FAIL",
          f"D1 bookmark[{idx}] {bname!r} ({role_lbl}): points to "
          f"(edge={got_edge!r}, line={got_line!r}, owner={got_owner!r}), expected "
          f"{role_lbl} (edge={want_edge}, line={want_line}, owner={want_owner!r}) "
          f"[cannot select final end-of-run retirement or wrong anchor]",
        )
      )
    if got_track != want_track:
      errs.append(("FAIL", f"D1 bookmark[{idx}] {bname!r}: track {got_track!r} != expected {want_track!r}"))

  for idx, entry in ctrl_list:
    _check_anchor(
      idx,
      entry,
      role_lbl="blocker tile_retire",
      want_phase="whole_task_hold",
      want_edge=analysis.retire_edge,
      want_line=analysis.retire_line,
      want_owner=b_owner_str,
      want_track=b_track,
    )
  for idx, entry in peer_list:
    _check_anchor(
      idx,
      entry,
      role_lbl="peer first tile_phase_open",
      want_phase="whole_task_peer_open",
      want_edge=analysis.peer_open_edge,
      want_line=analysis.peer_open_line,
      want_owner=p_owner_str,
      want_track=p_track,
    )
  if ctrl_list and peer_list:
    ce = ctrl_list[0][1].get("edge")
    pe = peer_list[0][1].get("edge")
    cl = ctrl_list[0][1].get("raw_line")
    pl = peer_list[0][1].get("raw_line")
    if _is_exact_int(ce) and _is_exact_int(pe) and not (ce < pe):
      errs.append(
        ("FAIL", f"D1({wt.run_id}): blocker retire edge {ce} must precede peer phase_open edge {pe}")
      )
    if _is_exact_int(cl) and _is_exact_int(pl) and not (cl < pl):
      errs.append(
        ("FAIL", f"D1({wt.run_id}): blocker retire raw_line {cl} must precede peer phase_open line {pl}")
      )
  return errs


# ---------------------------------------------------------------------------
# D2: Independent END_SCOPE / END_SCOPE_HELD verifier (raw edges.jsonl C0)
# ---------------------------------------------------------------------------
def _load_w1_grants(
  ctx: _BookmarkCheckContext,
  cap_rel: str,
  adm: CaptureAdmissions,
  *,
  expected_instances: int,
  label: str,
  required: bool,
) -> tuple[list[dict[str, Any]], list[Finding]]:
  w1_rel, w1_err = ctx.resolve_stream_rel(cap_rel, "passive/probe/w1_budget.jsonl", f"{label}.w1")
  if w1_rel is None:
    if required:
      return [], [w1_err or ("INCOMPLETE", f"{label}: missing w1_budget.jsonl")]
    if w1_err is not None and w1_err[0] == "input_error":
      return [], [w1_err]
    return [], []
  fp, fp_err = ctx.resolve_regular_file(w1_rel, f"{label}.w1")
  if fp_err is not None or fp is None:
    return [], [fp_err or ("INCOMPLETE", f"{label}: missing {w1_rel}")]

  errs: list[Finding] = []
  grants: list[dict[str, Any]] = []
  open_by_owner: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  for ln, raw in iter_jsonl_lines(fp):
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {w1_rel}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping):
      continue
    if ln == 1:
      errs.extend(
        ctx.verify_stream_header(
          obj, adm.manifest_sha256, expected_instances=expected_instances, label=f"{label}.w1"
        )
      )
      continue
    if obj.get("event") == "end" or obj.get("trailer") is True or obj.get("complete") is True:
      continue
    ek = obj.get("event_kind")
    if ek not in ("tile_phase_open", "tile_phase_release"):
      continue
    e_val = obj.get("edge")
    if not _is_exact_int(e_val) or e_val < 1:
      continue
    ow = _parse_owner_pair(obj.get("owner"))
    if ow is None:
      continue
    gmask = _parse_nonneg_int(obj.get("phase_grant_mask")) or 0
    pgen = _parse_nonneg_int(obj.get("phase_generation")) or 0
    if ek == "tile_phase_open":
      rec = {
        "owner": ow,
        "t_open": e_val,
        "t_rel": adm.last_edge,
        "grant_mask": gmask,
        "phase_generation": pgen,
      }
      open_by_owner[ow].append(rec)
      grants.append(rec)
    elif ek == "tile_phase_release":
      if open_by_owner[ow]:
        rec = open_by_owner[ow].pop(0)
        rec["t_rel"] = e_val
        if gmask and rec["grant_mask"] == 0:
          rec["grant_mask"] = gmask
        if pgen and rec["phase_generation"] == 0:
          rec["phase_generation"] = pgen
  return grants, errs


def _merge_edges_phase_open(
  grants: list[dict[str, Any]], obj: Mapping[str, Any], edge: int, last_edge: int
) -> None:
  def _apply(ow: tuple[int, int], pmask: int, pgen: int) -> None:
    for g in grants:
      if g["owner"] == ow and abs(int(g["t_open"]) - edge) <= 2:
        if pmask:
          g["grant_mask"] = int(g["grant_mask"]) | pmask
        if pgen:
          g["phase_generation"] = pgen
        return
    if pmask or pgen:
      grants.append(
        {"owner": ow, "t_open": edge, "t_rel": last_edge, "grant_mask": pmask, "phase_generation": pgen}
      )

  for fld in ("transport", "entries"):
    for item in obj.get(fld) or ():
      if not isinstance(item, Mapping) or item.get("stage") != "phase_open":
        continue
      ow = _parse_owner_pair(item.get("owner"))
      if ow is None:
        continue
      raw_map = item.get("mapping")
      pmask = 0
      if isinstance(raw_map, Sequence) and not isinstance(raw_map, (str, bytes)):
        for m in raw_map:
          mi = _parse_nonneg_int(m)
          if mi is not None:
            pmask |= mi
      else:
        mi = _parse_nonneg_int(raw_map)
        if mi is not None:
          pmask = mi
      pgen = _parse_nonneg_int(item.get("grant_generation", item.get("phase_generation"))) or 0
      _apply(ow, pmask, pgen)

  ps_raw = obj.get("phase_signal")
  ps_list = [ps_raw] if isinstance(ps_raw, Mapping) else (ps_raw if isinstance(ps_raw, list) else [])
  for ps in ps_list:
    if not isinstance(ps, Mapping) or ps.get("stage") != "phase_open":
      continue
    ow = _parse_owner_pair(ps)
    if ow is None:
      continue
    pmask = _parse_nonneg_int(ps.get("mapping")) or 0
    pgen = _parse_nonneg_int(ps.get("phase_generation", ps.get("grant_generation"))) or 0
    _apply(ow, pmask, pgen)


def _grant_covers(
  grants: Sequence[Mapping[str, Any]], owner: tuple[int, int], edge: int, inst: int, pgen: int
) -> bool:
  for g in grants:
    if g.get("owner") != owner:
      continue
    t0 = g.get("t_open")
    t1 = g.get("t_rel")
    gm = g.get("grant_mask")
    gp = g.get("phase_generation", 0)
    if (
      _is_exact_int(t0)
      and _is_exact_int(t1)
      and _is_exact_int(gm)
      and _is_exact_int(gp)
      and t0 <= edge <= t1
      and ((gm >> inst) & 1) == 1
      and gp in (0, pgen)
    ):
      return True
  return False


def _analyze_end_scope_capture(
  ctx: _BookmarkCheckContext, leg: str, raw_file: str
) -> tuple[EndScopeAnalysis | None, list[Finding]]:
  cache_k = f"{leg}|{raw_file}"
  cached = ctx._es_cache.get(cache_k)
  if cached is not None:
    return cached[0], list(cached[1])

  label = f"D2(END_SCOPE/{leg})"
  p105_auth = REQUIRED_ARCH_ROW_CONTRACTS["repair_p1_05_narrowed_end_scope"]
  expected_instances = int(p105_auth["instances"])
  expected_legs = list(p105_auth["legs"])

  case_idx, idx_err = ctx.load_json_mapping(_END_SCOPE_INDEX_RELPATH, f"{label}.case_index")
  if idx_err is not None or case_idx is None:
    res: tuple[EndScopeAnalysis | None, list[Finding]] = (
      None,
      [idx_err or ("INCOMPLETE", f"{label}: missing {_END_SCOPE_INDEX_RELPATH}")],
    )
    ctx._es_cache[cache_k] = res
    return res

  legs = case_idx.get("legs")
  if (
    not isinstance(legs, Sequence)
    or isinstance(legs, (str, bytes))
    or not all(isinstance(x, str) and x for x in legs)
  ):
    res = (None, [("FAIL", f"{label}: case_index.json missing valid 'legs' list")])
    ctx._es_cache[cache_k] = res
    return res
  if not set(expected_legs).issubset(set(legs)):
    res = (
      None,
      [
        (
          "input_error",
          f"{label}: case_index.json legs {list(legs)!r} missing pre-registered {expected_legs!r}",
        )
      ],
    )
    ctx._es_cache[cache_k] = res
    return res
  if leg != "baseline" and leg not in legs:
    res = (None, [("input_error", f"{label}: leg {leg!r} unregistered in case_index.json")])
    ctx._es_cache[cache_k] = res
    return res

  cap_rel = f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{leg}"
  adm, adm_errs = ctx.load_capture_admissions(cap_rel, label)
  if adm is None:
    res = (None, adm_errs)
    ctx._es_cache[cache_k] = res
    return res

  is_peer_leg = OFFICIAL_END_SCOPE_LEGS[leg][3]
  admitted_list = list(adm.admitted_full_owners.keys())
  target_f_ow: FullOwner
  if not is_peer_leg:
    if len(admitted_list) != 1:
      res = (
        None,
        [("FAIL", f"{label}: single-owner leg expected 1 admitted owner, got {len(admitted_list)}")],
      )
      ctx._es_cache[cache_k] = res
      return res
    target_f_ow = admitted_list[0]
  else:
    if len(admitted_list) != 2:
      res = (
        None,
        [("FAIL", f"{label}: peer-delayed leg expected 2 admitted owners, got {len(admitted_list)}")],
      )
      ctx._es_cache[cache_k] = res
      return res
    peer_ctx = case_idx.get("peer_delayed_ctx")
    if not _is_exact_int(peer_ctx) or peer_ctx < 0:
      res = (None, [("FAIL", f"{label}: invalid case_index.json peer_delayed_ctx={peer_ctx!r}")])
      ctx._es_cache[cache_k] = res
      return res
    if peer_ctx != 1:
      res = (
        None,
        [("input_error", f"{label}: peer_ctx1_move_delayed case_index peer_delayed_ctx={peer_ctx} != 1")],
      )
      ctx._es_cache[cache_k] = res
      return res
    peer_cands = [o for o in admitted_list if o[1] == peer_ctx]
    tgt_cands = [o for o in admitted_list if o[1] != peer_ctx]
    if len(peer_cands) != 1 or len(tgt_cands) != 1:
      res = (
        None,
        [
          (
            "FAIL",
            f"{label}: peer_delayed_ctx={peer_ctx} does not uniquely partition admitted owners "
            f"(peer={peer_cands}, target={tgt_cands})",
          )
        ],
      )
      ctx._es_cache[cache_k] = res
      return res
    target_f_ow = tgt_cands[0]

  grants, g_errs = _load_w1_grants(
    ctx, cap_rel, adm, expected_instances=expected_instances, label=label, required=True
  )
  if g_errs:
    res = (None, g_errs)
    ctx._es_cache[cache_k] = res
    return res

  fp, fp_err = ctx.resolve_regular_file(raw_file, label)
  if fp_err is not None or fp is None:
    res = (None, [fp_err or ("INCOMPLETE", f"{label}: missing {raw_file}")])
    ctx._es_cache[cache_k] = res
    return res

  errs: list[Finding] = []
  c0_matches: list[dict[str, Any]] = []
  saw_header = False
  for ln, raw in iter_jsonl_lines(fp):
    if ln == 1:
      saw_header = True
      try:
        hdr = json.loads(raw)
      except ValueError as exc:
        errs.append(("FAIL", f"{label}: {raw_file}:1 malformed header JSON: {exc}"))
        break
      if isinstance(hdr, Mapping):
        errs.extend(
          ctx.verify_stream_header(hdr, adm.manifest_sha256, expected_instances=None, label=label)
        )
      continue
    if '"end":1' not in raw and '"end": 1' not in raw and "phase_open" not in raw:
      continue
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {raw_file}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping) or obj.get("event") == "end" or "instance" not in obj:
      continue
    e_val = obj.get("edge")
    inst_val = obj.get("instance")
    if not (_is_exact_int(e_val) and _is_exact_int(inst_val)):
      continue
    if e_val < 1 or e_val > adm.last_edge:
      continue
    if "phase_open" in raw:
      _merge_edges_phase_open(grants, obj, e_val, adm.last_edge)

    chains = obj.get("chains")
    if not isinstance(chains, list):
      continue
    for ch_idx, ch_st in enumerate(chains):
      if not isinstance(ch_st, Mapping) or not (_is_exact_int(ch_st.get("end")) and ch_st.get("end") == 1):
        continue
      ev_f_ow = _parse_full_owner(obj.get("owner"))
      if ev_f_ow is None or ev_f_ow not in adm.admitted_full_owners:
        errs.append(
          (
            "FAIL",
            f"{label}: {raw_file}:{ln} chains[{ch_idx}] end=1 has unadmitted full_owner "
            f"{obj.get('owner')!r}",
          )
        )
        continue
      lch = ch_st.get("logical_chain")
      if not _is_exact_int(lch) or lch < 0:
        errs.append(("FAIL", f"{label}: {raw_file}:{ln} chains[{ch_idx}] invalid logical_chain={lch!r}"))
        continue
      if ev_f_ow == target_f_ow and lch == 0:
        pg_val = obj.get("phase_generation")
        op_seq_val = ch_st.get("op_seq")
        if not (_is_exact_int(pg_val) and pg_val >= 1):
          errs.append(
            ("FAIL", f"{label}: {raw_file}:{ln} C0 end=1 missing valid phase_generation={pg_val!r}")
          )
          continue
        if not (_is_exact_int(op_seq_val) and op_seq_val >= 0):
          errs.append(
            ("FAIL", f"{label}: {raw_file}:{ln} chains[{ch_idx}] missing valid op_seq={op_seq_val!r}")
          )
          continue
        if not (0 <= inst_val < expected_instances):
          errs.append(
            (
              "FAIL",
              f"{label}: {raw_file}:{ln} C0 end=1 instance={inst_val} "
              f"out of range [0,{expected_instances})",
            )
          )
          continue
        c0_matches.append(
          {
            "edge": e_val,
            "raw_line": ln,
            "line_index": ch_idx,
            "instance": inst_val,
            "phase_generation": pg_val,
            "op_seq": op_seq_val,
          }
        )

  if not saw_header:
    errs.append(("INCOMPLETE", f"{label}: {raw_file} is empty"))
  if errs:
    res = (None, errs)
    ctx._es_cache[cache_k] = res
    return res
  if not c0_matches:
    res = (
      None,
      [
        (
          "FAIL",
          f"{label}: no logical_chain=0 end=1 event found for target owner "
          f"{_fmt_owner(target_f_ow[1], target_f_ow[2])} in {raw_file}",
        )
      ],
    )
    ctx._es_cache[cache_k] = res
    return res

  first_edge = min(int(m["edge"]) for m in c0_matches)
  earliest = [m for m in c0_matches if int(m["edge"]) == first_edge]
  if len(earliest) != 1:
    res = (
      None,
      [
        (
          "FAIL",
          f"{label}: ambiguous multiple earliest C0 end=1 events at edge {first_edge} ({len(earliest)})",
        )
      ],
    )
    ctx._es_cache[cache_k] = res
    return res

  ev = earliest[0]
  target_pair = (target_f_ow[1], target_f_ow[2])
  if not grants:
    res = (
      None,
      [("INCOMPLETE", f"{label}: missing phase grant evidence in w1_budget/edges to verify lease binding")],
    )
    ctx._es_cache[cache_k] = res
    return res
  if not _grant_covers(
    grants, target_pair, int(ev["edge"]), int(ev["instance"]), int(ev["phase_generation"])
  ):
    res = (
      None,
      [
        (
          "FAIL",
          f"{label}: no active lease grant covers {_fmt_owner(*target_pair)} on VME {ev['instance']} "
          f"phase={ev['phase_generation']} at edge {ev['edge']}",
        )
      ],
    )
    ctx._es_cache[cache_k] = res
    return res

  analysis = EndScopeAnalysis(
    compressed=_expected_compressed_for_path(raw_file),
    target_owner=target_f_ow,
    edge=int(ev["edge"]),
    raw_line=int(ev["raw_line"]),
    line_index=int(ev["line_index"]),
    instance=int(ev["instance"]),
    phase_generation=int(ev["phase_generation"]),
    op_seq=int(ev["op_seq"]),
  )
  res = (analysis, [])
  ctx._es_cache[cache_k] = res
  return res


def _verify_d2_end_scope_entry(
  ctx: _BookmarkCheckContext, idx: int, entry: Mapping[str, Any], spec: OfficialBookmarkSpec
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  rfile = str(entry.get("raw_file", ""))
  if rfile not in spec.raw_relpaths:
    return []
  analysis, raw_errs = _analyze_end_scope_capture(ctx, spec.mode, rfile)
  errs = list(raw_errs)
  if analysis is None:
    return errs

  want_owner = _fmt_owner(analysis.target_owner[1], analysis.target_owner[2])
  want_track = f"VME {analysis.instance} / lease"
  if entry.get("owner") != want_owner:
    errs.append(
      ("FAIL", f"D2 bookmark[{idx}] {bname!r}: owner {entry.get('owner')!r} != target {want_owner!r}")
    )
  if not (_is_exact_int(entry.get("instance")) and entry.get("instance") == analysis.instance):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: instance {entry.get('instance')!r} != raw edges C0 instance "
        f"{analysis.instance} (prevents peer-instance track mismatch)",
      )
    )
  if entry.get("track") != want_track:
    errs.append(("FAIL", f"D2 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != {want_track!r}"))
  if not (_is_exact_int(entry.get("edge")) and entry.get("edge") == analysis.edge):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: edge {entry.get('edge')!r} != raw C0 end=1 edge {analysis.edge}",
      )
    )
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") == analysis.raw_line):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: raw_line {entry.get('raw_line')!r} != raw C0 end=1 line "
        f"{analysis.raw_line}",
      )
    )
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == analysis.line_index):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != chains index "
        f"{analysis.line_index}",
      )
    )
  if not (_is_exact_int(entry.get("chain")) and entry.get("chain") == 0):
    errs.append(("FAIL", f"D2 bookmark[{idx}] {bname!r}: chain {entry.get('chain')!r} != 0"))
  if not (_is_exact_int(entry.get("phase")) and entry.get("phase") == analysis.phase_generation):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != raw phase_generation "
        f"{analysis.phase_generation}",
      )
    )
  if not (_is_exact_int(entry.get("op_seq")) and entry.get("op_seq") == analysis.op_seq):
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: op_seq {entry.get('op_seq')!r} != "
        f"raw chain.op_seq {analysis.op_seq}",
      )
    )
  for null_fld in ("pc", "tag"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D2 bookmark[{idx}] {bname!r}: {null_fld!r} must be null, got {entry.get(null_fld)!r}")
      )
  if entry.get("compressed") != analysis.compressed:
    errs.append(
      (
        "FAIL",
        f"D2 bookmark[{idx}] {bname!r}: compressed {entry.get('compressed')!r} != {analysis.compressed!r}",
      )
    )
  return errs


# ---------------------------------------------------------------------------
# D3: Non-self-reported pipe_controls registration + ctrl_f / ctrl_c checks
# ---------------------------------------------------------------------------
def _validate_pipe_control_registration(
  ctx: _BookmarkCheckContext, contract: PipeControlContract
) -> tuple[Mapping[str, Any] | None, int, list[Finding]]:
  label = f"D3({contract.control_name})"
  idx_doc, idx_err = ctx.load_json_mapping(_PIPE_CONTROLS_INDEX_RELPATH, f"{label}.case_index")
  if idx_err is not None or idx_doc is None:
    return None, contract.min_shift_floor, [idx_err or ("INCOMPLETE", f"{label}: missing case_index.json")]

  ctrls = idx_doc.get("controls")
  if not isinstance(ctrls, Mapping):
    return (
      None,
      contract.min_shift_floor,
      [("FAIL", f"{label}: case_index.json missing 'controls' mapping")],
    )
  entry = ctrls.get(contract.control_name)
  if not isinstance(entry, Mapping):
    return (
      None,
      contract.min_shift_floor,
      [("INCOMPLETE", f"{label}: control {contract.control_name!r} missing from case_index.json")],
    )

  errs: list[Finding] = []
  if entry.get("control_kind") != contract.control_kind:
    errs.append(
      (
        "input_error",
        f"{label}: case_index control_kind={entry.get('control_kind')!r} != pre-registered "
        f"{contract.control_kind!r}",
      )
    )
  got_ctx = entry.get("ctx_slot")
  if not _is_exact_int(got_ctx) or got_ctx != contract.target_ctx_slot:
    errs.append(
      (
        "input_error",
        f"{label}: case_index ctx_slot={got_ctx!r} != non-self-reported pre-registered "
        f"{contract.target_ctx_slot}",
      )
    )
  got_n = entry.get("instances")
  if not _is_exact_int(got_n) or got_n != contract.instances:
    errs.append(
      ("input_error", f"{label}: case_index instances={got_n!r} != pre-registered {contract.instances}")
    )
  if entry.get("ctrl_subdir") != contract.control_name:
    errs.append(
      (
        "input_error",
        f"{label}: case_index ctrl_subdir={entry.get('ctrl_subdir')!r} != {contract.control_name!r}",
      )
    )
  if entry.get("base_relpath") != contract.baseline_relpath:
    errs.append(
      (
        "input_error",
        f"{label}: case_index base_relpath={entry.get('base_relpath')!r} != pre-registered "
        f"{contract.baseline_relpath!r} (arbitrary baseline substitution rejected)",
      )
    )
  kwargs = entry.get("kwargs")
  reg_min_shift = kwargs.get("min_shift") if isinstance(kwargs, Mapping) else None
  if not _is_exact_int(reg_min_shift) or reg_min_shift < contract.min_shift_floor:
    errs.append(
      (
        "input_error",
        f"{label}: case_index kwargs.min_shift={reg_min_shift!r} < pre-registered floor "
        f"{contract.min_shift_floor} (cannot weaken or zero min_shift)",
      )
    )
    eff_min_shift = contract.min_shift_floor
  else:
    eff_min_shift = max(contract.min_shift_floor, reg_min_shift)

  return entry, eff_min_shift, errs


def _unique_admitted_for_ctx(
  adm: CaptureAdmissions, ctx_slot: int, label: str
) -> tuple[FullOwner | None, Finding | None]:
  hits = [o for o in adm.admitted_full_owners if o[1] == ctx_slot]
  if not hits:
    return None, ("INCOMPLETE", f"{label}: no admitted full owner for ctx_slot={ctx_slot}")
  if len(hits) > 1:
    return None, ("FAIL", f"{label}: ambiguous multiple admitted owners for ctx_slot={ctx_slot}: {hits}")
  return hits[0], None


def _extract_output_ready_for_owner(
  ctx: _BookmarkCheckContext, cap_rel: str, target_owner: FullOwner, last_edge: int, label: str
) -> tuple[int | None, list[Finding]]:
  bnd_rel = f"{cap_rel}/passive/boundary.json"
  bnd, b_err = ctx.load_json_mapping(bnd_rel, f"{label}.boundary")
  if b_err is not None or bnd is None:
    return None, [b_err or ("INCOMPLETE", f"{label}: missing {bnd_rel}")]
  msgs = bnd.get("messages")
  if not isinstance(msgs, list):
    return None, [("FAIL", f"{label}: malformed boundary.json messages")]
  target_tk = target_owner[3:]
  found: list[int] = []
  for msg in msgs:
    if not isinstance(msg, Mapping) or msg.get("type") != "PHASE_SIGNAL":
      continue
    fields = msg.get("fields")
    if not isinstance(fields, Mapping):
      continue
    if fields.get("direction") != "output_ready" and _parse_nonneg_int(fields.get("phase")) != 1:
      continue
    e_val = msg.get("edge")
    if not _is_exact_int(e_val) or not (1 <= e_val <= last_edge):
      continue
    tk = _task_key_from_mapping(fields)
    if tk == target_tk:
      found.append(e_val)
  if not found:
    return None, [("INCOMPLETE", f"{label}: missing OUTPUT_READY PHASE_SIGNAL for owner {target_owner}")]
  if len(found) > 1:
    return (
      None,
      [("FAIL", f"{label}: duplicate OUTPUT_READY PHASE_SIGNAL for owner {target_owner}: {found}")],
    )
  return found[0], []


def _extract_final_outbound_ack(
  ctx: _BookmarkCheckContext, cap_rel: str, *, target_ctx: int, expected_instances: int, label: str
) -> tuple[OutboundAckRecord | None, list[Finding]]:
  ck = (cap_rel, target_ctx)
  cached = ctx._mfe_out_cache.get(ck)
  if cached is not None:
    return cached[0], list(cached[1])

  adm, adm_errs = ctx.load_capture_admissions(cap_rel, label)
  if adm is None:
    res: tuple[OutboundAckRecord | None, list[Finding]] = (None, adm_errs)
    ctx._mfe_out_cache[ck] = res
    return res
  target_f_ow, ow_err = _unique_admitted_for_ctx(adm, target_ctx, label)
  if ow_err is not None or target_f_ow is None:
    res = (None, [ow_err or ("INCOMPLETE", f"{label}: missing target owner")])
    ctx._mfe_out_cache[ck] = res
    return res

  mfe_rel, mfe_err = ctx.resolve_stream_rel(cap_rel, "passive/probe/mfe_w6.jsonl", f"{label}.mfe_w6")
  if mfe_err is not None or mfe_rel is None:
    res = (None, [mfe_err or ("INCOMPLETE", f"{label}: missing mfe_w6.jsonl")])
    ctx._mfe_out_cache[ck] = res
    return res
  fp, fp_err = ctx.resolve_regular_file(mfe_rel, f"{label}.mfe_w6")
  if fp_err is not None or fp is None:
    res = (None, [fp_err or ("INCOMPLETE", f"{label}: missing {mfe_rel}")])
    ctx._mfe_out_cache[ck] = res
    return res

  errs: list[Finding] = []
  moves: dict[str, dict[str, Any]] = {}
  alloc_term_by_txn: dict[str, str] = {}
  store_term_by_txn: dict[str, tuple[str, int]] = {}
  wait_by_event: dict[str, int] = {}
  saw_header = False

  for ln, raw in iter_jsonl_lines(fp):
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {mfe_rel}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping):
      continue
    if ln == 1:
      saw_header = True
      errs.extend(
        ctx.verify_stream_header(
          obj, adm.manifest_sha256, expected_instances=expected_instances, label=label
        )
      )
      continue
    if obj.get("event") == "end" or obj.get("trailer") is True or obj.get("complete") is True:
      continue
    e_val = obj.get("edge")
    if not _is_exact_int(e_val) or not (1 <= e_val <= adm.last_edge):
      continue
    row_f_ow = _parse_full_owner(obj.get("owner"))
    if row_f_ow != target_f_ow:
      continue
    ek = str(obj.get("event_kind", ""))
    direction = str(obj.get("direction", ""))
    txn_norm = _norm_hex_id(obj.get("txn_id"))
    if ek == "submit" and direction == "outbound" and txn_norm is not None:
      moves[txn_norm] = {
        "txn_id": str(obj.get("txn_id")),
        "txn_norm": txn_norm,
        "submit": e_val,
        "local_close": None,
        "remote_ack": None,
        "remote_ack_line": None,
        "l2_offset": _parse_nonneg_int(obj.get("l2_offset")),
        "frame_offset": _parse_nonneg_int(obj.get("frame_offset")),
        "term_id": _norm_hex_id(obj.get("terminal_id")),
      }
    elif ek == "terminal_alloc" and txn_norm is not None:
      tid_n = _norm_hex_id(obj.get("terminal_id"))
      if tid_n is not None:
        alloc_term_by_txn[txn_norm] = tid_n
    elif ek == "local_close" and direction == "outbound" and txn_norm in moves:
      moves[txn_norm]["local_close"] = e_val
    elif ek == "remote_write_ack" and direction == "outbound" and txn_norm in moves:
      if _parse_nonneg_int(obj.get("remote_ack")) == 1:
        mv = moves[txn_norm]
        if mv["remote_ack"] is None or e_val >= int(mv["remote_ack"]):
          mv["remote_ack"] = e_val
          mv["remote_ack_line"] = ln
          mv["l2_offset"] = _parse_nonneg_int(obj.get("l2_offset"))
          mv["frame_offset"] = _parse_nonneg_int(obj.get("frame_offset"))
    elif ek == "terminal_store" and txn_norm is not None:
      tid_n = _norm_hex_id(obj.get("terminal_id"))
      if tid_n is not None:
        store_term_by_txn[txn_norm] = (tid_n, e_val)
    elif ek == "wait_release":
      w6s = _parse_nonneg_int(obj.get("w6_state"))
      wev_n = _norm_hex_id(obj.get("wait_event")) or _norm_hex_id(obj.get("terminal_id"))
      if w6s == 1 and wev_n is not None:
        wait_by_event.setdefault(wev_n, e_val)

  if not saw_header:
    errs.append(("INCOMPLETE", f"{label}: empty {mfe_rel}"))
  if errs:
    res = (None, errs)
    ctx._mfe_out_cache[ck] = res
    return res

  acked = [mv for mv in moves.values() if mv["remote_ack"] is not None]
  if not acked:
    res = (
      None,
      [("INCOMPLETE", f"{label}: no outbound remote_write_ack found for target ctx_slot={target_ctx}")],
    )
    ctx._mfe_out_cache[ck] = res
    return res

  max_ack = max(int(m["remote_ack"]) for m in acked)
  top = [m for m in acked if int(m["remote_ack"]) == max_ack]
  if len(top) != 1:
    res = (
      None,
      [("FAIL", f"{label}: ambiguous tied max outbound remote_write_ack@{max_ack} ({len(top)} txns)")],
    )
    ctx._mfe_out_cache[ck] = res
    return res

  chosen = top[0]
  tnorm = str(chosen["txn_norm"])
  tstore_info = store_term_by_txn.get(tnorm)
  tstore_edge = tstore_info[1] if tstore_info is not None else None
  wait_edge: int | None = None
  for cand_tid in (
    tstore_info[0] if tstore_info is not None else None,
    alloc_term_by_txn.get(tnorm),
    chosen.get("term_id"),
  ):
    if cand_tid is not None and cand_tid in wait_by_event:
      wait_edge = wait_by_event[cand_tid]
      break

  rec = OutboundAckRecord(
    owner=target_f_ow,
    txn_id=str(chosen["txn_id"]),
    submit_edge=int(chosen["submit"]),
    local_close_edge=chosen["local_close"],
    remote_ack_edge=int(chosen["remote_ack"]),
    remote_ack_line=int(chosen["remote_ack_line"]),
    l2_offset=chosen["l2_offset"],
    frame_offset=chosen["frame_offset"],
    terminal_store_edge=tstore_edge,
    wait_release_edge=wait_edge,
  )
  res = (rec, [])
  ctx._mfe_out_cache[ck] = res
  return res


def _verify_d3_ctrl_f_entry(
  ctx: _BookmarkCheckContext,
  idx: int,
  entry: Mapping[str, Any],
  spec: OfficialBookmarkSpec,
  contract: PipeControlContract,
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  rfile = str(entry.get("raw_file", ""))
  if rfile not in spec.raw_relpaths:
    return []
  label = f"D3({contract.control_name})"
  _reg_entry, eff_min_shift, errs = _validate_pipe_control_registration(ctx, contract)

  cap_rel = spec.raw_capture_relpath or ""
  ctrl_rec, ctrl_errs = _extract_final_outbound_ack(
    ctx, cap_rel, target_ctx=contract.target_ctx_slot, expected_instances=contract.instances, label=label
  )
  errs.extend(ctrl_errs)
  base_rec, base_errs = _extract_final_outbound_ack(
    ctx,
    contract.baseline_capture_relpath,
    target_ctx=contract.target_ctx_slot,
    expected_instances=contract.instances,
    label=f"{label}.baseline",
  )
  errs.extend(base_errs)

  ctrl_adm, _ = ctx.load_capture_admissions(cap_rel, label)
  base_adm, _ = ctx.load_capture_admissions(contract.baseline_capture_relpath, f"{label}.baseline")
  if ctrl_adm is not None and base_adm is not None and ctrl_adm.manifest_sha256 == base_adm.manifest_sha256:
    errs.append(
      ("input_error", f"{label}: baseline capture shares identical manifest sha256 with controlled capture")
    )

  if ctrl_rec is None:
    return errs

  # Verify controlled WAIT / OUTPUT_READY causal chain for target owner
  if ctrl_adm is not None:
    out_rdy, or_errs = _extract_output_ready_for_owner(
      ctx, cap_rel, ctrl_rec.owner, ctrl_adm.last_edge, label
    )
    errs.extend(or_errs)
    if ctrl_rec.local_close_edge is None or not (
      ctrl_rec.submit_edge < ctrl_rec.local_close_edge <= ctrl_rec.remote_ack_edge
    ):
      errs.append(
        (
          "FAIL",
          f"{label}: broken outbound lifecycle submit@{ctrl_rec.submit_edge} -> "
          f"local_close@{ctrl_rec.local_close_edge} -> remote_ack@{ctrl_rec.remote_ack_edge}",
        )
      )
    if ctrl_rec.terminal_store_edge is not None and ctrl_rec.terminal_store_edge < ctrl_rec.remote_ack_edge:
      errs.append(
        (
          "FAIL",
          f"{label}: terminal_store@{ctrl_rec.terminal_store_edge} precedes "
          f"remote_ack@{ctrl_rec.remote_ack_edge}",
        )
      )
    if ctrl_rec.wait_release_edge is None:
      errs.append(("INCOMPLETE", f"{label}: missing matching wait_release for txn {ctrl_rec.txn_id}"))
    elif out_rdy is not None:
      if not (ctrl_rec.remote_ack_edge < ctrl_rec.wait_release_edge < out_rdy):
        errs.append(
          (
            "FAIL",
            f"{label}: broken Y publish chain remote_ack@{ctrl_rec.remote_ack_edge} < "
            f"wait_release@{ctrl_rec.wait_release_edge} < OUTPUT_READY@{out_rdy}",
          )
        )

  # Verify real baseline shift >= eff_min_shift on the same target ctx/output
  if base_rec is not None:
    if ctrl_rec.l2_offset is None or base_rec.l2_offset is None:
      errs.append(
        (
          "FAIL",
          f"{label}: missing l2_offset on final Y ACK "
          f"(ctrl={ctrl_rec.l2_offset!r}, base={base_rec.l2_offset!r})",
        )
      )
    elif ctrl_rec.l2_offset != base_rec.l2_offset:
      errs.append(
        (
          "FAIL",
          f"{label}: controlled final Y l2_offset={ctrl_rec.l2_offset} != baseline {base_rec.l2_offset}",
        )
      )
    if ctrl_rec.frame_offset is None or base_rec.frame_offset is None:
      errs.append(
        (
          "FAIL",
          f"{label}: missing frame_offset on final Y ACK "
          f"(ctrl={ctrl_rec.frame_offset!r}, base={base_rec.frame_offset!r})",
        )
      )
    elif ctrl_rec.frame_offset != base_rec.frame_offset:
      errs.append(
        (
          "FAIL",
          f"{label}: controlled final Y frame_offset={ctrl_rec.frame_offset} "
          f"!= baseline {base_rec.frame_offset}",
        )
      )
    shift = ctrl_rec.remote_ack_edge - base_rec.remote_ack_edge
    if shift < eff_min_shift:
      errs.append(
        (
          "FAIL",
          f"{label}: target ctx{contract.target_ctx_slot} final Y remote_ack baseline shift "
          f"{shift} ({ctrl_rec.remote_ack_edge} - {base_rec.remote_ack_edge}) < min_shift {eff_min_shift}",
        )
      )

  # Verify exact bookmark binding to the pre-registered target's delayed final Y ACK
  want_owner = _fmt_owner(ctrl_rec.owner[1], ctrl_rec.owner[2])
  want_track = f"MFE ctx{ctrl_rec.owner[1]} outbound"
  if entry.get("owner") != want_owner:
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r} ({contract.control_name}): owner {entry.get('owner')!r} != "
        f"pre-registered target {want_owner!r} (cannot substitute uninjected peer ctx)",
      )
    )
  if entry.get("track") != want_track:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != {want_track!r}"))
  got_tag_norm = _norm_hex_id(entry.get("tag"))
  want_tag_norm = _norm_hex_id(ctrl_rec.txn_id)
  if got_tag_norm != want_tag_norm or entry.get("tag") != ctrl_rec.txn_id:
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r} ({contract.control_name}): tag/txn {entry.get('tag')!r} != "
        f"target final Y txn {ctrl_rec.txn_id!r}",
      )
    )
  if not (_is_exact_int(entry.get("edge")) and entry.get("edge") == ctrl_rec.remote_ack_edge):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r} ({contract.control_name}): edge {entry.get('edge')!r} != "
        f"target delayed final Y remote_ack@{ctrl_rec.remote_ack_edge}",
      )
    )
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") == ctrl_rec.remote_ack_line):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r} ({contract.control_name}): raw_line {entry.get('raw_line')!r} != "
        f"target remote_ack line {ctrl_rec.remote_ack_line}",
      )
    )
  if entry.get("phase") != "outbound_publish_delayed_target":
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != 'outbound_publish_delayed_target'",
      )
    )
  for null_fld in ("instance", "chain", "pc"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: {null_fld!r} must be null, got {entry.get(null_fld)!r}")
      )
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))
  return errs


def _load_pipe_policy_chain_maps(
  ctx: _BookmarkCheckContext, reg_entry: Mapping[str, Any] | None, target_ctx: int, label: str
) -> tuple[dict[int, tuple[int, int, int]], dict[int, tuple[int, int]], list[Finding]]:
  """Return `(chain -> (phase, lslot, block_pos), chain -> (bank, event))` from slot policy."""
  if reg_entry is None:
    return {}, {}, []
  rel_sub = reg_entry.get("release_relpath")
  if not isinstance(rel_sub, str) or not rel_sub.strip():
    return {}, {}, [("input_error", f"{label}: case_index missing valid release_relpath")]
  slots_map = reg_entry.get("slots_by_ctx")
  if not isinstance(slots_map, Mapping) or str(target_ctx) not in slots_map:
    return {}, {}, [("input_error", f"{label}: case_index missing slots_by_ctx[{target_ctx!r}]")]
  slot_lbl = slots_map[str(target_ctx)]
  if not isinstance(slot_lbl, str) or not slot_lbl.strip():
    return {}, {}, [("input_error", f"{label}: invalid slots_by_ctx[{target_ctx!r}]={slot_lbl!r}")]
  pkg_rel = f"v4_25/{rel_sub}/{slot_lbl}/package.json"
  fp, fp_err = ctx.resolve_regular_file(pkg_rel, f"{label}.policy")
  if fp_err is not None or fp is None:
    return {}, {}, [fp_err or ("INCOMPLETE", f"{label}: missing slot policy {pkg_rel}")]

  pol = load_policy_from_path(fp)
  if not isinstance(pol, Mapping):
    return {}, {}, [("FAIL", f"{label}: cannot extract setup_policy from {pkg_rel}")]
  bmap = policy_chain_block_map(pol)
  be_map: dict[int, tuple[int, int]] = {}
  ch_ord = 0
  for act in pol.get("actions") or ():
    if isinstance(act, Mapping) and act.get("kind") == "chain":
      ch = int(act["chain"]) if _is_exact_int(act.get("chain")) else ch_ord
      bk = _parse_nonneg_int(act.get("am_bank", act.get("bank")))
      ev = _parse_nonneg_int(act.get("event"))
      if bk is None or ev is None:
        return {}, {}, [("FAIL", f"{label}: setup_policy chain {ch} missing bank/event in {pkg_rel}")]
      be_map[ch] = (bk, ev)
      ch_ord += 1
  if not bmap or not be_map:
    return {}, {}, [("FAIL", f"{label}: setup_policy has empty chain map in {pkg_rel}")]
  return bmap, be_map, []


def _analyze_ctrl_c_stall(
  ctx: _BookmarkCheckContext,
  cap_rel: str,
  *,
  target_ctx: int,
  expected_instances: int,
  bmap: Mapping[int, tuple[int, int, int]],
  label: str,
) -> tuple[CtrlCDrainAnalysis | None, list[Finding]]:
  ck = (cap_rel, target_ctx)
  cached = ctx._ctrl_c_cache.get(ck)
  if cached is not None:
    return cached[0], list(cached[1])

  adm, adm_errs = ctx.load_capture_admissions(cap_rel, label)
  if adm is None:
    res: tuple[CtrlCDrainAnalysis | None, list[Finding]] = (None, adm_errs)
    ctx._ctrl_c_cache[ck] = res
    return res
  target_f_ow, ow_err = _unique_admitted_for_ctx(adm, target_ctx, label)
  if ow_err is not None or target_f_ow is None:
    res = (None, [ow_err or ("INCOMPLETE", f"{label}: missing target owner")])
    ctx._ctrl_c_cache[ck] = res
    return res

  st_rel, st_err = ctx.resolve_stream_rel(cap_rel, "passive/probe/stall_and_am.jsonl", f"{label}.stall")
  if st_err is not None or st_rel is None:
    res = (None, [st_err or ("INCOMPLETE", f"{label}: missing stall_and_am.jsonl")])
    ctx._ctrl_c_cache[ck] = res
    return res
  fp, fp_err = ctx.resolve_regular_file(st_rel, f"{label}.stall")
  if fp_err is not None or fp is None:
    res = (None, [fp_err or ("INCOMPLETE", f"{label}: missing {st_rel}")])
    ctx._ctrl_c_cache[ck] = res
    return res

  c0_chains = {ch for ch, (_, _, bp) in bmap.items() if bp == 0}
  c2_chains = {ch for ch, (_, _, bp) in bmap.items() if bp == 2}
  if not c0_chains:
    res = (None, [("FAIL", f"{label}: slot policy missing C0 (block=0) chains")])
    ctx._ctrl_c_cache[ck] = res
    return res
  c0_to_c2: dict[int, int] = {}
  c2_to_c0: dict[int, int] = {}
  for c0_ch, (ph0, ls0, bp0) in bmap.items():
    if bp0 != 0:
      continue
    for c2_ch, (ph2, ls2, bp2) in bmap.items():
      if bp2 == 2 and ph2 == ph0 and ls2 == ls0:
        c0_to_c2[c0_ch] = c2_ch
        c2_to_c0[c2_ch] = c0_ch
        break

  errs: list[Finding] = []
  saw_header = False
  # Per-(inst, ch) drain & MAC tracking for target_f_ow on bank==0
  drain_last: dict[tuple[int, int], int] = {}
  drain_lines_by_edge: dict[tuple[int, int, int], list[int]] = defaultdict(list)
  mac_first_bank0: dict[tuple[int, int], int] = {}
  am0_earliest_by_ch: dict[int, int] = {}

  for ln, raw in iter_jsonl_lines(fp):
    if ln == 1:
      saw_header = True
      try:
        hdr = json.loads(raw)
      except ValueError as exc:
        errs.append(("FAIL", f"{label}: {st_rel}:1 malformed header JSON: {exc}"))
        break
      if isinstance(hdr, Mapping):
        errs.extend(
          ctx.verify_stream_header(
            hdr, adm.manifest_sha256, expected_instances=expected_instances, label=label
          )
        )
      continue
    if '"am_drain"' not in raw and '"preload_mac"' not in raw and '"vrf_mac"' not in raw:
      continue
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {st_rel}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping) or obj.get("event") == "end" or obj.get("trailer") is True:
      continue
    if _parse_nonneg_int(obj.get("diag_zero_or_cancel", 0)):
      continue
    e_val = obj.get("edge")
    inst_val = obj.get("instance")
    if not (_is_exact_int(e_val) and _is_exact_int(inst_val) and 1 <= e_val <= adm.last_edge):
      continue
    if not (0 <= inst_val < expected_instances):
      continue
    if _parse_full_owner(obj.get("owner")) != target_f_ow:
      continue
    ch_val = obj.get("chain")
    bk_val = obj.get("bank")
    if not (_is_exact_int(ch_val) and _is_exact_int(bk_val) and bk_val == 0):
      continue
    sdk = str(obj.get("source_delivery_kind", ""))
    if sdk == "am_drain":
      k = (inst_val, ch_val)
      if k not in drain_last or e_val > drain_last[k]:
        drain_last[k] = e_val
      drain_lines_by_edge[(inst_val, ch_val, e_val)].append(ln)
      if ch_val not in am0_earliest_by_ch or e_val < am0_earliest_by_ch[ch_val]:
        am0_earliest_by_ch[ch_val] = e_val
    elif sdk in ("preload_mac", "vrf_mac"):
      eff = _parse_nonneg_int(obj.get("effective_work", 0)) or 0
      if eff <= 0:
        continue
      k = (inst_val, ch_val)
      if k not in mac_first_bank0 or e_val < mac_first_bank0[k]:
        mac_first_bank0[k] = e_val
      if ch_val not in am0_earliest_by_ch or e_val < am0_earliest_by_ch[ch_val]:
        am0_earliest_by_ch[ch_val] = e_val

  if not saw_header:
    errs.append(("INCOMPLETE", f"{label}: empty {st_rel}"))
  if errs:
    res = (None, errs)
    ctx._ctrl_c_cache[ck] = res
    return res

  c0_keys = [k for k in drain_last if k[1] in c0_chains]
  if not c0_keys:
    res = (
      None,
      [("INCOMPLETE", f"{label}: no target C0 (bank=0) am_drain found for ctx_slot={target_ctx}")],
    )
    ctx._ctrl_c_cache[ck] = res
    return res

  max_edge = max(drain_last[k] for k in c0_keys)
  top_keys = [k for k in c0_keys if drain_last[k] == max_edge]
  if len(top_keys) != 1:
    res = (None, [("FAIL", f"{label}: ambiguous tied max C0 am_drain@{max_edge} across {top_keys}")])
    ctx._ctrl_c_cache[ck] = res
    return res

  exp_inst, exp_c0 = top_keys[0]
  exp_c2 = c0_to_c2.get(exp_c0)
  c2_fmac = mac_first_bank0.get((exp_inst, exp_c2)) if exp_c2 is not None else None
  c2_eam0 = am0_earliest_by_ch.get(exp_c2) if exp_c2 is not None else None
  c0_by_ch = {ch_i: drain_last[(i_i, ch_i)] for (i_i, ch_i) in c0_keys}
  c2_mac_by_ch = {ch_i: fe for (_i_i, ch_i), fe in mac_first_bank0.items() if ch_i in c2_chains}

  out = CtrlCDrainAnalysis(
    owner=target_f_ow,
    instance=exp_inst,
    c0_chain=exp_c0,
    c2_chain=exp_c2,
    last_drain_edge=max_edge,
    lines_at_last_drain=tuple(drain_lines_by_edge[(exp_inst, exp_c0, max_edge)]),
    c2_first_mac_edge=c2_fmac,
    c2_earliest_am0_edge=c2_eam0,
    c0_last_by_chain=c0_by_ch,
    c2_first_mac_by_chain=c2_mac_by_ch,
    c2_to_c0=c2_to_c0,
  )
  res = (out, [])
  ctx._ctrl_c_cache[ck] = res
  return res


def _verify_ctrl_c_edges_and_am0_wait(
  ctx: _BookmarkCheckContext,
  cap_rel: str,
  adm: CaptureAdmissions,
  ctrl_an: CtrlCDrainAnalysis,
  *,
  expected_instances: int,
  c0_event: int | None,
  c2_event: int | None,
  label: str,
) -> list[Finding]:
  """Verify edges.jsonl D + active grant/phase + C0 END -> WAIT -> C2 chain_open (no AM0 preemption)."""
  errs: list[Finding] = []
  grants, g_errs = _load_w1_grants(
    ctx, cap_rel, adm, expected_instances=expected_instances, label=label, required=True
  )
  errs.extend(g_errs)

  ed_rel, ed_err = ctx.resolve_stream_rel(cap_rel, "passive/edges.jsonl", f"{label}.edges")
  if ed_err is not None or ed_rel is None:
    errs.append(ed_err or ("INCOMPLETE", f"{label}: missing edges.jsonl"))
    return errs
  fp, fp_err = ctx.resolve_regular_file(ed_rel, f"{label}.edges")
  if fp_err is not None or fp is None:
    errs.append(fp_err or ("INCOMPLETE", f"{label}: missing {ed_rel}"))
    return errs

  target_ow = ctrl_an.owner
  target_pair = (target_ow[1], target_ow[2])
  edge_tok = str(ctrl_an.last_drain_edge)
  saw_header = False
  drain_row_matched = False
  drain_row_pg: int | None = None
  c0_end_edge: int | None = None
  c0_wait_edge: int | None = None
  c2_open_edge: int | None = None

  for ln, raw in iter_jsonl_lines(fp):
    if ln == 1:
      saw_header = True
      try:
        hdr = json.loads(raw)
      except ValueError as exc:
        errs.append(("FAIL", f"{label}: {ed_rel}:1 malformed header JSON: {exc}"))
        break
      if isinstance(hdr, Mapping):
        errs.extend(
          ctx.verify_stream_header(
            hdr, adm.manifest_sha256, expected_instances=None, label=f"{label}.edges"
          )
        )
      continue
    if (
      "phase_open" not in raw
      and "chain_open" not in raw
      and "wait_success" not in raw
      and '"end":1' not in raw
      and '"end": 1' not in raw
      and edge_tok not in raw
    ):
      continue
    try:
      obj = json.loads(raw)
    except ValueError as exc:
      errs.append(("FAIL", f"{label}: {ed_rel}:{ln} malformed JSON: {exc}"))
      break
    if not isinstance(obj, Mapping) or obj.get("event") == "end" or "instance" not in obj:
      continue
    e_val = obj.get("edge")
    inst_val = obj.get("instance")
    if not (_is_exact_int(e_val) and _is_exact_int(inst_val) and 1 <= e_val <= adm.last_edge):
      continue
    if "phase_open" in raw:
      _merge_edges_phase_open(grants, obj, e_val, adm.last_edge)

    row_f_ow = _parse_full_owner(obj.get("owner"))
    # 1. Confirm D beat at (last_drain_edge, instance) with owner/phase/chain/bank=0
    if e_val == ctrl_an.last_drain_edge and inst_val == ctrl_an.instance:
      if row_f_ow != target_ow:
        errs.append(
          (
            "FAIL",
            f"{label}: edges.jsonl:{ln} at drain edge {e_val} inst {inst_val} has owner {row_f_ow} "
            f"!= target {target_ow}",
          )
        )
      pg_v = obj.get("phase_generation")
      if _is_exact_int(pg_v) and pg_v >= 1:
        drain_row_pg = pg_v
      has_d = any(
        isinstance(dr, Mapping)
        and dr.get("logical_chain") == ctrl_an.c0_chain
        and _parse_nonneg_int(dr.get("am_bank", dr.get("bank", 0))) == 0
        for dr in (obj.get("D") or ())
      )
      if has_d:
        drain_row_matched = True

    # 2. C0 END on (target_ow, instance)
    if inst_val == ctrl_an.instance and row_f_ow == target_ow:
      for ch_st in obj.get("chains") or ():
        if (
          isinstance(ch_st, Mapping)
          and _is_exact_int(ch_st.get("end"))
          and ch_st.get("end") == 1
          and ch_st.get("logical_chain") == ctrl_an.c0_chain
          and c0_end_edge is None
        ):
          c0_end_edge = e_val

    # 3. C0 wait_success on frontend (inst == 0)
    if inst_val == 0 and c0_event is not None:
      for fe in obj.get("frontend") or ():
        if (
          isinstance(fe, Mapping)
          and fe.get("stage") == "wait_success"
          and _parse_owner_pair(fe) == target_pair
          and fe.get("logical_slot") == c0_event
          and c0_wait_edge is None
        ):
          c0_wait_edge = e_val

    # 4. C2 chain_open on transport/entries (inst == 0)
    if inst_val == 0 and ctrl_an.c2_chain is not None:
      for fld in ("transport", "entries"):
        for ent in obj.get(fld) or ():
          if not (
            isinstance(ent, Mapping)
            and ent.get("stage") == "chain_open"
            and _parse_full_owner(ent.get("owner")) == target_ow
          ):
            continue
          has_lch = "logical_chain" in ent and ent.get("logical_chain") is not None
          ch_match = (
            ent.get("logical_chain") == ctrl_an.c2_chain
            if has_lch
            else (c2_event is not None and ent.get("logical_slot") == c2_event)
          )
          slot_ok = (
            c2_event is None or ent.get("logical_slot") is None or ent.get("logical_slot") == c2_event
          )
          if ch_match and slot_ok and c2_open_edge is None:
            c2_open_edge = e_val

  if not saw_header:
    errs.append(("INCOMPLETE", f"{label}: empty {ed_rel}"))
    return errs
  if not drain_row_matched or drain_row_pg is None:
    errs.append(
      (
        "FAIL",
        f"{label}: edges.jsonl missing active C0 D (ch={ctrl_an.c0_chain}, bank=0) with valid "
        f"phase_generation at edge {ctrl_an.last_drain_edge} inst {ctrl_an.instance}",
      )
    )
  elif not grants:
    errs.append(
      ("INCOMPLETE", f"{label}: missing phase grant evidence in w1_budget/edges to verify lease binding")
    )
  elif not _grant_covers(grants, target_pair, ctrl_an.last_drain_edge, ctrl_an.instance, drain_row_pg):
    errs.append(
      (
        "FAIL",
        f"{label}: no active lease grant covers {_fmt_owner(*target_pair)} on VME {ctrl_an.instance} "
        f"phase={drain_row_pg} at drain edge {ctrl_an.last_drain_edge}",
      )
    )
  if c0_end_edge is None:
    errs.append(("INCOMPLETE", f"{label}: missing C0 (ch={ctrl_an.c0_chain}) end=1 in edges.jsonl"))
  elif not (ctrl_an.last_drain_edge < c0_end_edge):
    errs.append(
      ("FAIL", f"{label}: C0 end@{c0_end_edge} not strictly after final C0 drain@{ctrl_an.last_drain_edge}")
    )
  if c0_event is not None and c0_wait_edge is None:
    errs.append(("INCOMPLETE", f"{label}: missing C0 wait_success (event={c0_event}) in edges.jsonl"))
  if ctrl_an.c2_chain is not None and c2_open_edge is None:
    errs.append(("INCOMPLETE", f"{label}: missing C2 (ch={ctrl_an.c2_chain}) chain_open in edges.jsonl"))
  if c0_end_edge is not None and c0_wait_edge is not None and c0_wait_edge < c0_end_edge:
    errs.append(("FAIL", f"{label}: C0 wait_success@{c0_wait_edge} precedes C0 end@{c0_end_edge}"))
  if c0_wait_edge is not None and c2_open_edge is not None and not (c0_wait_edge < c2_open_edge):
    errs.append(
      (
        "FAIL",
        f"{label}: C2 AM0 preemption detected: "
        f"C2 chain_open@{c2_open_edge} <= C0 wait_success@{c0_wait_edge}",
      )
    )
  if c0_end_edge is not None and c2_open_edge is not None and not (c0_end_edge < c2_open_edge):
    errs.append(
      ("FAIL", f"{label}: C2 AM0 preemption detected: C2 chain_open@{c2_open_edge} <= C0 end@{c0_end_edge}")
    )
  if ctrl_an.c2_earliest_am0_edge is not None:
    if c2_open_edge is not None and ctrl_an.c2_earliest_am0_edge <= c2_open_edge:
      errs.append(
        (
          "FAIL",
          f"{label}: C2 AM0 preemption: C2 AM0 activity@{ctrl_an.c2_earliest_am0_edge} "
          f"<= C2 chain_open@{c2_open_edge}",
        )
      )
    if c0_wait_edge is not None and ctrl_an.c2_earliest_am0_edge <= c0_wait_edge:
      errs.append(
        (
          "FAIL",
          f"{label}: C2 AM0 preemption: C2 AM0 activity@{ctrl_an.c2_earliest_am0_edge} "
          f"<= C0 wait_success@{c0_wait_edge}",
        )
      )
  if ctrl_an.c2_chain is not None and ctrl_an.c2_first_mac_edge is None:
    errs.append(("INCOMPLETE", f"{label}: missing C2 (ch={ctrl_an.c2_chain}) AM0 MAC after wait release"))
  return errs


def _verify_d3_ctrl_c_entry(
  ctx: _BookmarkCheckContext,
  idx: int,
  entry: Mapping[str, Any],
  spec: OfficialBookmarkSpec,
  contract: PipeControlContract,
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  rfile = str(entry.get("raw_file", ""))
  if rfile not in spec.raw_relpaths:
    return []
  label = f"D3({contract.control_name})"
  reg_entry, eff_min_shift, errs = _validate_pipe_control_registration(ctx, contract)
  bmap, be_map, pol_errs = _load_pipe_policy_chain_maps(ctx, reg_entry, contract.target_ctx_slot, label)
  errs.extend(pol_errs)
  if not bmap:
    return errs

  cap_rel = spec.raw_capture_relpath or ""
  ctrl_an, ctrl_errs = _analyze_ctrl_c_stall(
    ctx,
    cap_rel,
    target_ctx=contract.target_ctx_slot,
    expected_instances=contract.instances,
    bmap=bmap,
    label=label,
  )
  errs.extend(ctrl_errs)
  base_an, base_errs = _analyze_ctrl_c_stall(
    ctx,
    contract.baseline_capture_relpath,
    target_ctx=contract.target_ctx_slot,
    expected_instances=contract.instances,
    bmap=bmap,
    label=f"{label}.baseline",
  )
  errs.extend(base_errs)

  ctrl_adm, _ = ctx.load_capture_admissions(cap_rel, label)
  base_adm, _ = ctx.load_capture_admissions(contract.baseline_capture_relpath, f"{label}.baseline")
  if ctrl_adm is not None and base_adm is not None and ctrl_adm.manifest_sha256 == base_adm.manifest_sha256:
    errs.append(
      ("input_error", f"{label}: baseline capture shares identical manifest sha256 with controlled capture")
    )

  if ctrl_an is None:
    return errs

  # Verify edges.jsonl D + active grant/phase + C0 END -> WAIT -> C2 AM0 non-preemption
  if ctrl_adm is not None:
    c0_ev_opt = be_map[ctrl_an.c0_chain][1] if ctrl_an.c0_chain in be_map else None
    c2_ev_opt = (
      be_map[ctrl_an.c2_chain][1] if (ctrl_an.c2_chain is not None and ctrl_an.c2_chain in be_map) else None
    )
    errs.extend(
      _verify_ctrl_c_edges_and_am0_wait(
        ctx,
        cap_rel,
        ctrl_adm,
        ctrl_an,
        expected_instances=contract.instances,
        c0_event=c0_ev_opt,
        c2_event=c2_ev_opt,
        label=label,
      )
    )

  # Verify real baseline delta >= eff_min_shift on target C0 chain and C2 successor MACs
  if base_an is not None:
    base_c0_last = base_an.c0_last_by_chain.get(ctrl_an.c0_chain)
    if base_c0_last is None:
      errs.append(
        (
          "INCOMPLETE",
          f"{label}: baseline missing C0 chain {ctrl_an.c0_chain} am_drain "
          f"for ctx{contract.target_ctx_slot}",
        )
      )
    else:
      shift = ctrl_an.last_drain_edge - base_c0_last
      if shift < eff_min_shift:
        errs.append(
          (
            "FAIL",
            f"{label}: C0 (ch={ctrl_an.c0_chain}) final drain baseline shift {shift} "
            f"({ctrl_an.last_drain_edge} - {base_c0_last}) < min_shift {eff_min_shift}",
          )
        )
    if ctrl_an.c2_chain is not None and ctrl_an.c2_first_mac_edge is not None:
      base_c2_mac = base_an.c2_first_mac_by_chain.get(ctrl_an.c2_chain)
      if base_c2_mac is None:
        errs.append(
          (
            "INCOMPLETE",
            f"{label}: baseline missing C2 chain {ctrl_an.c2_chain} AM0 MAC "
            f"for ctx{contract.target_ctx_slot}",
          )
        )
      else:
        c2_shift = ctrl_an.c2_first_mac_edge - base_c2_mac
        if c2_shift < eff_min_shift:
          errs.append(
            (
              "FAIL",
              f"{label}: C2 (ch={ctrl_an.c2_chain}) AM0 MAC baseline shift {c2_shift} "
              f"({ctrl_an.c2_first_mac_edge} - {base_c2_mac}) < min_shift {eff_min_shift}",
            )
          )
    for c2_ch, ctrl_c2_mac in sorted(ctrl_an.c2_first_mac_by_chain.items()):
      paired_c0 = ctrl_an.c2_to_c0.get(c2_ch)
      if paired_c0 is not None and paired_c0 in ctrl_an.c0_last_by_chain:
        if ctrl_c2_mac <= ctrl_an.c0_last_by_chain[paired_c0]:
          errs.append(
            (
              "FAIL",
              f"{label}: C2 AM0 preemption: C2 (ch={c2_ch}) MAC@{ctrl_c2_mac} "
              f"<= paired C0 (ch={paired_c0}) drain@{ctrl_an.c0_last_by_chain[paired_c0]}",
            )
          )
      if c2_ch != ctrl_an.c2_chain and c2_ch in base_an.c2_first_mac_by_chain:
        peer_c2_shift = ctrl_c2_mac - base_an.c2_first_mac_by_chain[c2_ch]
        if peer_c2_shift < eff_min_shift:
          errs.append(
            (
              "FAIL",
              f"{label}: C2 (ch={c2_ch}) AM0 MAC baseline shift {peer_c2_shift} "
              f"({ctrl_c2_mac} - {base_an.c2_first_mac_by_chain[c2_ch]}) < min_shift {eff_min_shift}",
            )
          )

  # Verify exact bookmark binding to final target C0 D (cannot pick another D!)
  want_owner = _fmt_owner(ctrl_an.owner[1], ctrl_an.owner[2])
  want_track = f"VME {ctrl_an.instance} / D"
  if entry.get("owner") != want_owner:
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: owner {entry.get('owner')!r} != target {want_owner!r}")
    )
  if not (_is_exact_int(entry.get("instance")) and entry.get("instance") == ctrl_an.instance):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: instance {entry.get('instance')!r} != final C0 D instance "
        f"{ctrl_an.instance}",
      )
    )
  if entry.get("track") != want_track:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != {want_track!r}"))
  if not (_is_exact_int(entry.get("chain")) and entry.get("chain") == ctrl_an.c0_chain):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: chain {entry.get('chain')!r} != final C0 D chain "
        f"{ctrl_an.c0_chain} (cannot substitute another D)",
      )
    )
  if not (_is_exact_int(entry.get("edge")) and entry.get("edge") == ctrl_an.last_drain_edge):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: edge {entry.get('edge')!r} != final C0 D edge "
        f"{ctrl_an.last_drain_edge} (cannot substitute an earlier or different D)",
      )
    )
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") in ctrl_an.lines_at_last_drain):
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: raw_line {entry.get('raw_line')!r} not in final C0 D lines "
        f"{list(ctrl_an.lines_at_last_drain)}",
      )
    )
  if entry.get("phase") != "delayed_final_c0_drain":
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != 'delayed_final_c0_drain'")
    )
  for null_fld in ("pc", "tag"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: {null_fld!r} must be null, got {entry.get(null_fld)!r}")
      )
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))
  return errs


# ---------------------------------------------------------------------------
# D3: Independent JSON bookmark verifiers (11+11 Cancel + Static Counterexamples)
# ---------------------------------------------------------------------------
def _analyze_cancel_run(
  ctx: _BookmarkCheckContext, cr: CancelRunSpec
) -> tuple[CancelRunAnalysis | None, list[Finding]]:
  cached = ctx._cancel_cache.get(cr.run_id)
  if cached is not None:
    return cached[0], list(cached[1])

  label = f"D3(CANCEL:{cr.run_id})"
  svc_rel = f"{cr.raw_capture_relpath}/passive/services.json"
  man_rel = f"{cr.raw_capture_relpath}/passive/manifest.json"
  bnd_rel = f"{cr.raw_capture_relpath}/passive/boundary.json"

  svc, svc_err = ctx.load_json_mapping(svc_rel, f"{label}.services")
  man_fp, man_fp_err = ctx.resolve_regular_file(man_rel, f"{label}.manifest")
  if man_fp_err is None:
    man, man_err = ctx.load_json_mapping(man_rel, f"{label}.manifest")
  else:
    man, man_err = None, man_fp_err
  bnd, bnd_err = ctx.load_json_mapping(bnd_rel, f"{label}.boundary")

  errs: list[Finding] = []
  for e in (svc_err, man_err, bnd_err):
    if e is not None:
      errs.append(e)
  if svc is None or man is None or man_fp is None or bnd is None:
    res: tuple[CancelRunAnalysis | None, list[Finding]] = (None, errs)
    ctx._cancel_cache[cr.run_id] = res
    return res

  # 1. Identity checks across services.json, manifest.json, and boundary.json
  if svc.get("cancel_point") != cr.mode:
    errs.append(
      (
        "input_error",
        f"{label}: services.json cancel_point={svc.get('cancel_point')!r} != expected {cr.mode!r}",
      )
    )
  if not (_is_exact_int(svc.get("instances")) and svc.get("instances") == cr.instances):
    errs.append(
      ("input_error", f"{label}: services.json instances={svc.get('instances')!r} != {cr.instances}")
    )
  if man.get("cancel_point") != cr.mode:
    errs.append(
      ("input_error", f"{label}: manifest.json cancel_point={man.get('cancel_point')!r} != {cr.mode!r}")
    )
  if not (_is_exact_int(man.get("instances")) and man.get("instances") == cr.instances):
    errs.append(
      ("input_error", f"{label}: manifest.json instances={man.get('instances')!r} != {cr.instances}")
    )
  man_sha = ctx.file_sha256(man_rel, man_fp)
  if bnd.get("session") != man_sha:
    errs.append(
      (
        "input_error",
        f"{label}: boundary.json session {bnd.get('session')!r} != manifest sha256 {man_sha!r}",
      )
    )

  # 2. Same-DUT continuous execution without port_reset or timeout
  if svc.get("same_dut_continuous") is not True:
    errs.append(
      ("FAIL", f"{label}: services.json same_dut_continuous={svc.get('same_dut_continuous')!r} != True")
    )
  if svc.get("port_reset_called") is not False:
    errs.append(
      ("FAIL", f"{label}: services.json port_reset_called={svc.get('port_reset_called')!r} != False")
    )
  if svc.get("timeout_seen") is True:
    errs.append(("FAIL", f"{label}: services.json timeout_seen=True forbidden"))

  # 3. window_edges & cancel_reuse_anchors strict causal order
  we = svc.get("window_edges")
  ca = svc.get("cancel_reuse_anchors")
  le = svc.get("late_echoes")
  if not isinstance(we, Mapping):
    errs.append(("INCOMPLETE", f"{label}: services.json missing window_edges"))
  if not isinstance(ca, Mapping):
    errs.append(("INCOMPLETE", f"{label}: services.json missing cancel_reuse_anchors"))
  if not isinstance(le, Mapping):
    errs.append(("INCOMPLETE", f"{label}: services.json missing late_echoes aggregate summary"))
  if not (isinstance(we, Mapping) and isinstance(ca, Mapping) and isinstance(le, Mapping)):
    res = (None, errs)
    ctx._cancel_cache[cr.run_id] = res
    return res

  def _req_we(k: str) -> int | None:
    v = we.get(k)
    if not _is_exact_int(v) or v < 1:
      errs.append(("FAIL", f"{label}: invalid window_edges.{k}={v!r}"))
      return None
    return v

  g1_s = _req_we("gen1_start")
  g1_e = _req_we("gen1_end")
  r_s = _req_we("reset_start")
  r_e = _req_we("reset_end")
  g2_s = _req_we("gen2_start")
  g2_e = _req_we("gen2_end")
  tot_e = _req_we("total_posedges")

  bnd_last = bnd.get("last_edge")
  if tot_e is not None:
    if not (_is_exact_int(bnd_last) and bnd_last == tot_e):
      errs.append(("FAIL", f"{label}: boundary.json last_edge={bnd_last!r} != total_posedges={tot_e}"))
  if (
    g1_s is not None
    and g1_e is not None
    and r_s is not None
    and r_e is not None
    and g2_s is not None
    and g2_e is not None
    and tot_e is not None
  ):
    if not (1 <= g1_s <= g1_e <= r_s <= r_e < g2_s <= g2_e <= tot_e):
      errs.append(("FAIL", f"{label}: invalid window_edges ordering: {dict(we)}"))

  def _req_ca(k: str) -> int | None:
    v = ca.get(k)
    if not _is_exact_int(v) or v < 1 or (tot_e is not None and v > tot_e):
      errs.append(("FAIL", f"{label}: invalid cancel_reuse_anchors.{k}={v!r}"))
      return None
    return v

  g1_acc = _req_ca("gen1_accept")
  c_trig = _req_ca("cancel_trigger")
  c_wire = _req_ca("cancel_wire")
  g1_set = _req_ca("gen1_settle")
  g2_inst = _req_ca("gen2_install_e_plus_1")
  g2_adm = _req_ca("gen2_admit")
  le_inj = _req_ca("late_echo_inject")
  g2_done = _req_ca("gen2_complete")

  rphases = ca.get("reset_phases")
  rp_edges: dict[str, int] = {}
  if not isinstance(rphases, Mapping):
    errs.append(("INCOMPLETE", f"{label}: cancel_reuse_anchors missing reset_phases"))
  else:
    prev_pe = 0
    for pname in _CANCEL_RESET_PHASE_ORDER:
      pv = rphases.get(pname)
      if not _is_exact_int(pv) or pv < 1 or (tot_e is not None and pv > tot_e):
        errs.append(("FAIL", f"{label}: invalid reset_phases.{pname}={pv!r}"))
        continue
      if pv < prev_pe:
        errs.append(("FAIL", f"{label}: reset phase order violated at {pname}@{pv} < {prev_pe}"))
      rp_edges[pname] = pv
      prev_pe = pv

  if (
    g1_acc is not None
    and c_trig is not None
    and c_wire is not None
    and g1_set is not None
    and g2_inst is not None
    and g2_adm is not None
    and le_inj is not None
    and g2_done is not None
    and len(rp_edges) == len(_CANCEL_RESET_PHASE_ORDER)
  ):
    first_rp = rp_edges[_CANCEL_RESET_PHASE_ORDER[0]]
    last_rp = rp_edges[_CANCEL_RESET_PHASE_ORDER[-1]]
    if not (g1_acc < c_trig <= c_wire <= g1_set < first_rp):
      errs.append(
        (
          "FAIL",
          f"{label}: invalid pre-reset anchor order ({g1_acc}, {c_trig}, {c_wire}, {g1_set}, {first_rp})",
        )
      )
    if not (last_rp < g2_inst <= g2_adm < le_inj < g2_done):
      errs.append(
        (
          "FAIL",
          f"{label}: invalid post-reset anchor order ({last_rp}, {g2_inst}, {g2_adm}, {le_inj}, {g2_done})",
        )
      )
    if g1_e is not None and g1_set != g1_e:
      errs.append(("FAIL", f"{label}: gen1_settle={g1_set} != window_edges.gen1_end={g1_e}"))
    if r_e is not None and last_rp != r_e:
      errs.append(("FAIL", f"{label}: RESUME_DONE={last_rp} != window_edges.reset_end={r_e}"))
    if g2_e is not None and g2_done != g2_e:
      errs.append(("FAIL", f"{label}: gen2_complete={g2_done} != window_edges.gen2_end={g2_e}"))

  # 4. Cross-check services.json top-level reset_phases list when present
  rp_top = svc.get("reset_phases")
  if rp_top is not None:
    if not isinstance(rp_top, list) or len(rp_top) != len(_CANCEL_RESET_PHASE_ORDER):
      errs.append(("FAIL", f"{label}: services.json reset_phases must have 7 ordered phases"))
    else:
      for want_name, item in zip(_CANCEL_RESET_PHASE_ORDER, rp_top, strict=True):
        if (
          not isinstance(item, Mapping)
          or item.get("phase") != want_name
          or item.get("ack_edge") != rp_edges.get(want_name)
        ):
          errs.append(
            (
              "FAIL",
              f"{label}: services.json reset_phases entry {item!r} disagrees with cancel_reuse_anchors",
            )
          )

  # 5. Boundary evidence cross-check (distinguishes wire boundary handshakes from services.json aggregates!)
  msgs = bnd.get("messages")
  if not isinstance(msgs, list) or not msgs:
    errs.append(("INCOMPLETE", f"{label}: boundary.json missing non-empty messages"))
  else:
    bnd_acks: dict[str, int] = {}
    bnd_drain_mask: int | None = None
    bnd_cancels: list[int] = []
    bnd_run_begins: list[int] = []
    for msg in msgs:
      if not isinstance(msg, Mapping):
        continue
      mtype = msg.get("type")
      me = msg.get("edge")
      flds = msg.get("fields")
      if not _is_exact_int(me):
        continue
      if mtype == "RESET_PHASE_ACK" and isinstance(flds, Mapping):
        ph = str(flds.get("phase", ""))
        bnd_acks[ph] = me
        if ph == "DRAIN" and _is_exact_int(flds.get("evidence_mask")):
          bnd_drain_mask = int(flds["evidence_mask"])
      elif mtype == "CANCEL_TASK":
        bnd_cancels.append(me)
      elif mtype == "RUN_BEGIN":
        bnd_run_begins.append(me)
    if len(rp_edges) == len(_CANCEL_RESET_PHASE_ORDER) and bnd_acks != rp_edges:
      errs.append(
        (
          "FAIL",
          f"{label}: boundary.json RESET_PHASE_ACK {bnd_acks} != services.json reset_phases {rp_edges}",
        )
      )
    if bnd_drain_mask != _CANCEL_DRAIN_FULL_MASK:
      errs.append(
        (
          "FAIL",
          f"{label}: boundary.json DRAIN RESET_PHASE_ACK evidence_mask={bnd_drain_mask!r} "
          f"!= expected 0x{_CANCEL_DRAIN_FULL_MASK:x}",
        )
      )
    if c_wire is not None and (not bnd_cancels or bnd_cancels[0] != c_wire):
      errs.append(
        (
          "FAIL",
          f"{label}: boundary.json first CANCEL_TASK edge {bnd_cancels[:1]!r} != cancel_wire {c_wire}",
        )
      )
    if g2_s is not None and bnd_run_begins != [1, g2_s]:
      errs.append(
        ("FAIL", f"{label}: boundary.json RUN_BEGIN edges {bnd_run_begins!r} != continuous [1, {g2_s}]")
      )

  # 6. Raw aggregate late-echo rejection verification (N1: services.json aggregate, zero accepted)
  if le.get("any_echo_accepted") is not False:
    errs.append(
      ("FAIL", f"{label}: late_echoes.any_echo_accepted={le.get('any_echo_accepted')!r} != False")
    )
  if le.get("stale_bind_rejected") is not True:
    errs.append(
      ("FAIL", f"{label}: late_echoes.stale_bind_rejected={le.get('stale_bind_rejected')!r} != True")
    )
  got_inj = le.get("inject_edge")
  if le_inj is not None and (not _is_exact_int(got_inj) or got_inj != le_inj):
    errs.append(
      (
        "FAIL",
        f"{label}: late_echoes.inject_edge={got_inj!r} != cancel_reuse_anchors.late_echo_inject={le_inj}",
      )
    )
  if "stale_bind_reject_edge" in le and le_inj is not None and le.get("stale_bind_reject_edge") != le_inj:
    errs.append(
      (
        "FAIL",
        f"{label}: late_echoes.stale_bind_reject_edge={le.get('stale_bind_reject_edge')!r} != {le_inj}",
      )
    )
  if "cancel_faults_delta" in le and le.get("cancel_faults_delta") != 0:
    errs.append(
      ("FAIL", f"{label}: late_echoes.cancel_faults_delta={le.get('cancel_faults_delta')!r} != 0")
    )
  for req_delta in (
    "stale_mem_rsps_delta",
    "stale_cancels_delta",
    "stale_retires_delta",
    "wire_ev_refused_delta",
    "group_last_use_gen_mismatch_rejected_delta",
  ):
    dv = le.get(req_delta)
    if not (_is_exact_int(dv) and dv >= 1):
      errs.append(
        ("FAIL", f"{label}: late_echoes.{req_delta}={dv!r} must be >= 1 (cannot forge zero rejection)")
      )
  for opt_delta in (
    "reset_req_rejects_delta",
    "group_last_use_stale_delta",
    "group_reset_ack_rejected_delta",
  ):
    if opt_delta in le:
      dv = le.get(opt_delta)
      if not (_is_exact_int(dv) and dv >= 1):
        errs.append(("FAIL", f"{label}: late_echoes.{opt_delta}={dv!r} must be >= 1"))
  for nested_k in ("hardware_rejections", "python_group_rejections"):
    nested = le.get(nested_k)
    if isinstance(nested, Mapping):
      for nk, nv in nested.items():
        if nk in le and le[nk] != nv:
          errs.append(
            ("FAIL", f"{label}: late_echoes.{nested_k}.{nk}={nv!r} disagrees with top-level {le[nk]!r}")
          )

  if errs or c_trig is None or le_inj is None:
    res = (None, errs)
    ctx._cancel_cache[cr.run_id] = res
    return res

  out = CancelRunAnalysis(cancel_trigger=c_trig, late_echo_inject=le_inj)
  res = (out, [])
  ctx._cancel_cache[cr.run_id] = res
  return res


def _verify_d3_cancel_entry(
  ctx: _BookmarkCheckContext,
  idx: int,
  entry: Mapping[str, Any],
  spec: OfficialBookmarkSpec,
  cr: CancelRunSpec,
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  rfile = str(entry.get("raw_file", ""))
  if rfile not in spec.raw_relpaths:
    return []
  analysis, raw_errs = _analyze_cancel_run(ctx, cr)
  errs = list(raw_errs)
  is_reuse = spec.role == "d3_cancel_reuse"
  want_owner = "gen1->reset->gen2" if is_reuse else "stale_gen1_rejected_by_gen2"
  want_phase = "7_phase_reset_continuous" if is_reuse else "post_reset_gen2"

  if entry.get("track") != "Boundary / Reset":
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != 'Boundary / Reset'")
    )
  if entry.get("owner") != want_owner:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: owner {entry.get('owner')!r} != {want_owner!r}"))
  if entry.get("phase") != want_phase:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != {want_phase!r}"))
  for null_fld in ("instance", "chain", "pc", "tag", "compressed"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: {null_fld!r} must be null, got {entry.get(null_fld)!r}")
      )
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") == 1):
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: JSON bookmark raw_line {entry.get('raw_line')!r} != 1")
    )
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))

  if analysis is not None:
    want_edge = analysis.cancel_trigger if is_reuse else analysis.late_echo_inject
    if not (_is_exact_int(entry.get("edge")) and entry.get("edge") == want_edge):
      anchor_lbl = "cancel_trigger" if is_reuse else "late_echo_inject"
      errs.append(
        (
          "FAIL",
          f"D3 bookmark[{idx}] {bname!r}: edge {entry.get('edge')!r} != services.cancel_reuse_anchors."
          f"{anchor_lbl} {want_edge}",
        )
      )
  return errs


def _verify_static_ex5_ce(ctx: _BookmarkCheckContext, idx: int, entry: Mapping[str, Any]) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  errs: list[Finding] = []
  for null_fld in ("edge", "instance", "chain", "pc", "tag", "compressed"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: static JSON counterexample {null_fld!r} must be null")
      )
  if entry.get("track") != "Oracle / Ex5":
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != 'Oracle / Ex5'"))
  if entry.get("owner") != "ctx0+ctx1":
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: owner {entry.get('owner')!r} != 'ctx0+ctx1'"))
  if entry.get("phase") != "stage1+stage2":
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != 'stage1+stage2'"))
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") == 1):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: raw_line {entry.get('raw_line')!r} != 1"))
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))

  rfile = str(entry.get("raw_file", ""))
  doc, jerr = ctx.load_json_mapping(rfile, f"D3({bname})")
  if jerr is not None or doc is None:
    if jerr is not None:
      errs.append(jerr)
    return errs
  if doc.get("schema") != "cn_cu_v4_ex5_counterexamples/v1":
    errs.append(
      ("input_error", f"D3 bookmark[{idx}] {bname!r}: unexpected JSON schema {doc.get('schema')!r}")
    )
    return errs
  ctxs = doc.get("contexts")
  if not isinstance(ctxs, Mapping) or not {"ctx0", "ctx1"}.issubset(set(ctxs.keys())):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: ex5_counterexamples missing ctx0/ctx1"))
    return errs
  has_rounding_diff = False
  for ck in ("ctx0", "ctx1"):
    cd = ctxs.get(ck)
    if not isinstance(cd, Mapping):
      errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: malformed contexts.{ck}"))
      continue
    wt = cd.get("wrong_transpose")
    sa = cd.get("skipped_add")
    wr = cd.get("wrong_rounding")
    if not isinstance(wt, Mapping) or not isinstance(sa, Mapping) or not isinstance(wr, Mapping):
      errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: contexts.{ck} missing diff sections"))
      continue
    ftk = wt.get("first_tk_diff")
    fy = wt.get("first_y_diff")
    if (
      not isinstance(ftk, Mapping)
      or not _RE_BF16_HEX.fullmatch(str(ftk.get("correct_tk_hex", "")))
      or not _RE_BF16_HEX.fullmatch(str(ftk.get("wrong_untransposed_hex", "")))
      or ftk.get("correct_tk_hex") == ftk.get("wrong_untransposed_hex")
    ):
      errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: contexts.{ck} vacuous/invalid first_tk_diff"))
    if (
      not isinstance(fy, Mapping)
      or not _RE_BF16_HEX.fullmatch(str(fy.get("oracle_y_hex", "")))
      or not _RE_BF16_HEX.fullmatch(str(fy.get("wrong_transpose_y_hex", "")))
      or fy.get("oracle_y_hex") == fy.get("wrong_transpose_y_hex")
    ):
      errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: contexts.{ck} vacuous/invalid first_y_diff"))
    if (
      not _RE_BF16_HEX.fullmatch(str(sa.get("oracle_t_hex", "")))
      or not _RE_BF16_HEX.fullmatch(str(sa.get("skipped_add_c_hex", "")))
      or sa.get("oracle_t_hex") == sa.get("skipped_add_c_hex")
    ):
      errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: contexts.{ck} vacuous/invalid skipped_add"))
    pfd = wr.get("primary_first_diff")
    if isinstance(pfd, Mapping):
      h_vals = [str(v) for k, v in pfd.items() if k.endswith("_hex") and _RE_BF16_HEX.fullmatch(str(v))]
      if len(h_vals) >= 2 and len(set(h_vals)) >= 2:
        has_rounding_diff = True
  if not has_rounding_diff:
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: ex5_counterexamples lacks non-vacuous wrong_rounding witness",
      )
    )
  return errs


def _verify_static_backpressure_hold(
  ctx: _BookmarkCheckContext, idx: int, entry: Mapping[str, Any]
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  errs: list[Finding] = []
  for null_fld in ("edge", "instance", "chain", "pc", "tag", "compressed"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: static JSON counterexample {null_fld!r} must be null")
      )
  if entry.get("track") != "Task ctx0 (W1/phase/retire)":
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != 'Task ctx0 (W1/phase/retire)'",
      )
    )
  if entry.get("owner") != "ctx0_gen0":
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: owner {entry.get('owner')!r} != 'ctx0_gen0'"))
  if entry.get("phase") != "option_a_3cycle_hold":
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != 'option_a_3cycle_hold'")
    )
  if not (_is_exact_int(entry.get("raw_line")) and entry.get("raw_line") == 1):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: raw_line {entry.get('raw_line')!r} != 1"))
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))

  rfile = str(entry.get("raw_file", ""))
  doc, jerr = ctx.load_json_mapping(rfile, f"D3({bname})")
  if jerr is not None or doc is None:
    if jerr is not None:
      errs.append(jerr)
    return errs
  for id_k, want_v in (
    ("id", "wait_for_future_release"),
    ("category", "DEADLOCK_GUARD"),
    ("layer", "w1_admission"),
    ("enforcement_scope", "w1_admission"),
    ("python_replay_kind", "w1_wait_for_future_release"),
    ("config_relpath", "configs/cu_c2_n3.yaml"),
  ):
    if doc.get(id_k) != want_v:
      errs.append(
        ("input_error", f"D3 bookmark[{idx}] {bname!r}: {rfile} {id_k}={doc.get(id_k)!r} != {want_v!r}")
      )
  if doc.get("reason_code") != "W1_PREMATURE_ADMIT_REFUSED":
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: reason_code={doc.get('reason_code')!r} "
        "!= W1_PREMATURE_ADMIT_REFUSED",
      )
    )
  if not (_is_exact_int(doc.get("hold_cycles")) and doc.get("hold_cycles") == 3):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: hold_cycles={doc.get('hold_cycles')!r} != 3"))
  if not (_is_exact_int(doc.get("task_a_pairs")) and doc.get("task_a_pairs") == 2):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: task_a_pairs={doc.get('task_a_pairs')!r} != 2"))
  if not (_is_exact_int(doc.get("task_b_pairs")) and doc.get("task_b_pairs") == 2):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: task_b_pairs={doc.get('task_b_pairs')!r} != 2"))
  zse = doc.get("zero_illegal_side_effects")
  if (
    not isinstance(zse, Mapping)
    or zse.get("verified") is not True
    or zse.get("posedge_count") != 0
    or zse.get("w1_credits_leaked") != 0
  ):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: invalid zero_illegal_side_effects={zse!r}"))
  return errs


def _verify_ex5_mid_phase_no_release(
  ctx: _BookmarkCheckContext, idx: int, entry: Mapping[str, Any], spec: OfficialBookmarkSpec
) -> list[Finding]:
  bname = str(entry.get("bookmark", ""))
  rfile = str(entry.get("raw_file", ""))
  if rfile not in spec.raw_relpaths:
    return []
  errs: list[Finding] = []
  if entry.get("phase") != "stage1_release_only":
    errs.append(
      ("FAIL", f"D3 bookmark[{idx}] {bname!r}: phase {entry.get('phase')!r} != 'stage1_release_only'")
    )
  for null_fld in ("instance", "chain", "pc", "tag"):
    if entry.get(null_fld) is not None:
      errs.append(
        ("FAIL", f"D3 bookmark[{idx}] {bname!r}: {null_fld!r} must be null, got {entry.get(null_fld)!r}")
      )
  if not (_is_exact_int(entry.get("line_index")) and entry.get("line_index") == 0):
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: line_index {entry.get('line_index')!r} != 0"))
  ow_s = entry.get("owner")
  om = _RE_SINGLE_OWNER.fullmatch(ow_s) if isinstance(ow_s, str) else None
  if om is None:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: invalid single owner {ow_s!r}"))
    return errs
  want_pair = (int(om.group(1)), int(om.group(2)))
  want_track = f"Task ctx{want_pair[0]} (W1/phase/retire)"
  if entry.get("track") != want_track:
    errs.append(("FAIL", f"D3 bookmark[{idx}] {bname!r}: track {entry.get('track')!r} != {want_track!r}"))
  bm_edge = entry.get("edge")
  if not _is_exact_int(bm_edge) or bm_edge < 1:
    return errs

  fp, fp_err = ctx.resolve_regular_file(rfile, f"D3({bname})")
  if fp_err is not None or fp is None:
    return errs
  early_commit = False
  post_commit = False
  for ln, raw in iter_jsonl_lines(fp):
    if ln == 1:
      continue
    try:
      obj = json.loads(raw)
    except ValueError:
      continue
    if not isinstance(obj, Mapping):
      continue
    if obj.get("event_kind") != "tile_matrix_last_use_commit":
      continue
    if _parse_owner_pair(obj.get("owner")) != want_pair:
      continue
    ce = obj.get("edge")
    if _is_exact_int(ce):
      if ce <= bm_edge:
        early_commit = True
      else:
        post_commit = True
  if early_commit:
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: found MATRIX_LAST_USE commit at or before "
        f"Stage-1 release@{bm_edge}",
      )
    )
  if not post_commit:
    errs.append(
      (
        "FAIL",
        f"D3 bookmark[{idx}] {bname!r}: missing post-Stage-2 MATRIX_LAST_USE commit "
        f"after release@{bm_edge}",
      )
    )
  return errs


# ---------------------------------------------------------------------------
# Identity binding, roster closure & generic JSONL row verification
# ---------------------------------------------------------------------------
def _bind_entry_spec(
  entry: Mapping[str, Any], idx: int, *, require_all_families: bool
) -> tuple[OfficialBookmarkSpec | None, list[Finding]]:
  """Bind one bookmark to its pre-registered spec and reject identity/cross-run/relabel tampers."""
  errs: list[Finding] = []
  bname = str(entry.get("bookmark", ""))
  fam = str(entry.get("family", ""))
  kind = str(entry.get("kind", ""))
  case_s = str(entry.get("case", ""))
  mode_s = str(entry.get("mode", ""))
  run_s = str(entry.get("run", ""))
  rfile = str(entry.get("raw_file", ""))

  if not bname or not fam or not kind or not run_s:
    errs.append(
      (
        "input_error",
        f"bookmark[{idx}] missing required identity field(s): "
        f"bookmark={bname!r}, family={fam!r}, kind={kind!r}, run={run_s!r}",
      )
    )
    return None, errs

  # Special case: EX5/TK (40 coordinate bookmarks)
  if fam == "EX5/TK":
    if kind != "positive":
      errs.append(("input_error", f"bookmark[{idx}] {bname!r}: EX5/TK kind={kind!r} != 'positive'"))
    if run_s in OFFICIAL_ARCHIVE_RUN_CONTRACTS:
      cap_rel = str(OFFICIAL_ARCHIVE_RUN_CONTRACTS[run_s]["raw_capture_relpath"])
      if not rfile.startswith(f"{cap_rel}/passive/"):
        errs.append(
          (
            "input_error",
            f"bookmark[{idx}] {bname!r}: cross-run raw_file {rfile!r} outside {cap_rel}/passive/",
          )
        )
    return None, errs

  # Check static JSON path reverse binding (cannot relabel or redirect static counterexample JSON!)
  if rfile in _STATIC_JSON_SPEC_BY_PATH:
    s_spec = _STATIC_JSON_SPEC_BY_PATH[rfile]
    if (
      bname != s_spec.bookmark
      or fam != s_spec.family
      or kind != s_spec.kind
      or case_s != s_spec.case
      or mode_s != s_spec.mode
      or run_s != s_spec.run
    ):
      errs.append(
        (
          "input_error",
          f"bookmark[{idx}] {bname!r}: static JSON {rfile!r} identity/relabel mismatch "
          f"(got {(bname, fam, kind, case_s, mode_s, run_s)!r}, expected "
          f"{(s_spec.bookmark, s_spec.family, s_spec.kind, s_spec.case, s_spec.mode, s_spec.run)!r})",
        )
      )
    return s_spec, errs

  # Check reverse mapping from raw_file -> official capture run (catches run-rename bypass!)
  raw_owner_run = _official_run_for_raw_file(rfile)
  if raw_owner_run is not None and run_s != raw_owner_run:
    errs.append(
      (
        "input_error",
        f"bookmark[{idx}] {bname!r}: cross-run path substitution: raw_file {rfile!r} belongs to "
        f"official run {raw_owner_run!r}, not declared run {run_s!r}",
      )
    )

  # Direct (run, bookmark) lookup
  spec = SPEC_BY_RUN_BOOKMARK.get((run_s, bname))
  if spec is not None:
    if fam != spec.family or kind != spec.kind or case_s != spec.case or mode_s != spec.mode:
      errs.append(
        (
          "input_error",
          f"bookmark[{idx}] {bname!r}: official identity/label mismatch "
          f"(got fam={fam!r}, kind={kind!r}, case={case_s!r}, mode={mode_s!r}; "
          f"expected fam={spec.family!r}, kind={spec.kind!r}, case={spec.case!r}, mode={spec.mode!r})",
        )
      )
    if rfile not in spec.raw_relpaths:
      errs.append(
        (
          "input_error",
          f"bookmark[{idx}] {bname!r}: raw_file {rfile!r} not in official allowed paths "
          f"{list(spec.raw_relpaths)!r}",
        )
      )
    return spec, errs

  # Check if bookmark name is a strictly-bound canonical name moved to a wrong run!
  by_name = SPECS_BY_BOOKMARK.get(bname)
  if by_name is not None:
    strict_cands = [s for s in by_name if s.role in _STRICT_BOUND_ROLES]
    if strict_cands:
      errs.append(
        (
          "input_error",
          f"bookmark[{idx}] {bname!r}: canonical bookmark bound to run(s) "
          f"{sorted({s.run for s in strict_cands})!r}, got {run_s!r}",
        )
      )
      return strict_cands[0] if len(strict_cands) == 1 else None, errs
    if run_s in OFFICIAL_ARCHIVE_RUN_CONTRACTS:
      errs.append(
        ("input_error", f"bookmark[{idx}] {bname!r}: bookmark name not valid on official run {run_s!r}")
      )
      return None, errs

  # Check if run_s (or raw_owner_run) is an official run with registered bookmarks -> relabeling!
  eff_run = raw_owner_run if (raw_owner_run is not None and raw_owner_run in SPECS_BY_RUN) else run_s
  run_specs = SPECS_BY_RUN.get(eff_run)
  if run_specs is not None:
    allowed_names = sorted({s.bookmark for s in run_specs})
    errs.append(
      (
        "input_error",
        f"bookmark[{idx}] {bname!r}: relabeled or unregistered bookmark on official run {eff_run!r} "
        f"(expected one of {allowed_names!r})",
      )
    )
    return None, errs

  # Check if run_s is in the 108 official runs (even without registered bookmarks)
  if run_s in OFFICIAL_ARCHIVE_RUN_CONTRACTS:
    cap_rel = str(OFFICIAL_ARCHIVE_RUN_CONTRACTS[run_s]["raw_capture_relpath"])
    if not rfile.startswith(f"{cap_rel}/passive/"):
      errs.append(
        (
          "input_error",
          f"bookmark[{idx}] {bname!r}: cross-run raw_file {rfile!r} outside {cap_rel}/passive/",
        )
      )
    errs.append(
      ("input_error", f"bookmark[{idx}] {bname!r}: unexpected bookmark on official run {run_s!r}")
    )
    return None, errs

  # Non-official synthetic run (e.g. synth/dual in local archive tests)
  if require_all_families:
    errs.append(
      ("FAIL", f"bookmark[{idx}] {bname!r}: unregistered non-official run {run_s!r} in full archive")
    )
  return None, errs


def _verify_generic_jsonl_row(
  idx: int,
  entry: Mapping[str, Any],
  row: Mapping[str, Any],
  *,
  rfile: str,
  rline: int,
  spec: OfficialBookmarkSpec | None,
) -> list[Finding]:
  """Verify raw JSONL row edge, exact owner (no 16-bit guess), instance/track, and stream event."""
  errs: list[Finding] = []
  bname = str(entry.get("bookmark", ""))
  fam = str(entry.get("family", ""))

  bm_edge = entry.get("edge")
  row_edge = row.get("edge", row.get("edge_ordinal"))
  if not _is_exact_int(bm_edge) or not _is_exact_int(row_edge) or bm_edge != row_edge:
    errs.append(
      (
        "FAIL",
        f"bookmark[{idx}] {bname!r}: edge {bm_edge} != raw_line {rline} edge {row_edge!r} in {rfile}",
      )
    )

  # Strict exact owner match (NEVER guess or mask low 16 bits of ctx_generation!)
  bm_owner = entry.get("owner")
  om = _RE_SINGLE_OWNER.fullmatch(bm_owner) if isinstance(bm_owner, str) else None
  if om is None and fam in ("LMD/0", "LMD/1", "LMD/2", "LMD/3", "LAST_USE", "Y_VISIBLE"):
    errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: invalid single owner {bm_owner!r}"))
  elif om is not None:
    want_c = int(om.group(1))
    want_g = int(om.group(2))
    row_pair = _parse_owner_pair(row.get("owner"))
    if row_pair is None:
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: owner {bm_owner} has no valid owner mapping on raw_line {rline} "
          f"in {rfile}",
        )
      )
    else:
      got_c, got_g = row_pair
      if got_c != want_c or got_g != want_g:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {bname!r}: owner {bm_owner} != "
            f"raw_line {rline} owner ctx{got_c}_gen{got_g} in {rfile}",
          )
        )

  # Strict instance & track alignment on per-instance streams (`edges.jsonl`, `stall_and_am.jsonl`)
  bm_inst = entry.get("instance")
  bm_track = str(entry.get("track", ""))
  has_row_inst = "instance" in row and _is_exact_int(row.get("instance"))
  row_inst = int(row["instance"]) if has_row_inst else None

  if _is_exact_int(bm_inst):
    if row_inst is None:
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: declares instance={bm_inst} "
          f"on stream row without instance in {rfile}",
        )
      )
    elif row_inst != bm_inst:
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: instance {bm_inst} != "
          f"raw_line {rline} instance {row_inst} in {rfile}",
        )
      )
    tm = _RE_VME_TRACK.match(bm_track)
    if tm is not None and int(tm.group(1)) != bm_inst:
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: track {bm_track!r} disagrees with instance {bm_inst}")
      )
  elif bm_inst is None and row_inst is not None:
    errs.append(
      (
        "FAIL",
        f"bookmark[{idx}] {bname!r}: null instance on per-instance stream row "
        f"(instance={row_inst}) in {rfile}",
      )
    )

  # Family-specific stream-event checks (respecting source stream schemas)
  if fam == "FOUR_MAC":
    if bm_track != "VME 0..3 / M" or bm_inst != "0,1,2,3":
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: FOUR_MAC requires track='VME 0..3 / M', instance='0,1,2,3'")
      )
    sdk = str(row.get("source_delivery_kind", ""))
    eff = _parse_nonneg_int(row.get("effective_work", 0)) or 0
    diag_z = _parse_nonneg_int(row.get("diag_zero_or_cancel", 0)) or 0
    if row_inst not in (0, 1, 2, 3) or sdk not in ("preload_mac", "vrf_mac") or eff <= 0 or diag_z != 0:
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: raw_line {rline} is not an effective MAC row "
          f"(inst={row_inst}, sdk={sdk!r}, eff={eff}, diag={diag_z})",
        )
      )
  elif fam == "FOUR_MAC_PARTIAL_GRANT":
    if bm_track != "VME 0..3 / M" or not isinstance(bm_inst, str) or not bm_inst.strip():
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: FOUR_MAC_PARTIAL_GRANT invalid track/missing instances")
      )
    else:
      missing_set = {p.strip() for p in bm_inst.split(",") if p.strip()}
      if row_inst is None or str(row_inst) in missing_set:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {bname!r}: active MAC raw_line {rline} instance {row_inst} conflicts with "
            f"missing_instances={bm_inst!r}",
          )
        )
    sdk = str(row.get("source_delivery_kind", ""))
    eff = _parse_nonneg_int(row.get("effective_work", 0)) or 0
    diag_z = _parse_nonneg_int(row.get("diag_zero_or_cancel", 0)) or 0
    if sdk not in ("preload_mac", "vrf_mac") or eff <= 0 or diag_z != 0:
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: partial-grant raw_line {rline} is not an effective MAC row")
      )
  elif fam in ("LMD/0", "LMD/1", "LMD/2", "LMD/3"):
    want_i = int(fam.split("/")[1])
    if bm_inst != want_i or bm_track != f"VME {want_i} / L,M,D":
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: {fam} requires instance={want_i} and track='VME {want_i} / L,M,D'",
        )
      )
    sdk = str(row.get("source_delivery_kind", ""))
    diag_z = _parse_nonneg_int(row.get("diag_zero_or_cancel", 0)) or 0
    if sdk not in ("preload_l_write", "vrf_l_write", "preload_mac", "vrf_mac", "am_drain") or diag_z != 0:
      errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: {fam} raw_line {rline} invalid sdk={sdk!r}"))
  elif fam == "LMD_NONADJACENT_PAIRWISE_ONLY":
    lm_e = entry.get("lm_edge")
    md_e = entry.get("md_edge")
    egap = entry.get("edge_gap")
    if (
      not _is_exact_int(lm_e)
      or not _is_exact_int(md_e)
      or not _is_exact_int(egap)
      or egap <= 1
      or abs(md_e - lm_e) != egap
      or bm_edge != lm_e
    ):
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: invalid non-adjacent pairwise gap metadata ({lm_e}, {md_e}, {egap})",
        )
      )
    if _is_exact_int(bm_inst) and bm_track != f"VME {bm_inst} / L,M,D":
      errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: track {bm_track!r} != 'VME {bm_inst} / L,M,D'"))
  elif fam == "LAST_USE":
    if row.get("event_kind") != "tile_matrix_last_use_commit":
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: LAST_USE raw_line {rline} event_kind={row.get('event_kind')!r} "
          "!= 'tile_matrix_last_use_commit'",
        )
      )
    if bm_inst is not None:
      errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: LAST_USE instance must be null"))
    if om is not None:
      want_lu_tr = f"Task ctx{int(om.group(1))} (W1/phase/retire)"
      if bm_track != want_lu_tr:
        errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: track {bm_track!r} != {want_lu_tr!r}"))
  elif spec is not None and spec.role == "core_last_use_ex5_mid":
    if row.get("event_kind") != "tile_phase_release":
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: EX5 mid-phase raw_line {rline} event_kind={row.get('event_kind')!r} "
          "!= 'tile_phase_release'",
        )
      )
    if _parse_nonneg_int(row.get("last_use_locked", 0)) != 0:
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: EX5 mid-phase raw_line {rline} has non-zero last_use_locked")
      )
  elif fam == "Y_VISIBLE":
    if (
      row.get("event_kind") != "remote_write_ack"
      or row.get("direction") != "outbound"
      or _parse_nonneg_int(row.get("remote_ack")) != 1
    ):
      errs.append(
        (
          "FAIL",
          f"bookmark[{idx}] {bname!r}: Y_VISIBLE raw_line {rline} is not outbound remote_write_ack==1",
        )
      )
    if bm_inst is not None:
      errs.append(("FAIL", f"bookmark[{idx}] {bname!r}: Y_VISIBLE instance must be null"))
    if om is not None and bm_track != f"MFE ctx{int(om.group(1))} outbound":
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: track {bm_track!r} != 'MFE ctx{int(om.group(1))} outbound'")
      )
    if entry.get("tag") != row.get("txn_id"):
      errs.append(
        ("FAIL", f"bookmark[{idx}] {bname!r}: tag {entry.get('tag')!r} != raw txn_id {row.get('txn_id')!r}")
      )

  return errs


# ---------------------------------------------------------------------------
# Main production entry point (called directly by cu_v4_archive_verifier._verify_bookmarks)
# ---------------------------------------------------------------------------
def verify_bookmarks_semantics(
  root: Path,
  bookmarks_path: Path,
  *,
  require_all_families: bool = True,
  trace_processor_bin: Path | None = None,
) -> tuple[list[dict[str, Any]], list[Finding]]:
  """Independently verify derived/bookmarks.json locally without trusting producer or manifest."""
  errs: list[Finding] = []
  if bookmarks_path.is_symlink():
    return [], [("input_error", f"derived/bookmarks.json must not be a symlink: {bookmarks_path}")]
  if not bookmarks_path.is_file():
    return [], [("INCOMPLETE", f"missing required derived/bookmarks.json: {bookmarks_path}")]
  try:
    doc = json.loads(bookmarks_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return [], [("FAIL", f"malformed derived/bookmarks.json: {exc}")]
  if not isinstance(doc, Mapping):
    return [], [("FAIL", "derived/bookmarks.json root must be a JSON object")]
  entries_raw = doc.get("bookmarks")
  if not isinstance(entries_raw, list) or not entries_raw:
    return [], [("FAIL", "derived/bookmarks.json missing non-empty 'bookmarks' list")]
  if "bookmark_count" in doc:
    bc = doc.get("bookmark_count")
    if not _is_exact_int(bc) or bc != len(entries_raw):
      errs.append(
        ("FAIL", f"derived/bookmarks.json bookmark_count={bc!r} != len(bookmarks)={len(entries_raw)}")
      )

  ctx = _BookmarkCheckContext(
    root, require_all_families=require_all_families, trace_processor_bin=trace_processor_bin
  )
  entries: list[dict[str, Any]] = []
  jsonl_checks: dict[str, list[tuple[int, dict[str, Any], OfficialBookmarkSpec | None]]] = defaultdict(list)
  ex5_entries: list[tuple[int, Mapping[str, Any]]] = []
  seen_families: set[str] = set()
  seen_ce_families: set[str] = set()
  seen_run_bm: set[tuple[str, str]] = set()
  seen_specs: set[tuple[str, str]] = set()
  wt_entries_by_run: dict[str, list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)
  lmd_stitched_count = 0

  for idx, raw_entry in enumerate(entries_raw):
    if not isinstance(raw_entry, Mapping):
      errs.append(("FAIL", f"bookmark[{idx}] is not an object"))
      continue
    entry = dict(raw_entry)
    entries.append(entry)

    bname = str(entry.get("bookmark", ""))
    fam = str(entry.get("family", ""))
    kind = str(entry.get("kind", ""))
    run_s = str(entry.get("run", ""))
    rfile = str(entry.get("raw_file", ""))
    rsha = str(entry.get("raw_sha256", ""))

    if fam:
      seen_families.add(fam)
    if kind == "counterexample" and fam:
      seen_ce_families.add(fam)
    if fam == "EX5/TK":
      ex5_entries.append((idx, entry))
    if fam == "LMD_STITCHED_ONLY":
      lmd_stitched_count += 1

    rb_key = (run_s, bname)
    if run_s and bname:
      if rb_key in seen_run_bm:
        errs.append(("FAIL", f"bookmark[{idx}] duplicate (run, bookmark) entry: {rb_key!r}"))
      seen_run_bm.add(rb_key)

    # 1. Official roster identity binding (catches cross-run, relabeling, renaming!)
    spec, id_errs = _bind_entry_spec(entry, idx, require_all_families=require_all_families)
    errs.extend(id_errs)
    if spec is not None:
      seen_specs.add((spec.run, spec.bookmark))

    # 2. Safe file existence, symlink hygiene & SHA-256 verification
    fp, path_err = ctx.resolve_regular_file(rfile, f"bookmark[{idx}] {bname!r}")
    if path_err is not None or fp is None:
      errs.append(path_err or ("INCOMPLETE", f"bookmark[{idx}] raw_file missing: {rfile}"))
      continue
    got_sha = ctx.file_sha256(rfile, fp)
    if got_sha != rsha:
      errs.append(("FAIL", f"bookmark[{idx}] raw_sha256 mismatch for {rfile}: {got_sha} != {rsha}"))
      continue

    rline = entry.get("raw_line")
    bm_edge_val = entry.get("edge")
    is_jsonl = rfile.endswith(".jsonl") or rfile.endswith(".jsonl.gz")
    if is_jsonl:
      want_comp = _expected_compressed_for_path(rfile)
      if "compressed" in entry and entry.get("compressed") != want_comp:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {bname!r}: compressed {entry.get('compressed')!r} "
            f"!= {want_comp!r} for {rfile}",
          )
        )
      if not _is_exact_int(rline) or rline < 1:
        errs.append(
          ("FAIL", f"bookmark[{idx}] {bname!r}: missing or invalid raw_line {rline!r} for {rfile}")
        )
      elif not _is_exact_int(bm_edge_val) or bm_edge_val < 1:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {bname!r}: JSONL bookmark requires integer edge >= 1, got {bm_edge_val!r}",
          )
        )
      else:
        jsonl_checks[rfile].append((idx, entry, spec))
    elif rfile.endswith(".json"):
      if bm_edge_val is None and fam not in (
        "EX5_COUNTEREXAMPLE",
        "LAST_USE_COUNTEREXAMPLE",
        "LMD_STITCHED_ONLY",
      ):
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {bname!r}: "
            "null edge only allowed on oracle/policy/controlled JSON counterexamples",
          )
        )
      jobj, jerr = ctx.load_json_mapping(rfile, f"bookmark[{idx}] {bname!r}")
      if jerr is not None or jobj is None:
        if jerr is not None:
          errs.append(jerr)
        continue
    else:
      errs.append(("input_error", f"bookmark[{idx}] {bname!r}: unsupported raw_file extension {rfile!r}"))
      continue

    # 3. Dispatch family/role-specific independent semantic verifiers
    if spec is not None:
      if spec.role in ("d1_whole_task_hold", "d1_whole_task_peer_open"):
        wt_entries_by_run[spec.run].append((idx, entry))
      elif spec.role == "d2_end_scope":
        errs.extend(_verify_d2_end_scope_entry(ctx, idx, entry, spec))
      elif spec.role == "d3_ctrl_f":
        errs.extend(_verify_d3_ctrl_f_entry(ctx, idx, entry, spec, OFFICIAL_PIPE_CONTROL_BY_RUN[spec.run]))
      elif spec.role == "d3_ctrl_c":
        errs.extend(_verify_d3_ctrl_c_entry(ctx, idx, entry, spec, OFFICIAL_PIPE_CONTROL_BY_RUN[spec.run]))
      elif spec.role in ("d3_cancel_reuse", "d3_cancel_late_echo"):
        errs.extend(_verify_d3_cancel_entry(ctx, idx, entry, spec, OFFICIAL_CANCEL_RUNS[spec.run]))
      elif spec.role == "d3_static_ex5_ce":
        errs.extend(_verify_static_ex5_ce(ctx, idx, entry))
      elif spec.role == "d3_static_backpressure":
        errs.extend(_verify_static_backpressure_hold(ctx, idx, entry))
      elif spec.role == "core_last_use_ex5_mid":
        errs.extend(_verify_ex5_mid_phase_no_release(ctx, idx, entry, spec))
    elif run_s in OFFICIAL_WHOLE_TASK_RUNS:
      wt_entries_by_run[run_s].append((idx, entry))

    # 4. R29 strict gap==1 adjacent-cycle contract for LMD_STITCHED_ONLY
    if fam == "LMD_STITCHED_ONLY":
      obs_kind = entry.get("observation_kind")
      lm_e = entry.get("lm_edge")
      md_e = entry.get("md_edge")
      egap = entry.get("edge_gap")
      if not _is_exact_int(lm_e) or not _is_exact_int(md_e) or abs(md_e - lm_e) != 1 or egap != 1:
        errs.append(
          (
            "FAIL",
            f"R29 bookmark[{idx}] {bname!r}: LMD_STITCHED_ONLY MUST be an adjacent "
            f"t/t+1 (edge_gap==1) counterexample, got lm_edge={lm_e!r}, md_edge={md_e!r}, "
            f"edge_gap={egap!r} (non-adjacent windows like 367-cycle gaps cannot substitute)",
          )
        )
      elif obs_kind == CONTROLLED_LMD_OBSERVATION_KIND:
        if entry.get("is_dut_observation") is not False:
          errs.append(
            (
              "FAIL",
              f"R29 bookmark[{idx}] {bname!r}: controlled LMD counterexample MUST set "
              "is_dut_observation=False",
            )
          )
        else:
          if bm_edge_val is not None:
            errs.append(
              (
                "FAIL",
                f"R29 bookmark[{idx}] {bname!r}: controlled synthetic LMD_STITCHED_ONLY "
                "must have edge=None",
              )
            )
          doc_lmd, lmd_jerr = ctx.load_json_mapping(rfile, f"R29({bname})")
          if lmd_jerr is not None:
            errs.append(lmd_jerr)
          elif doc_lmd is not None:
            if (
              doc_lmd.get("lm_edge") != lm_e
              or doc_lmd.get("md_edge") != md_e
              or doc_lmd.get("instance") != entry.get("instance")
            ):
              errs.append(
                ("FAIL", f"R29 bookmark[{idx}] {bname!r}: controlled LMD metadata disagrees with {rfile}")
              )
          errs.extend(verify_lmd_adjacent_counterexample(root, fp, trace_processor_bin=ctx.tp_bin))
      elif obs_kind == REAL_DUT_LMD_OBSERVATION_KIND:
        if entry.get("is_dut_observation") is not True or not is_jsonl:
          errs.append(
            (
              "FAIL",
              f"R29 bookmark[{idx}] {bname!r}: REAL_DUT_OBSERVATION LMD_STITCHED_ONLY "
              "requires is_dut_observation=True and raw JSONL stream backing",
            )
          )
        else:
          errs.extend(verify_real_dut_lmd_adjacent_bookmark(root, entry))
      else:
        errs.append(
          (
            "FAIL",
            f"R29 bookmark[{idx}] {bname!r}: LMD_STITCHED_ONLY missing valid "
            f"observation_kind ({obs_kind!r})",
          )
        )

  # 5. Execute paired D1 whole-task verification for every whole-task run touched
  for wt_run_id, wt_items in sorted(wt_entries_by_run.items()):
    errs.extend(_verify_d1_whole_task_run(ctx, OFFICIAL_WHOLE_TASK_RUNS[wt_run_id], wt_items))

  # 6. Single-pass per-file generic JSONL verification (raw_line, edge, exact owner, instance/track, header)
  for rfile, items in sorted(jsonl_checks.items()):
    fp = root / rfile
    wanted_lines = {int(it["raw_line"]) for _idx, it, _sp in items}
    wanted_lines.add(1)
    max_line = max(wanted_lines)
    captured: dict[int, str] = {}
    for ln, raw in iter_jsonl_lines(fp):
      if ln in wanted_lines:
        captured[ln] = raw
      if ln >= max_line:
        break

    # Cross-run stream header & row identity authentication when manifest.json exists
    raw_run = _official_run_for_raw_file(rfile)
    cap_man_sha: str | None = None
    if raw_run is not None and 1 in captured:
      cap_rel = str(OFFICIAL_ARCHIVE_RUN_CONTRACTS[raw_run]["raw_capture_relpath"])
      exp_n_val = OFFICIAL_ARCHIVE_RUN_CONTRACTS[raw_run].get("expected_instances")
      exp_n = int(exp_n_val) if _is_exact_int(exp_n_val) else None
      try:
        hdr_obj = json.loads(captured[1])
      except ValueError:
        hdr_obj = None
      if isinstance(hdr_obj, Mapping):
        man_rel = f"{cap_rel}/passive/manifest.json"
        man_fp = root / man_rel
        if man_fp.is_symlink():
          errs.append(("input_error", f"stream {rfile}: manifest symlink forbidden: {man_rel}"))
        elif man_fp.is_file():
          cap_man_sha = ctx.file_sha256(man_rel, man_fp)
        elif require_all_families:
          errs.append(("INCOMPLETE", f"stream {rfile}: missing required manifest.json: {man_rel}"))
        errs.extend(
          ctx.verify_stream_header(hdr_obj, cap_man_sha, expected_instances=exp_n, label=f"stream {rfile}")
        )

    for idx, it, spec in items:
      rline = int(it["raw_line"])
      raw_text = captured.get(rline)
      if raw_text is None:
        errs.append(
          (
            "INCOMPLETE",
            f"bookmark[{idx}] {it.get('bookmark')!r}: raw_line {rline} missing/out of range in {rfile}",
          )
        )
        continue
      try:
        row = json.loads(raw_text)
      except ValueError as exc:
        errs.append(("FAIL", f"bookmark[{idx}] raw_line {rline} invalid JSON in {rfile}: {exc}"))
        continue
      if not isinstance(row, Mapping):
        errs.append(("FAIL", f"bookmark[{idx}] raw_line {rline} not JSON object in {rfile}"))
        continue
      if cap_man_sha is not None and "run" in row and row.get("run") != cap_man_sha:
        errs.append(
          (
            "input_error",
            f"bookmark[{idx}] {it.get('bookmark')!r}: raw_line {rline} run {row.get('run')!r} "
            f"!= manifest sha256 {cap_man_sha!r} (cross-run row stitching)",
          )
        )
      errs.extend(_verify_generic_jsonl_row(idx, it, row, rfile=rfile, rline=rline, spec=spec))

  if lmd_stitched_count > 1:
    errs.append(
      ("FAIL", f"derived/bookmarks.json duplicate LMD_STITCHED_ONLY entries ({lmd_stitched_count} > 1)")
    )

  # 7. R23 independent Ex5 40-coordinate verification
  if ex5_entries or require_all_families:
    errs.extend(
      verify_ex5_coordinate_bookmarks(
        root,
        ex5_entries,
        require_all_40=require_all_families,
        sha_cache=ctx.sha_cache,
        missing_verdict="INCOMPLETE",
      )
    )

  # 8. Production full-archive completeness closure (cannot delete any mandatory anchor!)
  if require_all_families:
    for req_spec in OFFICIAL_BOOKMARK_SPECS:
      if not req_spec.mandatory:
        continue
      if (req_spec.run, req_spec.bookmark) not in seen_specs:
        errs.append(
          (
            "INCOMPLETE",
            f"derived/bookmarks.json missing mandatory official bookmark "
            f"{req_spec.bookmark!r} on run {req_spec.run!r} ({req_spec.role})",
          )
        )
    if lmd_stitched_count == 0:
      errs.append(
        ("INCOMPLETE", "derived/bookmarks.json missing mandatory LMD_STITCHED_ONLY counterexample bookmark")
      )
    missing_fams = sorted(set(REQUIRED_BOOKMARK_FAMILIES) - seen_families)
    if missing_fams:
      errs.append(
        ("INCOMPLETE", f"derived/bookmarks.json missing required bookmark families: {missing_fams}")
      )
    missing_ce = sorted(set(REQUIRED_COUNTEREXAMPLE_FAMILIES) - seen_ce_families)
    if missing_ce:
      errs.append(
        ("INCOMPLETE", f"derived/bookmarks.json missing required counterexample families: {missing_ce}")
      )

  return entries, errs


__all__ = [
  "OFFICIAL_BOOKMARK_SPECS",
  "OFFICIAL_CANCEL_RUNS",
  "OFFICIAL_END_SCOPE_LEGS",
  "OFFICIAL_PIPE_CONTROL_BY_RUN",
  "OFFICIAL_PIPE_CONTROL_CONTRACTS",
  "OFFICIAL_WHOLE_TASK_RUNS",
  "REQUIRED_BOOKMARK_FAMILIES",
  "REQUIRED_COUNTEREXAMPLE_FAMILIES",
  "SPEC_BY_RUN_BOOKMARK",
  "CancelRunSpec",
  "OfficialBookmarkSpec",
  "PipeControlContract",
  "WholeTaskRunSpec",
  "verify_bookmarks_semantics",
]
