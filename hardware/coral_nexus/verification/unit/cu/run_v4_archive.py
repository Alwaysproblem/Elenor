"""Card V4-27: Official §6 derived trace builder, self-contained archive packager & offline verifier CLI.

Builds:
  <out>/
    v4_25/                    (clean copy of V4-25 attempt batch)
    v4_26/                    (clean copy of V4-26 attempt batch)
    derived/                  (README.md, index.json, bookmarks.json, ex5_counterexamples.json, 108 runs)
    formal/                   (V4-24 3-layer LeanHardware audit + synchronized COI + warm reuse + DAG)
    gates/                    (sources verify, G1, G1 --scope cu, C022, 6+3 JUnit, R25, 41-case v2 neg)
    witnesses/                (0o444 copies of V4-25 & V4-26 external witnesses)
    tools/                    (trace_processor_shell, llvm-objdump, py_deps/, replay_offline.py, snapshot)
    archive_manifest.json     (SHA-256 & byte size of every member)
    receipt.json              (machine verdict capped at READY_FOR_USER_TRACE_REVIEW)

And publishes outside <out> (0o444):
  <tar-out>                   (deterministic normalized 0o444/0o555 self-contained tarball)
  <tar-out>.sha256
  <external-witness-out>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tarfile
import zipfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

_REPO_ROOT = Path(__file__).resolve().parents[5]
if str(_REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(_REPO_ROOT))

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (  # noqa: E402
  REQUIRED_REVIEW_STATE,
  VERDICT_EXIT,
  verify_derived_and_archive,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_contracts import (  # noqa: E402
  CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
  CONTROLLED_LMD_OBSERVATION_KIND,
  EXPECTED_ARCHIVE_RUN_COUNT,
  EXPECTED_LEGACY_RUN_IDS,
  EXPECTED_UCE_RUN_COUNT,
  REAL_DUT_LMD_OBSERVATION_KIND,
  build_lmd_adjacent_cycle_counterexample,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (  # noqa: E402
  DEFAULT_MAX_EVENTS_PER_VOLUME,
  DEFAULT_OBJDUMP_BIN,
  DEFAULT_TRACE_PROCESSOR_BIN,
  DerivedTraceError,
  build_elf_index,
  build_ex5_512_table,
  build_ex5_first_diff_counterexamples,
  detect_capture_profile,
  emit_perfetto_traces,
  extract_raw_capture_facts,
  generate_and_verify_disasm,
  run_perfetto_sql_audit,
  sha256_file,
  write_trace_txt,
)
from hardware.coral_nexus.verification.checkers.cu_v4_negative_gate import (  # noqa: E402
  BATCH_MODE_OFFICIAL,
  VERIFIER_SNAPSHOT_FILES,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import (  # noqa: E402
  verify_r27_formal_and_gates,
)
from hardware.coral_nexus.verification.unit.cu.stage_v4_r27_gates import (  # noqa: E402
  stage_r27_formal_and_gates,
)
from pipeline_validator.cosim.run import REPO_ROOT  # noqa: E402


@dataclass(frozen=True)
class DerivedRunSpec:
  run_id: str
  group: str  # "formal_15" | "slot_swap_5" | "architecture" | "repair" | "profile" | "peak"
  case_label: str
  mode_label: str
  raw_capture_relpath: str  # relative to archive root
  out_subdir: str  # relative to derived/
  stem: str
  require_four_mac: bool = False
  require_triple_instances: tuple[int, ...] | None = None
  require_empty_triple: bool = False
  is_ex5: bool = False
  stage2_preload: bool = False
  bookmark_tags: tuple[str, ...] = ()
  note: str = ""


def build_official_run_roster() -> list[DerivedRunSpec]:
  """Complete V4-27 derived run roster covering Plan §6, §8.3, §9.1 & B5."""
  roster: list[DerivedRunSpec] = []

  # Group A: All 15 formal example pairs
  examples = (
    ("cu_n4_pow", "Ex1 pure-RVV pow"),
    ("cu_n4_matmul", "Ex2 2-block matmul (shared A)"),
    ("cu_n4_matmul_kloop", "Ex3 8-slice K-loop preload"),
    ("cu_n4_matmul_relu", "Ex4 fused matmul + ReLU"),
    ("cu_n4_matmul_add_matmul", "Ex5 2-phase 4-chain matmul+add+matmul"),
  )
  for ex, desc in examples:
    for mode in ("ctx0", "ctx1", "dual"):
      btags: tuple[str, ...] = ("Y_VISIBLE",)
      if ex == "cu_n4_matmul_relu":
        btags = ("LAST_USE", "Y_VISIBLE")
      elif ex == "cu_n4_matmul_add_matmul":
        btags = ("EX5/TK", "LAST_USE", "Y_VISIBLE") if mode == "dual" else ("EX5/TK", "Y_VISIBLE")
      roster.append(
        DerivedRunSpec(
          run_id=f"{ex}/{mode}",
          group="formal_15",
          case_label=ex,
          mode_label=mode,
          raw_capture_relpath=f"v4_25/runs/{ex}/{mode}",
          out_subdir=f"{ex}/{mode}",
          stem=f"{ex}_{mode}",
          is_ex5=(ex == "cu_n4_matmul_add_matmul"),
          bookmark_tags=btags,
          note=desc,
        )
      )

  # Group B: All 5 formal slot-swap controls
  for ex, desc in examples:
    roster.append(
      DerivedRunSpec(
        run_id=f"{ex}/slot_swap",
        group="slot_swap_5",
        case_label=ex,
        mode_label="slot_swap",
        raw_capture_relpath=f"v4_25/runs/{ex}/slot_swap",
        out_subdir=f"{ex}/slot_swap",
        stem=f"{ex}_slot_swap",
        is_ex5=(ex == "cu_n4_matmul_add_matmul"),
        bookmark_tags=("EX5/TK", "Y_VISIBLE") if ex == "cu_n4_matmul_add_matmul" else ("Y_VISIBLE",),
        note=f"{desc} (slot-swap ctx0->B, ctx1->A)",
      )
    )

  # Group C1: FOUR_MAC (all 4 subcases)
  for sub, req_fm, note in (
    ("default_2plus2", True, "FOUR_MAC uninjected 2+2 hard gate + partial-grant counter-evidence"),
    ("slot_swap_2plus2", True, "FOUR_MAC slot-swap 2+2"),
    ("reverse_submit_2plus2", True, "FOUR_MAC reverse-submit [1,0] 2+2"),
    ("single_side_backpressure_2plus2", False, "FOUR_MAC single-side backpressure control"),
  ):
    roster.append(
      DerivedRunSpec(
        run_id=f"four_mac_n4_2plus2/{sub}",
        group="architecture",
        case_label="four_mac_n4_2plus2",
        mode_label=sub,
        raw_capture_relpath=f"v4_25/architecture/four_mac_n4_2plus2/{sub}",
        out_subdir=f"architecture/four_mac_n4_2plus2/{sub}",
        stem=f"four_mac_{sub}",
        require_four_mac=req_fm,
        bookmark_tags=("FOUR_MAC",) if sub == "default_2plus2" else (),
        note=note,
      )
    )

  # Group C2: Per-instance triple L/M/D across N=1..4
  for name, insts, btags in (
    ("triple_lmd_n1", (0,), ("LMD/0", "Y_VISIBLE")),
    ("triple_lmd_n2_1plus1", (0, 1), ("LMD/0", "LMD/1")),
    ("triple_lmd_n3_2plus1", (0, 1, 2), ("LMD/0", "LMD/1", "LMD/2")),
    ("triple_lmd_n4_2plus2", (0, 1, 2, 3), ("LMD/0", "LMD/1", "LMD/2", "LMD/3", "Y_VISIBLE")),
  ):
    roster.append(
      DerivedRunSpec(
        run_id=f"{name}/full_pool",
        group="architecture",
        case_label=name,
        mode_label="full_pool",
        raw_capture_relpath=f"v4_25/architecture/{name}/full_pool",
        out_subdir=f"architecture/{name}/full_pool",
        stem=f"{name}_full_pool",
        require_triple_instances=insts,
        bookmark_tags=btags,
        note=f"Per-instance triple L/M/D full-pool witness ({name})",
      )
    )

  # Group C3: All 8 pipe_controls (Controls B, C, E, F x N=1, N=4)
  for ctrl, note, btags in (
    ("ctrl_b_hold_c0_mac_n1", "Control B (N=1): hold C0 MAC consume -> C2 operand write waits", ()),
    ("ctrl_b_hold_c0_mac_n4", "Control B (N=4): hold C0 MAC consume -> C2 operand write waits", ()),
    ("ctrl_c_hold_c0_drain_n1", "Control C (N=1): delayed C0 drain -> C2 waits for AM0 safe release", ()),
    (
      "ctrl_c_hold_c0_drain_n4",
      "Control C (N=4): delayed C0 drain -> C2 waits for AM0 safe release",
      ("LMD_DELAYED_DRAIN",),
    ),
    ("ctrl_e_delay_write_y0_n1", "Control E (N=1): delay Y0 write -> C1 advances, Y2 waits", ()),
    ("ctrl_e_delay_write_y0_n4", "Control E (N=4): delay Y0 write -> C1 advances, Y2 waits", ()),
    (
      "ctrl_f_delay_write_final_y_n1",
      "Control F (N=1): delayed final Y remote ACK blocks early OUTPUT_READY",
      ("Y_VISIBLE_DELAYED",),
    ),
    (
      "ctrl_f_delay_write_final_y_n4",
      "Control F (N=4): delayed final Y remote ACK blocks early OUTPUT_READY",
      ("Y_VISIBLE_DELAYED",),
    ),
  ):
    roster.append(
      DerivedRunSpec(
        run_id=f"pipe_controls/{ctrl}",
        group="repair",
        case_label="pipe_controls",
        mode_label=ctrl,
        raw_capture_relpath=f"v4_25/architecture/pipe_controls/{ctrl}",
        out_subdir=f"architecture/pipe_controls/{ctrl}",
        stem=ctrl,
        bookmark_tags=btags,
        note=note,
      )
    )

  # Group C4: All 4 P1-05 narrowed END scope legs
  for leg, note in (
    ("baseline", "P1-05 baseline uninjected"),
    ("related_store_held", "P1-05 counterexample: related store held >=250 cyc blocks C0 END"),
    ("disjoint_p_delayed", "P1-05 positive: disjoint own prefetch delayed >=350 cyc, C0 END advances"),
    ("peer_ctx1_move_delayed", "P1-05 positive: peer ctx1 move delayed >=350 cyc, ctx0 C0 END advances"),
  ):
    roster.append(
      DerivedRunSpec(
        run_id=f"repair_p1_05_narrowed_end_scope/{leg}",
        group="repair",
        case_label="repair_p1_05_narrowed_end_scope",
        mode_label=leg,
        raw_capture_relpath=f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{leg}",
        out_subdir=f"architecture/repair_p1_05_narrowed_end_scope/{leg}",
        stem=f"end_scope_{leg}",
        bookmark_tags=("END_SCOPE",),
        note=note,
      )
    )

  # Group C5: All 11 continuous same-DUT cancel + 7-phase RESET + reuse points across N=1..4
  cancel_specs = (
    ("cancel_reset_reuse_n1", ("mid_dma_load", "active_mac")),
    ("cancel_reset_reuse_n2", ("drain_or_mid_rvv_tail", "during_memory_backpressure")),
    (
      "cancel_reset_reuse_n3",
      (
        "during_matrix_last_use_hold",
        "cross_line_split_preload",
        "preload_partial_write",
        "w6_backpressure",
      ),
    ),
    (
      "cancel_reset_reuse_n4_bilateral",
      ("ctx0_first_cancel", "ctx1_first_cancel", "bilateral_simultaneous_cancel_and_poison"),
    ),
  )
  for cdir, cps in cancel_specs:
    for cp in cps:
      roster.append(
        DerivedRunSpec(
          run_id=f"{cdir}/{cp}",
          group="architecture",
          case_label=cdir,
          mode_label=cp,
          raw_capture_relpath=f"v4_25/architecture/{cdir}/{cp}",
          out_subdir=f"architecture/{cdir}/{cp}",
          stem=f"{cdir}_{cp}",
          bookmark_tags=("CANCEL_REUSE",),
          note=f"Continuous same-DUT cancel + 7-phase RESET + Gen2 reuse + late-echo rejection ({cp})",
        )
      )

  # Group C6: Remaining R5 repairs, AT-01, AT-03, AT-06 N=4 triad, and all 7 generalization families
  extra_arch = (
    (
      "repair",
      "repair_p1_01_dynamic_order_and_select",
      "order_pq",
      False,
      False,
      (),
      "P1-01 dynamic order P->Q",
    ),
    (
      "repair",
      "repair_p1_01_dynamic_order_and_select",
      "order_qp",
      False,
      False,
      (),
      "P1-01 dynamic order Q->P (same ELF)",
    ),
    (
      "repair",
      "repair_p1_03_independent_first_group",
      "kloop_fg1",
      False,
      False,
      (),
      "P1-03 independent first_group=1",
    ),
    (
      "repair",
      "repair_p1_04_n1_dual_am_no_selector",
      "n1_dual_am",
      False,
      False,
      (),
      "P1-04 N=1 dual AM without selector",
    ),
    (
      "repair",
      "repair_p2_01_last_use_w1_reclaim",
      "n3_peer_wake",
      False,
      False,
      ("LAST_USE",),
      "P2-01 N=3 MATRIX_LAST_USE peer wake in RVV tail",
    ),
    (
      "repair",
      "repair_p2_01_last_use_w1_reclaim",
      "n3_whole_task",
      False,
      False,
      ("LAST_USE_WHOLE",),
      "P2-01 N=3 matched whole-task hold control (no MATRIX_LAST_USE)",
    ),
    (
      "repair",
      "repair_w4_cross_path_ordering",
      "ex5_raw_triad",
      False,
      False,
      (),
      "W4 cross-path RAW triad (sw->vle32, vse16->lhu, sh->vle16)",
    ),
    (
      "architecture",
      "at01_v4_single_ctx_multi_vme",
      "n1",
      False,
      False,
      (),
      "AT-01 N=1 single-Context baseline",
    ),
    (
      "architecture",
      "at01_v4_single_ctx_multi_vme",
      "n2",
      False,
      False,
      (),
      "AT-01 N=2 single-Context 2-VME",
    ),
    (
      "architecture",
      "at01_v4_single_ctx_multi_vme",
      "n3",
      False,
      False,
      (),
      "AT-01 N=3 single-Context multi-VME",
    ),
    (
      "architecture",
      "at01_v4_single_ctx_multi_vme",
      "n4",
      False,
      False,
      (),
      "AT-01 N=4 single-Context 2-VME MAC overlap",
    ),
    (
      "architecture",
      "at03_v4_custom_fusion_and_general_programs",
      "non_builtin_affine_inplace",
      False,
      False,
      (),
      "AT-03 non-builtin affine 3x-1.5 fusion (N=4)",
    ),
    (
      "architecture",
      "at03_v4_custom_fusion_and_general_programs",
      "non_builtin_affine_inplace_n1",
      False,
      False,
      (),
      "AT-03 non-builtin affine 3x-1.5 fusion (N=1)",
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n2_at06a_tail_diffcfg",
      False,
      False,
      (),
      "AT-06a (N=2) original RVV tail mask + differing vtype/LMUL",
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n2_at06b_same_owner_overlap",
      False,
      False,
      (),
      "AT-06b (N=2) same-owner RVV + independent matrix overlap",
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06a_tail_diffcfg",
      False,
      False,
      (),
      "AT-06a original RVV tail mask + differing vtype/LMUL",
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06b_same_owner_overlap",
      False,
      False,
      (),
      "AT-06b same-owner RVV + independent matrix overlap",
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06c_cross_ctx_fake_overlap",
      False,
      False,
      (),
      "AT-06c counterexample: cross-Context non-overlap control",
    ),
    (
      "architecture",
      "gen_ex5_stage2_local_preload_control",
      "dual",
      True,
      True,
      ("EX5/TK",),
      "Ex5 Stage-2 local-PRELOAD control (512-elem table)",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "left_local_vrf",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV left local VRF",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "left_local_preload",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV left local PRELOAD",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "dual_local_vrf",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV dual local VRF",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "right_local_vrf",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV right local VRF",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "right_local_preload",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV right local PRELOAD",
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "dual_local_preload",
      False,
      False,
      (),
      "Gen §5.4 matmul->RVV dual local PRELOAD",
    ),
    ("architecture", "gen_chained_matmul_ab_c", "vrf_chain", False, False, (), "Gen §5.4 chained (A@B)@C"),
    (
      "architecture",
      "gen_confluence_ab_plus_cd",
      "confluence",
      False,
      False,
      (),
      "Gen §5.4 confluence (A@B)+(C@D)",
    ),
    (
      "architecture",
      "gen_matmul_rvv_matmul_alt_layout",
      "ctx0",
      False,
      False,
      (),
      "Gen §5.4 Ex5 alternate layout",
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex3_serial_vrf_ctrl",
      False,
      False,
      (),
      "Ex3 serial VRF control",
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_pure_matmul_ctrl",
      False,
      False,
      (),
      "Ex4 pure-matmul control",
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_inplace_dual",
      False,
      False,
      (),
      "Ex4 in-place dual control",
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "non_builtin_affine_oop",
      False,
      False,
      (),
      "Non-builtin affine out-of-place control",
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "non_square_8x16_concat",
      False,
      False,
      (),
      "Gen §5.4 non-square 8x16 two-axis concat",
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_12x11x5",
      False,
      False,
      (),
      "Gen §5.4 tail 12x11x5 (5xTK1, exact 660 MACs + inactive sNaN isolation)",
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_12x11x5_active_snan",
      False,
      False,
      (),
      "Gen §5.4 tail 12x11x5 active-lane sNaN counterexample",
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_16x16x5_221",
      False,
      False,
      (),
      "Gen §5.4 tail 16x16x5 2+2+1 (TK2+TK2+TK1, exact 1280 MACs)",
    ),
  )
  for grp, case_n, sub, is_ex5, s2p, btags, note in extra_arch:
    roster.append(
      DerivedRunSpec(
        run_id=f"{case_n}/{sub}",
        group=grp,
        case_label=case_n,
        mode_label=sub,
        raw_capture_relpath=f"v4_25/architecture/{case_n}/{sub}",
        out_subdir=f"architecture/{case_n}/{sub}",
        stem=f"{case_n}_{sub}",
        is_ex5=is_ex5,
        stage2_preload=s2p,
        bookmark_tags=btags,
        note=note,
      )
    )

  # Group D: Representative V4-26 facts-only profile & peak witnesses across EVERY family
  profile_runs = (
    (
      "dense_steady/B_serial/cold/rep1",
      "dense_steady",
      "B_serial_cold_rep1",
      None,
      False,
      (),
      "Dense steady B (v4 N=1) cold rep1",
    ),
    (
      "dense_steady/N4_dual_interleaved/cold/rep1",
      "dense_steady",
      "N4_dual_interleaved_cold_rep1",
      None,
      False,
      (),
      "Dense steady N=4 dual interleaved cold rep1",
    ),
    (
      "dense_steady/N4_dual_interleaved/warm/rep1",
      "dense_steady",
      "N4_dual_interleaved_warm_rep1",
      None,
      False,
      (),
      "Dense steady N=4 dual interleaved warm rep1",
    ),
    (
      "dense_steady/N4_dual_2x_scale/cold/rep1",
      "dense_steady",
      "N4_dual_2x_scale_cold_rep1",
      None,
      False,
      (),
      "Segregated N=4 2x-work scaling cold rep1",
    ),
    (
      "ablation/serial/cold/rep1",
      "ablation",
      "serial_cold_rep1",
      None,
      True,
      (),
      "4-cell ablation: serial (Q3=0)",
    ),
    (
      "ablation/operand_double_only/cold/rep1",
      "ablation",
      "operand_double_only_cold_rep1",
      None,
      True,
      (),
      "4-cell ablation: L/M only (Q3=0)",
    ),
    (
      "ablation/am_double_only/cold/rep1",
      "ablation",
      "am_double_only_cold_rep1",
      None,
      True,
      (),
      "4-cell ablation: M/D only (Q3=0)",
    ),
    (
      "ablation/both_double/cold/rep1",
      "ablation",
      "both_double_cold_rep1",
      (0,),
      False,
      (),
      "4-cell ablation: both double-buffered (Q3 non-empty on leased inst 0)",
    ),
    (
      "control_mfe_prefetch/n1_serial/cold/rep1",
      "control_mfe_prefetch",
      "n1_serial_cold_rep1",
      None,
      False,
      (),
      "MFE prefetch control: N=1 serial",
    ),
    (
      "control_mfe_prefetch/n1_prefetched/cold/rep1",
      "control_mfe_prefetch",
      "n1_prefetched_cold_rep1",
      None,
      False,
      (),
      "MFE prefetch control: N=1 prefetched",
    ),
    (
      "control_w1_last_use/n3_whole_task/cold/rep1",
      "control_w1_last_use",
      "n3_whole_task_cold_rep1",
      None,
      False,
      ("LAST_USE_WHOLE",),
      "W1 last-use counterexample: old whole-task hold (N=3)",
    ),
    (
      "control_w1_last_use/n3_last_use/cold/rep1",
      "control_w1_last_use",
      "n3_last_use_cold_rep1",
      None,
      False,
      ("LAST_USE",),
      "W1 last-use matched positive: early release (N=3)",
    ),
    (
      "fused/A_nonfused/cold/rep1",
      "fused",
      "A_nonfused_cold_rep1",
      None,
      False,
      (),
      "Legacy A (cs1_c2) non-fused 3-block baseline (N/A V4 probes)",
    ),
    (
      "fused/N4_fused/cold/rep1",
      "fused",
      "N4_fused_cold_rep1",
      None,
      False,
      (),
      "v4 N=4 fused 3-block ReLU",
    ),
    (
      "short_tail/N4_batch/cold/rep1",
      "short_tail",
      "N4_batch_cold_rep1",
      None,
      False,
      (),
      "Short-tail 12x11x5 dual wave N=4",
    ),
    (
      "rvv_steady/N4_dual/cold/rep1",
      "rvv_steady",
      "N4_dual_cold_rep1",
      None,
      False,
      (),
      "Original RVV steady 4096-elem dual N=4",
    ),
    (
      "dual_contention/N4_dual/cold/rep1",
      "dual_contention",
      "N4_dual_cold_rep1",
      None,
      False,
      (),
      "Dual-Context contention N=4",
    ),
  )
  for rel, case_n, mode_n, req_tr, req_empty, btags, note in profile_runs:
    roster.append(
      DerivedRunSpec(
        run_id=f"profile/{rel}",
        group="profile",
        case_label=case_n,
        mode_label=mode_n,
        raw_capture_relpath=f"v4_26/profile/runs/{rel}",
        out_subdir=f"profile/{case_n}/{mode_n}",
        stem=f"prof_{case_n}_{mode_n}",
        require_triple_instances=req_tr,
        require_empty_triple=req_empty,
        bookmark_tags=btags,
        note=note,
      )
    )

  # Peak diagnosis representatives (REACHED + NOT_REACHED + N=3 inst 2 + N=4 inst 0 & inst 3)
  peak_runs = (
    ("cu_c2_n3_vme2_tk2_peak_q", "Peak diagnosis: historical N=3 instance 2 (peak_q)"),
    ("cu_c2_n4_vme3_tk2_peak_q", "Peak diagnosis: N=4 instance 3 (peak_q)"),
    ("cu_c2_n4_vme0_tk2_peak_q", "Peak diagnosis: N=4 instance 0 single-slot (peak_q)"),
    ("cu_c2_n4_vme3_tk2_peak_p", "Peak diagnosis: N=4 instance 3 NOT_REACHED attribution (peak_p)"),
  )
  for pid, note in peak_runs:
    roster.append(
      DerivedRunSpec(
        run_id=f"peak/{pid}",
        group="peak",
        case_label="peak",
        mode_label=pid,
        raw_capture_relpath=f"v4_26/profile/peak/{pid}",
        out_subdir=f"profile/peak/{pid}",
        stem=pid,
        note=note,
      )
    )

  return roster


def _copy_regular_tree(src: Path, dst: Path, *, exclude_dirs: frozenset[str] = frozenset()) -> None:
  """Copy directory tree strictly as regular files (zero symlinks)."""
  for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
    dirnames[:] = sorted(d for d in dirnames if d not in exclude_dirs)
    rel_dir = Path(dirpath).relative_to(src)
    (dst / rel_dir).mkdir(parents=True, exist_ok=True)
    for fn in sorted(filenames):
      sp = Path(dirpath) / fn
      if sp.is_symlink() or not sp.is_file():
        continue
      dp = dst / rel_dir / fn
      shutil.copyfile(sp, dp)


def _stage_repo_snapshot(out_root: Path) -> None:
  """Bundle minimal zero-repo-mount replay closure into `<out>/tools/repo_snapshot/` (B3 + R2-C3)."""
  snap = out_root / "tools/repo_snapshot"
  if snap.exists():
    shutil.rmtree(snap)
  snap.mkdir(parents=True, exist_ok=True)
  shutil.copyfile(REPO_ROOT / ".prettierignore", snap / ".prettierignore")
  _copy_regular_tree(
    REPO_ROOT / "pipeline_validator",
    snap / "pipeline_validator",
    exclude_dirs=frozenset({"__pycache__", "tests", ".pytest_cache", ".mypy_cache"}),
  )
  for init_rel in ("hardware/__init__.py", "hardware/coral_nexus/__init__.py"):
    src = REPO_ROOT / init_rel
    if src.is_file():
      dst = snap / init_rel
      dst.parent.mkdir(parents=True, exist_ok=True)
      shutil.copyfile(src, dst)
  for sub in ("configs", "env", "kernels", "patches", "protocol", "rtl", "scripts", "sim", "verification"):
    _copy_regular_tree(
      REPO_ROOT / f"hardware/coral_nexus/{sub}",
      snap / f"hardware/coral_nexus/{sub}",
      exclude_dirs=frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".lake", "formal"}),
    )
  # Include the 7 formal CU `.lean` specification files hashed by `cu_freeze.run("verify")`!
  formal_cu_src = REPO_ROOT / "hardware/coral_nexus/verification/formal/cu"
  if formal_cu_src.is_dir():
    _copy_regular_tree(
      formal_cu_src,
      snap / "hardware/coral_nexus/verification/formal/cu",
      exclude_dirs=frozenset({"__pycache__", ".lake"}),
    )
  missing_ver = [rel for rel in VERIFIER_SNAPSHOT_FILES if not (snap / rel).is_file()]
  if missing_ver:
    raise FileNotFoundError(f"tools/repo_snapshot missing required verifier dependencies: {missing_ver}")


def _stage_py_deps(out_root: Path, wheels_dir: Path | None = None) -> dict[str, Any]:
  """R17: Unpack locked offline pure-Python wheels into `<out>/tools/py_deps/` for offline replay."""
  wdir = (REPO_ROOT / "out/coral_nexus/cache/cosim_wheels") if wheels_dir is None else wheels_dir
  if not wdir.is_dir():
    raise FileNotFoundError(f"R17 offline wheel cache not found: {wdir}")
  deps_dir = out_root / "tools/py_deps"
  if deps_dir.exists():
    shutil.rmtree(deps_dir)
  deps_dir.mkdir(parents=True, exist_ok=True)
  whls = sorted(wdir.glob("*.whl"))
  if not whls:
    raise FileNotFoundError(f"R17 no .whl files found in {wdir}")
  manifest_wheels: list[dict[str, Any]] = []
  for whl in whls:
    top_pkgs: set[str] = set()
    with zipfile.ZipFile(whl, "r") as zf:
      for zi in zf.infolist():
        if zi.is_dir():
          continue
        rel = zi.filename
        if rel.startswith("/") or ".." in Path(rel).parts:
          raise ValueError(f"R17 illegal path in wheel {whl.name}: {rel!r}")
        if "__pycache__" in Path(rel).parts or rel.endswith(".pyc"):
          continue
        dst = deps_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(zi, "r") as src_f, dst.open("wb") as dst_f:
          shutil.copyfileobj(src_f, dst_f)
        top = Path(rel).parts[0]
        if not top.endswith(".dist-info") and not top.endswith(".data"):
          top_pkgs.add(top[:-3] if top.endswith(".py") else top)
    manifest_wheels.append(
      {
        "filename": whl.name,
        "bytes": whl.stat().st_size,
        "sha256": sha256_file(whl),
        "top_level_packages": sorted(top_pkgs),
      }
    )
  doc = {
    "schema": "cn_cu_v4_py_deps_manifest/v1",
    "wheel_count": len(manifest_wheels),
    "wheels": manifest_wheels,
  }
  mp = out_root / "tools/py_deps_manifest.json"
  mp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return doc


def _write_replay_offline_script(out_root: Path) -> None:
  """Write standalone zero-repo-mount offline replay entrypoint into `<out>/tools/replay_offline.py`."""
  script = '''#!/usr/bin/env python3
"""Standalone zero-repo-mount offline replay entrypoint for Coral Nexus V4-27 archive."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
  archive_root = Path(__file__).resolve().parent.parent
  py_deps = archive_root / "tools" / "py_deps"
  snap = archive_root / "tools" / "repo_snapshot"
  # Isolate sys.path so imports (including xdsl/immutabledict/ordered_set/typing_extensions)
  # resolve strictly from inside the unpacked archive with ZERO host mounts or external /deps!
  if py_deps.is_dir():
    sys.path.insert(0, str(py_deps))
  sys.path.insert(0, str(snap))

  from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
    verify_derived_and_archive,
  )

  ap = argparse.ArgumentParser(description=__doc__)
  ap.add_argument("--external-witness", type=Path, required=True)
  ap.add_argument("--witness-sha256", required=True)
  ap.add_argument("--compare-receipt", action="store_true")
  ap.add_argument("--skip-sub-verifiers", action="store_true")
  args = ap.parse_args(argv)

  receipt, rc = verify_derived_and_archive(
    archive_root,
    external_witness_path=args.external_witness,
    external_witness_sha256=args.witness_sha256,
    trace_processor_bin=archive_root / "tools" / "trace_processor_shell",
    objdump_bin=archive_root / "tools" / "llvm-objdump",
    run_sub_verifiers=not args.skip_sub_verifiers,
    require_full_archive_sections=True,
    compare_receipt_path=(archive_root / "receipt.json") if args.compare_receipt else None,
  )
  sys.stdout.write(
    json.dumps(
      {
        "verdict": receipt["verdict"],
        "exit_code": receipt["exit_code"],
        "review_state": receipt["review_state"],
        "manifest_counts": receipt["manifest_counts"],
        "derived_counts": receipt["derived_counts"],
        "sub_receipts": receipt["sub_receipts"],
        "errors": receipt["errors"][:10],
      },
      indent=2,
      sort_keys=True,
    )
    + "\\n"
  )
  return rc


if __name__ == "__main__":
  raise SystemExit(main())
'''
  rp = out_root / "tools/replay_offline.py"
  if rp.exists():
    os.chmod(rp, 0o755)
  rp.write_text(script, encoding="utf-8")
  os.chmod(rp, 0o555)


def _stage_formal_evidence(
  out_root: Path, coi_dir: Path, v4_24_dir: Path, *, coi_subdir: str = "coi_r3"
) -> None:
  """Copy V4-24 3-layer LeanHardware audit + synchronized elaborated COI reports into `<out>/formal/`."""
  coi_dst = out_root / f"formal/{coi_subdir}"
  coi_dst.mkdir(parents=True, exist_ok=True)
  for src_rel, dst_name in (
    ("v4_n1/v4_n1_coi_report.json", "v4_n1_coi_report.json"),
    ("v4_n4/v4_n4_coi_report.json", "v4_n4_coi_report.json"),
    ("v4_n1_mut/v4_n1_mutant_coi_report.json", "v4_n1_mutant_coi_report.json"),
  ):
    sp = coi_dir / src_rel
    if not sp.is_file():
      raise FileNotFoundError(f"missing COI report: {sp}")
    shutil.copyfile(sp, coi_dst / dst_name)

  v24_dst = out_root / "formal/v4_24"
  v24_dst.mkdir(parents=True, exist_ok=True)
  for src_rel, dst_rel in (
    ("formal/audit.json", "audit.json"),
    ("receipt.json", "receipt.json"),
    ("formal/leaf_green/cold/audit.json", "leaf_green_cold_audit.json"),
    ("formal/leaf_green/cold/result.json", "leaf_green_cold_result.json"),
    ("formal/leaf_green/cold/proof.json", "leaf_green_cold_proof.json"),
    ("formal/leaf_green/cold/build.json", "leaf_green_cold_build.json"),
  ):
    sp = v4_24_dir / src_rel
    if not sp.is_file():
      raise FileNotFoundError(f"missing V4-24 formal artifact: {sp}")
    shutil.copyfile(sp, v24_dst / dst_rel)
  if (v4_24_dir / "formal/layer2.log").is_file():
    shutil.copyfile(v4_24_dir / "formal/layer2.log", v24_dst / "layer2.log")
  mut_dst = v24_dst / "mutants_rtl"
  mut_dst.mkdir(parents=True, exist_ok=True)
  for mp in sorted((v4_24_dir / "formal/mutants_rtl").glob("*/run/cold/result.json")):
    shutil.copyfile(mp, mut_dst / f"{mp.parents[2].name}_result.json")
  spec_dst = v24_dst / "mutants_spec"
  spec_dst.mkdir(parents=True, exist_ok=True)
  for sp in sorted((v4_24_dir / "formal/mutants_spec").glob("*.log")):
    shutil.copyfile(sp, spec_dst / sp.name)


_CANCEL_RESET_PHASE_ORDER: tuple[str, ...] = (
  "FREEZE_ISSUE",
  "CANCEL_UNISSUED",
  "DRAIN",
  "MARK_EVENTS",
  "INVALIDATE_RESIDENCY",
  "REBUILD_CREDIT",
  "RESUME_DONE",
)
_W1_WHOLE_TASK_LIFECYCLE_KINDS: frozenset[str] = frozenset(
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


def _require_exact_int(
  val: Any, ctx: str, *, minimum: int | None = None, maximum: int | None = None
) -> int:
  if not isinstance(val, int) or isinstance(val, bool):
    raise DerivedTraceError("FAIL", f"{ctx}: expected exact int, got {val!r}")
  if minimum is not None and val < minimum:
    raise DerivedTraceError("FAIL", f"{ctx}: int {val} < minimum {minimum}")
  if maximum is not None and val > maximum:
    raise DerivedTraceError("FAIL", f"{ctx}: int {val} > maximum {maximum}")
  return val


def _require_sha256_hex(val: Any, ctx: str) -> str:
  if not isinstance(val, str) or len(val) != 64 or any(c not in "0123456789abcdef" for c in val):
    raise DerivedTraceError("FAIL", f"{ctx}: invalid sha256 {val!r}")
  return val


def _require_nonempty_str(val: Any, ctx: str) -> str:
  if not isinstance(val, str) or not val.strip():
    raise DerivedTraceError("FAIL", f"{ctx}: expected non-empty string, got {val!r}")
  return val


def _require_compressed_flag(val: Any, ctx: str) -> str | None:
  if val is not None and val != "gzip":
    raise DerivedTraceError("FAIL", f"{ctx}: invalid compressed flag {val!r}")
  return val


def _require_stream_meta(facts: Mapping[str, Any], key: str, ctx: str) -> tuple[str, str, str | None]:
  meta = facts.get(key)
  if not isinstance(meta, Mapping):
    raise DerivedTraceError("INCOMPLETE", f"{ctx}: missing stream metadata {key!r}")
  rel = _require_nonempty_str(meta.get("relpath"), f"{ctx}.{key}.relpath")
  sha = _require_sha256_hex(meta.get("sha256"), f"{ctx}.{key}.sha256")
  comp = _require_compressed_flag(meta.get("compressed"), f"{ctx}.{key}.compressed")
  return rel, sha, comp


def _load_json_mapping_strict(path: Path, ctx: str) -> Mapping[str, Any]:
  if path.is_symlink() or not path.is_file():
    raise DerivedTraceError("INCOMPLETE", f"{ctx}: missing required JSON file {path}")
  try:
    doc = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    raise DerivedTraceError("FAIL", f"{ctx}: malformed JSON file {path}: {exc}") from exc
  if not isinstance(doc, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: expected JSON object in {path}")
  return doc


def _is_full_owner_tuple(val: Any) -> TypeGuard[tuple[int, int, int, int, int, int, int, int]]:
  return (
    isinstance(val, tuple)
    and len(val) == 8
    and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in val)
  )


def _require_admitted_full_owners(
  facts: Mapping[str, Any], ctx: str
) -> dict[tuple[int, int, int, int, int, int, int, int], Mapping[str, Any]]:
  raw = facts.get("admitted_full_owners")
  if not isinstance(raw, Mapping) or not raw:
    raise DerivedTraceError("FAIL", f"{ctx}: missing admitted_full_owners from manifest/window")
  out: dict[tuple[int, int, int, int, int, int, int, int], Mapping[str, Any]] = {}
  for k, v in raw.items():
    if not _is_full_owner_tuple(k) or not isinstance(v, Mapping):
      raise DerivedTraceError("FAIL", f"{ctx}: malformed admitted_full_owners entry {k!r}: {v!r}")
    out[k] = v
  return out


def _resolve_unique_owner_for_ctx(
  facts: Mapping[str, Any], ctx_slot: int, ctx: str
) -> tuple[tuple[int, int], str, tuple[int, int, int, int, int, int, int, int]]:
  admitted = _require_admitted_full_owners(facts, ctx)
  matches = [f_ow for f_ow in admitted if f_ow[1] == ctx_slot]
  if len(matches) != 1:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: expected unique admitted owner for ctx_slot={ctx_slot}, found {len(matches)}: {matches}",
    )
  f_ow = matches[0]
  ow_pair = (f_ow[1], f_ow[2])
  return ow_pair, f"ctx{ow_pair[0]}_gen{ow_pair[1]}", f_ow


def _load_pipe_ctrl_meta(
  root: Path, ctrl_name: str, *, expected_control_kind: str, require_min_shift: bool = True
) -> dict[str, Any]:
  ctx = f"pipe_controls[{ctrl_name}]"
  idx_p = root / "v4_25/architecture/pipe_controls/case_index.json"
  doc = _load_json_mapping_strict(idx_p, ctx)
  ctrls = doc.get("controls")
  if not isinstance(ctrls, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: case_index.json missing 'controls' mapping")
  entry = ctrls.get(ctrl_name)
  if not isinstance(entry, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: control {ctrl_name!r} not registered in case_index.json")
  got_kind = entry.get("control_kind")
  if got_kind != expected_control_kind:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: control_kind {got_kind!r} != expected {expected_control_kind!r}"
    )
  ctx_slot = _require_exact_int(entry.get("ctx_slot"), f"{ctx}.ctx_slot", minimum=0)
  kwargs = entry.get("kwargs")
  if not isinstance(kwargs, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: missing 'kwargs' mapping")
  min_shift: int | None = None
  if require_min_shift:
    min_shift = _require_exact_int(kwargs.get("min_shift"), f"{ctx}.kwargs.min_shift", minimum=1)
  instances_opt: int | None = None
  if "instances" in entry:
    instances_opt = _require_exact_int(entry.get("instances"), f"{ctx}.instances", minimum=1)
  return {"ctx_slot": ctx_slot, "min_shift": min_shift, "instances": instances_opt, "raw": entry}


def _resolve_ctrl_c_delayed_drain_bookmark(
  spec: DerivedRunSpec, facts: Mapping[str, Any], root: Path
) -> dict[str, Any]:
  ctx = f"LMD_DELAYED_DRAIN({spec.run_id})"
  cmeta = _load_pipe_ctrl_meta(
    root, spec.mode_label, expected_control_kind="hold_consume_c0_drain", require_min_shift=True
  )
  target_ctx = int(cmeta["ctx_slot"])
  min_shift = int(cmeta["min_shift"])
  instances = _require_exact_int(facts.get("instances"), f"{ctx}.instances", minimum=1)
  if cmeta["instances"] is not None and cmeta["instances"] != instances:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: capture instances={instances} != registered instances={cmeta['instances']}"
    )
  last_edge = _require_exact_int(facts.get("last_edge"), f"{ctx}.last_edge", minimum=1)
  stall_rel, stall_sha, stall_comp = _require_stream_meta(facts, "stall_meta", ctx)
  _ow_pair, target_owner_str, target_full_owner = _resolve_unique_owner_for_ctx(facts, target_ctx, ctx)

  agg_lmd = facts.get("agg_lmd")
  if not isinstance(agg_lmd, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: missing agg_lmd facts")

  d_recs: list[Mapping[str, Any]] = []
  for rec in agg_lmd.values():
    if not isinstance(rec, Mapping):
      continue
    if rec.get("name") != "CU.D" or rec.get("owner") != target_owner_str:
      continue
    blk = rec.get("block")
    if not (isinstance(blk, int) and not isinstance(blk, bool) and blk == 0):
      continue
    rec_f_ow = rec.get("full_owner")
    if rec_f_ow is not None and rec_f_ow != target_full_owner:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: CU.D block=0 record at edge {rec.get('edge')} full_owner {rec_f_ow!r} "
        f"!= admitted target {target_full_owner!r}",
      )
    d_recs.append(rec)

  if not d_recs:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: missing target C0 (block=0) CU.D drain for registered owner {target_owner_str} "
      "(no fallback to arbitrary CU.D)",
    )

  edges = [_require_exact_int(r.get("edge"), f"{ctx}.edge", minimum=1, maximum=last_edge) for r in d_recs]
  max_edge = max(edges)
  top_recs = [r for r, e in zip(d_recs, edges, strict=True) if e == max_edge]
  if len(top_recs) != 1:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: ambiguous tied max C0 CU.D drain at edge {max_edge} for {target_owner_str} "
      f"({len(top_recs)} candidates)",
    )
  d_rec = top_recs[0]
  inst = _require_exact_int(d_rec.get("instance"), f"{ctx}.instance", minimum=0, maximum=instances - 1)
  chain = _require_exact_int(d_rec.get("chain"), f"{ctx}.chain", minimum=0)
  raw_lines = d_rec.get("raw_lines")
  if not isinstance(raw_lines, Sequence) or isinstance(raw_lines, (str, bytes)) or not raw_lines:
    raise DerivedTraceError("FAIL", f"{ctx}: missing raw_lines on selected CU.D record")
  rline = _require_exact_int(raw_lines[-1], f"{ctx}.raw_line", minimum=2)

  return {
    "bookmark": "LMD_DELAYED_DRAIN_AM0_WAIT",
    "family": "LMD_DELAYED_DRAIN_AM0_WAIT",
    "kind": "counterexample",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": max_edge,
    "track": f"VME {inst} / D",
    "owner": target_owner_str,
    "instance": inst,
    "phase": "delayed_final_c0_drain",
    "chain": chain,
    "pc": None,
    "tag": None,
    "summary": (
      f"Control C delayed final C0 drain on {target_owner_str} at edge {max_edge} "
      f"(VME {inst}, chain={chain}, min_shift={min_shift} cyc; "
      "proves C2 waits for AM0 safe release with zero preemption)"
    ),
    "raw_file": stall_rel,
    "compressed": stall_comp,
    "raw_line": rline,
    "line_index": 0,
    "raw_sha256": stall_sha,
  }


def _resolve_ctrl_f_delayed_y_bookmark(
  spec: DerivedRunSpec, facts: Mapping[str, Any], root: Path
) -> dict[str, Any]:
  ctx = f"Y_VISIBLE_DELAYED({spec.run_id})"
  cmeta = _load_pipe_ctrl_meta(
    root, spec.mode_label, expected_control_kind="delay_write_final_y", require_min_shift=True
  )
  tgt_ctx = int(cmeta["ctx_slot"])
  min_shift = int(cmeta["min_shift"])
  instances = _require_exact_int(facts.get("instances"), f"{ctx}.instances", minimum=1)
  if cmeta["instances"] is not None and cmeta["instances"] != instances:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: capture instances={instances} != registered instances={cmeta['instances']}"
    )
  last_edge = _require_exact_int(facts.get("last_edge"), f"{ctx}.last_edge", minimum=1)
  mfe_rel, mfe_sha, mfe_comp = _require_stream_meta(facts, "mfe_meta", ctx)
  target_pair, ow_k, target_full_owner = _resolve_unique_owner_for_ctx(facts, tgt_ctx, ctx)

  raw_moves = facts.get("mfe_out_moves")
  if not isinstance(raw_moves, Sequence) or isinstance(raw_moves, (str, bytes)) or not raw_moves:
    raise DerivedTraceError("FAIL", f"{ctx}: missing outbound MFE moves in capture facts")

  ctx_outs: list[Mapping[str, Any]] = []
  for mv in raw_moves:
    if not isinstance(mv, Mapping):
      continue
    if mv.get("owner") != target_pair or mv.get("remote_ack") is None:
      continue
    mv_f_ow = mv.get("full_owner")
    ack_f_ow = mv.get("remote_ack_full_owner")
    if mv_f_ow is not None and mv_f_ow != target_full_owner:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: outbound submit full_owner {mv_f_ow!r} != admitted target {target_full_owner!r}"
      )
    if ack_f_ow is not None and ack_f_ow != target_full_owner:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: remote_write_ack full_owner {ack_f_ow!r} != admitted target {target_full_owner!r}"
      )
    ctx_outs.append(mv)

  if not ctx_outs:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: missing outbound remote_write_ack for registered target owner {ow_k} "
      "(no fallback to other ctx)",
    )

  ack_edges = [
    _require_exact_int(m.get("remote_ack"), f"{ctx}.remote_ack", minimum=1, maximum=last_edge)
    for m in ctx_outs
  ]
  max_ack = max(ack_edges)
  top_outs = [m for m, e in zip(ctx_outs, ack_edges, strict=True) if e == max_ack]
  if len(top_outs) != 1:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: ambiguous tied max remote_write_ack at edge {max_ack} for {ow_k} ({len(top_outs)} moves)",
    )
  last_out = top_outs[0]
  ack_line = _require_exact_int(last_out.get("remote_ack_line"), f"{ctx}.remote_ack_line", minimum=2)
  sub_edge = _require_exact_int(last_out.get("submit"), f"{ctx}.submit", minimum=1, maximum=max_ack)
  loc_close = _require_exact_int(
    last_out.get("local_close"), f"{ctx}.local_close", minimum=sub_edge + 1, maximum=max_ack
  )
  first_admit = _require_exact_int(
    facts.get("first_admit_edge"), f"{ctx}.first_admit_edge", minimum=1, maximum=sub_edge
  )
  or_map = facts.get("output_ready_by_owner")
  if not isinstance(or_map, Mapping) or ow_k not in or_map:
    raise DerivedTraceError("FAIL", f"{ctx}: missing OUTPUT_READY edge for target owner {ow_k}")
  ow_or = _require_exact_int(or_map[ow_k], f"{ctx}.output_ready[{ow_k}]", minimum=1, maximum=last_edge)
  if ow_or <= max_ack:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: OUTPUT_READY@{ow_or} is not strictly after delayed remote_ack@{max_ack} for {ow_k}"
    )
  wait_rel = _require_exact_int(
    last_out.get("wait_release"), f"{ctx}.wait_release", minimum=max_ack + 1, maximum=ow_or - 1
  )
  txn_id = _require_nonempty_str(last_out.get("txn_id"), f"{ctx}.txn_id")

  return {
    "bookmark": "Y_VISIBLE_ACK_DELAYED",
    "family": "Y_VISIBLE_ACK_DELAYED",
    "kind": "counterexample",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": max_ack,
    "track": f"MFE ctx{target_pair[0]} outbound",
    "owner": ow_k,
    "instance": None,
    "phase": "outbound_publish_delayed_target",
    "chain": None,
    "pc": None,
    "tag": txn_id,
    "summary": (
      f"owner={ow_k} txn={txn_id} (min_shift={min_shift}): "
      f"first_admit@{first_admit} -> submit@{sub_edge} -> "
      f"local_close@{loc_close} -> remote_ack@{max_ack} -> "
      f"wait_release@{wait_rel} -> OUTPUT_READY@{ow_or}"
    ),
    "raw_file": mfe_rel,
    "compressed": mfe_comp,
    "raw_line": ack_line,
    "line_index": 0,
    "raw_sha256": mfe_sha,
  }


def _resolve_end_scope_bookmark(
  spec: DerivedRunSpec, facts: Mapping[str, Any], root: Path
) -> dict[str, Any]:
  ctx = f"END_SCOPE({spec.run_id})"
  instances = _require_exact_int(facts.get("instances"), f"{ctx}.instances", minimum=1)
  last_edge = _require_exact_int(facts.get("last_edge"), f"{ctx}.last_edge", minimum=1)
  admitted = _require_admitted_full_owners(facts, ctx)

  case_idx: Mapping[str, Any] | None = None
  if spec.case_label == "repair_p1_05_narrowed_end_scope":
    idx_p = root / "v4_25/architecture/repair_p1_05_narrowed_end_scope/case_index.json"
    case_idx = _load_json_mapping_strict(idx_p, ctx)
    legs = case_idx.get("legs")
    if (
      not isinstance(legs, Sequence)
      or isinstance(legs, (str, bytes))
      or not legs
      or not all(isinstance(x, str) and x for x in legs)
    ):
      raise DerivedTraceError("FAIL", f"{ctx}: case_index.json missing valid 'legs' list")
    if spec.mode_label != "baseline" and spec.mode_label not in legs:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: mode {spec.mode_label!r} not registered in case_index.json legs={list(legs)}"
      )

  admitted_list = list(admitted.keys())
  is_peer_leg = "peer" in spec.mode_label or (
    case_idx is not None and spec.mode_label == case_idx.get("peer_leg")
  )
  if len(admitted_list) == 1:
    if is_peer_leg:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: peer-delayed leg requires 2 admitted owners, got 1: {admitted_list}"
      )
    target_f_ow = admitted_list[0]
  elif len(admitted_list) == 2:
    if not is_peer_leg:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: ambiguous multiple admitted owners on single-owner leg {spec.mode_label!r}: "
        f"{admitted_list}",
      )
    if case_idx is None or "peer_delayed_ctx" not in case_idx:
      raise DerivedTraceError("FAIL", f"{ctx}: missing peer_delayed_ctx in case_index.json")
    peer_ctx = _require_exact_int(case_idx.get("peer_delayed_ctx"), f"{ctx}.peer_delayed_ctx", minimum=0)
    peer_cands = [f_ow for f_ow in admitted_list if f_ow[1] == peer_ctx]
    target_cands = [f_ow for f_ow in admitted_list if f_ow[1] != peer_ctx]
    if len(peer_cands) != 1 or len(target_cands) != 1:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: peer_delayed_ctx={peer_ctx} does not uniquely partition admitted owners "
        f"(peer={peer_cands}, target={target_cands})",
      )
    target_f_ow = target_cands[0]
  else:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: expected 1 (single-owner) or 2 (peer-delayed) admitted owners, got {len(admitted_list)}",
    )

  target_ow_pair = (target_f_ow[1], target_f_ow[2])
  target_owner_str = f"ctx{target_ow_pair[0]}_gen{target_ow_pair[1]}"

  raw_ends = facts.get("chain_end_events")
  if not isinstance(raw_ends, Sequence) or isinstance(raw_ends, (str, bytes)) or not raw_ends:
    raise DerivedTraceError("FAIL", f"{ctx}: missing chain_end_events from raw edges stream")

  c0_matches: list[Mapping[str, Any]] = []
  for ev in raw_ends:
    if not isinstance(ev, Mapping):
      raise DerivedTraceError("FAIL", f"{ctx}: malformed chain_end_events record {ev!r}")
    ev_f_ow = ev.get("full_owner")
    if not _is_full_owner_tuple(ev_f_ow) or ev_f_ow not in admitted:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: chain_end event at line {ev.get('raw_line')} has unadmitted full_owner {ev_f_ow!r}"
      )
    lch = _require_exact_int(ev.get("logical_chain"), f"{ctx}.logical_chain", minimum=0)
    if ev_f_ow == target_f_ow and lch == 0:
      c0_matches.append(ev)

  if not c0_matches:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: no logical_chain=0 end=1 event found for target owner {target_owner_str}"
    )

  edges = [
    _require_exact_int(ev.get("edge"), f"{ctx}.edge", minimum=1, maximum=last_edge) for ev in c0_matches
  ]
  first_edge = min(edges)
  earliest = [ev for ev, e in zip(c0_matches, edges, strict=True) if e == first_edge]
  if len(earliest) != 1:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: ambiguous multiple earliest C0 end=1 events at edge {first_edge} for {target_owner_str} "
      f"({len(earliest)} candidates)",
    )
  ev = earliest[0]

  inst = _require_exact_int(ev.get("instance"), f"{ctx}.instance", minimum=0, maximum=instances - 1)
  ch_id = _require_exact_int(ev.get("logical_chain"), f"{ctx}.chain", minimum=0, maximum=0)
  pg_val = _require_exact_int(ev.get("phase_generation"), f"{ctx}.phase_generation", minimum=1)
  op_seq_val = _require_exact_int(ev.get("op_seq"), f"{ctx}.op_seq", minimum=0)
  line_idx = _require_exact_int(ev.get("line_index"), f"{ctx}.line_index", minimum=0)
  rline = _require_exact_int(ev.get("raw_line"), f"{ctx}.raw_line", minimum=2)
  rfile = _require_nonempty_str(ev.get("raw_file"), f"{ctx}.raw_file")
  rsha = _require_sha256_hex(ev.get("raw_sha256"), f"{ctx}.raw_sha256")
  comp = _require_compressed_flag(ev.get("compressed"), f"{ctx}.compressed")
  if ev.get("owner") != target_owner_str or ev.get("owner_pair") != target_ow_pair:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: event owner {ev.get('owner')!r}/{ev.get('owner_pair')!r} != target {target_owner_str!r}",
    )

  grants = facts.get("grants")
  if not isinstance(grants, Sequence) or isinstance(grants, (str, bytes)) or not grants:
    raise DerivedTraceError("FAIL", f"{ctx}: missing phase grants to verify instance/phase binding")
  grant_ok = False
  for g in grants:
    if not isinstance(g, Mapping) or g.get("owner") != target_ow_pair:
      continue
    t_open = g.get("t_open")
    t_rel = g.get("t_rel")
    gmask = g.get("grant_mask")
    g_pg = g.get("phase_generation", 0)
    if (
      isinstance(t_open, int)
      and not isinstance(t_open, bool)
      and isinstance(t_rel, int)
      and not isinstance(t_rel, bool)
      and isinstance(gmask, int)
      and not isinstance(gmask, bool)
      and isinstance(g_pg, int)
      and not isinstance(g_pg, bool)
      and t_open <= first_edge <= t_rel
      and ((gmask >> inst) & 1) == 1
      and g_pg in (0, pg_val)
    ):
      grant_ok = True
      break
  if not grant_ok:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: no active lease grant covers {target_owner_str} on VME {inst} "
      f"phase={pg_val} at edge {first_edge}",
    )

  is_held = spec.mode_label == "related_store_held"
  return {
    "bookmark": "END_SCOPE_HELD" if is_held else f"END_SCOPE/{spec.mode_label}",
    "family": "END_SCOPE_HELD" if is_held else "END_SCOPE",
    "kind": "counterexample" if is_held else "positive",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": first_edge,
    "track": f"VME {inst} / lease",
    "owner": target_owner_str,
    "instance": inst,
    "phase": pg_val,
    "chain": ch_id,
    "op_seq": op_seq_val,
    "pc": None,
    "tag": None,
    "summary": (
      f"{spec.note} ({target_owner_str} C{ch_id} END scope commit on VME {inst} "
      f"phase={pg_val} op_seq={op_seq_val} at edge {first_edge})"
    ),
    "raw_file": rfile,
    "compressed": comp,
    "raw_line": rline,
    "line_index": line_idx,
    "raw_sha256": rsha,
  }


def _resolve_whole_task_control_bookmarks(
  spec: DerivedRunSpec, facts: Mapping[str, Any]
) -> list[dict[str, Any]]:
  ctx = f"LAST_USE_WHOLE({spec.run_id})"
  instances = _require_exact_int(facts.get("instances"), f"{ctx}.instances", minimum=1)
  last_edge = _require_exact_int(facts.get("last_edge"), f"{ctx}.last_edge", minimum=1)
  w1_rel, w1_sha, w1_comp = _require_stream_meta(facts, "w1_meta", ctx)
  admitted = _require_admitted_full_owners(facts, ctx)
  if len(admitted) < 2:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: whole-task hold requires >=2 distinct admitted owners, got {len(admitted)}"
    )

  if facts.get("last_use_milestones"):
    raise DerivedTraceError(
      "FAIL", f"{ctx}: unexpected MATRIX_LAST_USE early release milestone(s) in whole-task control"
    )

  dut_events_raw = facts.get("w1_dut_events")
  grp_events_raw = facts.get("group_cycle_milestones")
  if (
    not isinstance(dut_events_raw, Sequence)
    or isinstance(dut_events_raw, (str, bytes))
    or not dut_events_raw
  ):
    raise DerivedTraceError("FAIL", f"{ctx}: missing w1_dut_events")
  if (
    not isinstance(grp_events_raw, Sequence)
    or isinstance(grp_events_raw, (str, bytes))
    or not grp_events_raw
  ):
    raise DerivedTraceError("FAIL", f"{ctx}: missing group_cycle_milestones")

  all_w1: list[tuple[bool, Mapping[str, Any]]] = []
  for ev in dut_events_raw:
    if not isinstance(ev, Mapping):
      raise DerivedTraceError("FAIL", f"{ctx}: malformed w1_dut_events entry")
    all_w1.append((True, ev))
  for ev in grp_events_raw:
    if not isinstance(ev, Mapping):
      raise DerivedTraceError("FAIL", f"{ctx}: malformed group_cycle_milestones entry")
    all_w1.append((False, ev))

  indexed_w1: list[tuple[int, int, bool, Mapping[str, Any]]] = []
  total_terminals: int | None = None
  for is_dut, ev in all_w1:
    ek = _require_nonempty_str(ev.get("event_kind"), f"{ctx}.event_kind")
    if "last_use" in ek.lower():
      raise DerivedTraceError("FAIL", f"{ctx}: forbidden early last-use event {ek!r} in whole-task control")
    lu_locked = _require_exact_int(ev.get("last_use_locked", 0), f"{ctx}.last_use_locked", minimum=0)
    if lu_locked != 0:
      raise DerivedTraceError("FAIL", f"{ctx}: forbidden last_use_locked={lu_locked} != 0 at {ek!r}")
    seq = _require_exact_int(ev.get("seq"), f"{ctx}.{ek}.seq", minimum=0)
    rline = _require_exact_int(ev.get("raw_line"), f"{ctx}.{ek}.raw_line", minimum=2)
    rfile = _require_nonempty_str(ev.get("raw_file"), f"{ctx}.{ek}.raw_file")
    rsha = _require_sha256_hex(ev.get("raw_sha256"), f"{ctx}.{ek}.raw_sha256")
    rcomp = _require_compressed_flag(ev.get("compressed"), f"{ctx}.{ek}.compressed")
    if (rfile, rsha, rcomp) != (w1_rel, w1_sha, w1_comp):
      raise DerivedTraceError("FAIL", f"{ctx}.{ek}: stream metadata mismatch vs w1_meta")
    if is_dut:
      _require_exact_int(ev.get("edge"), f"{ctx}.{ek}.edge", minimum=1, maximum=last_edge)
    rp = _require_exact_int(ev.get("reserved_pairs"), f"{ctx}.{ek}.reserved_pairs", minimum=0)
    fp = _require_exact_int(ev.get("free_pairs"), f"{ctx}.{ek}.free_pairs", minimum=0)
    rt = _require_exact_int(ev.get("reserved_terminals"), f"{ctx}.{ek}.reserved_terminals", minimum=0)
    ft = _require_exact_int(ev.get("free_terminals"), f"{ctx}.{ek}.free_terminals", minimum=0)
    if rp + fp != instances:
      raise DerivedTraceError(
        "FAIL", f"{ctx}.{ek}: pair conservation violated ({rp}+{fp} != instances={instances})"
      )
    term_sum = rt + ft
    if term_sum <= 0:
      raise DerivedTraceError("FAIL", f"{ctx}.{ek}: invalid terminal budget {rt}+{ft}")
    if total_terminals is None:
      total_terminals = term_sum
    elif term_sum != total_terminals:
      raise DerivedTraceError(
        "FAIL", f"{ctx}.{ek}: terminal conservation violated ({term_sum} != {total_terminals})"
      )
    if ek in _W1_WHOLE_TASK_LIFECYCLE_KINDS:
      f_ow = ev.get("full_owner")
      if not _is_full_owner_tuple(f_ow) or f_ow not in admitted:
        raise DerivedTraceError(
          "FAIL", f"{ctx}.{ek} line {rline}: missing or unadmitted full_owner {f_ow!r}"
        )
      _require_exact_int(ev.get("ticket_key"), f"{ctx}.{ek}.ticket_key", minimum=0)
    indexed_w1.append((rline, seq, is_dut, ev))

  indexed_w1.sort(key=lambda item: item[0])
  prev_line = -1
  prev_seq = -1
  ordered_dut: list[Mapping[str, Any]] = []
  OwnerKey = tuple[int, int, int, int, int, int, int, int]
  by_owner_kind: dict[tuple[OwnerKey, str], list[Mapping[str, Any]]] = defaultdict(list)
  all_phase_opens: list[Mapping[str, Any]] = []

  for rline, seq, is_dut, ev in indexed_w1:
    if rline <= prev_line or seq <= prev_seq:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: non-monotonic W1 stream order (line {rline} <= {prev_line} or seq {seq} <= {prev_seq})",
      )
    prev_line = rline
    prev_seq = seq
    if is_dut:
      ordered_dut.append(ev)
    ek = str(ev["event_kind"])
    if ek in _W1_WHOLE_TASK_LIFECYCLE_KINDS:
      f_ow_key: tuple[int, int, int, int, int, int, int, int] = ev["full_owner"]
      by_owner_kind[(f_ow_key, ek)].append(ev)
      if ek == "tile_phase_open":
        all_phase_opens.append(ev)

  owner_life: dict[tuple[int, int, int, int, int, int, int, int], dict[str, Any]] = {}
  for f_ow, adm_info in admitted.items():
    admits = by_owner_kind.get((f_ow, "group_admit"), [])
    if len(admits) != 1:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: admitted owner {f_ow} expected exactly 1 group_admit, got {len(admits)}"
      )
    admit_ev = admits[0]
    admit_tkey = int(admit_ev["ticket_key"])
    rollbacks = {int(rb["ticket_key"]) for rb in by_owner_kind.get((f_ow, "group_rollback"), [])}
    if admit_tkey in rollbacks:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: admitted owner {f_ow} ticket 0x{admit_tkey:x} was rolled back"
      )
    plans = [p for p in by_owner_kind.get((f_ow, "group_plan"), []) if int(p["ticket_key"]) == admit_tkey]
    if not plans or not any(int(p["seq"]) < int(admit_ev["seq"]) for p in plans):
      raise DerivedTraceError(
        "FAIL", f"{ctx}: owner {f_ow} missing group_plan preceding group_admit for ticket 0x{admit_tkey:x}"
      )
    g_retires = by_owner_kind.get((f_ow, "group_retire"), [])
    if len(g_retires) != 1 or int(g_retires[0]["ticket_key"]) != admit_tkey:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: owner {f_ow} expected single group_retire matching ticket 0x{admit_tkey:x}, "
        f"got {[int(x['ticket_key']) for x in g_retires]}",
      )
    g_ret_ev = g_retires[0]
    t_retires = by_owner_kind.get((f_ow, "tile_retire"), [])
    if len(t_retires) != 1:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: owner {f_ow} expected exactly 1 tile_retire, got {len(t_retires)}"
      )
    t_ret_ev = t_retires[0]
    exp_fgen = adm_info.get("frame_generation")
    if exp_fgen is not None and int(t_ret_ev["ticket_key"]) != int(exp_fgen):
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: owner {f_ow} tile_retire ticket_key={t_ret_ev['ticket_key']} "
        f"!= admitted frame_generation={exp_fgen}",
      )
    opens = by_owner_kind.get((f_ow, "tile_phase_open"), [])
    rels = by_owner_kind.get((f_ow, "tile_phase_release"), [])
    if not opens or len(opens) != len(rels):
      raise DerivedTraceError(
        "FAIL", f"{ctx}: owner {f_ow} unbalanced phase open/release counts ({len(opens)} vs {len(rels)})"
      )
    prev_rel_seq = int(admit_ev["seq"])
    prev_rel_edge = 0
    for op_ev, rl_ev in zip(opens, rels, strict=True):
      if not (prev_rel_seq < int(op_ev["seq"]) < int(rl_ev["seq"]) < int(t_ret_ev["seq"])):
        raise DerivedTraceError("FAIL", f"{ctx}: owner {f_ow} out-of-order phase seq vs admit/retire")
      if not (prev_rel_edge < int(op_ev["edge"]) < int(rl_ev["edge"]) < int(t_ret_ev["edge"])):
        raise DerivedTraceError("FAIL", f"{ctx}: owner {f_ow} out-of-order phase edge vs retire")
      prev_rel_seq = int(rl_ev["seq"])
      prev_rel_edge = int(rl_ev["edge"])
    if not (int(t_ret_ev["seq"]) < int(g_ret_ev["seq"])):
      raise DerivedTraceError("FAIL", f"{ctx}: owner {f_ow} tile_retire does not precede group_retire")
    owner_life[f_ow] = {
      "admit": admit_ev,
      "ticket": admit_tkey,
      "opens": opens,
      "rels": rels,
      "tile_retire": t_ret_ev,
      "group_retire": g_ret_ev,
    }

  candidates: list[
    tuple[tuple[int, int, int, int, int, int, int, int], tuple[int, int, int, int, int, int, int, int]]
  ] = []
  for blocker_f_ow, b_life in owner_life.items():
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
    quota_held_until_retire = True
    for dev in ordered_dut:
      dseq = int(dev["seq"])
      if open_seq_a <= dseq < ret_seq_a:
        if int(dev["reserved_pairs"]) < held_rp or int(dev["reserved_terminals"]) < held_rt:
          quota_held_until_retire = False
          break
      if rel_seq_a <= dseq < ret_seq_a:
        if int(dev["free_pairs"]) > held_fp or int(dev["free_terminals"]) > held_ft:
          quota_held_until_retire = False
          break
    if not quota_held_until_retire:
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
      op["full_owner"] != blocker_f_ow
      and ((open_seq_a <= int(op["seq"]) <= ret_seq_a) or (open_edge_a <= int(op["edge"]) <= ret_edge_a))
      for op in all_phase_opens
    )
    if sneak_open:
      continue

    sub_opens = [
      op
      for op in all_phase_opens
      if op["full_owner"] != blocker_f_ow and int(op["seq"]) > ret_seq_a and int(op["edge"]) > ret_edge_a
    ]
    if not sub_opens:
      continue
    min_peer_edge = min(int(op["edge"]) for op in sub_opens)
    earliest_peers = [op for op in sub_opens if int(op["edge"]) == min_peer_edge]
    if len(earliest_peers) != 1:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: ambiguous earliest peer tile_phase_open at edge {min_peer_edge} "
        f"after blocker {blocker_f_ow} tile_retire@{ret_edge_a}",
      )
    peer_open = earliest_peers[0]
    peer_f_ow: tuple[int, int, int, int, int, int, int, int] = peer_open["full_owner"]
    p_life = owner_life[peer_f_ow]

    if p_life["opens"][0] is not peer_open:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: peer {peer_f_ow} had prior sneak tile_phase_open@{p_life['opens'][0]['edge']} "
        f"before blocker {blocker_f_ow} tile_retire@{ret_edge_a}",
      )
    peer_admit = p_life["admit"]
    if p_life["ticket"] == b_life["ticket"]:
      raise DerivedTraceError(
        "FAIL", f"{ctx}: peer {peer_f_ow} reused blocker ticket 0x{b_life['ticket']:x}"
      )
    if not (int(g_ret_a["seq"]) < int(peer_admit["seq"]) < int(peer_open["seq"])):
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: peer {peer_f_ow} group_admit(seq={peer_admit['seq']}) is not strictly between "
        f"blocker group_retire(seq={g_ret_a['seq']}) and peer tile_phase_open(seq={peer_open['seq']})",
      )
    peer_need_rp = int(peer_admit["reserved_pairs"])
    peer_need_rt = int(peer_admit["reserved_terminals"])
    unblocked_pairs = held_fp < peer_need_rp <= int(ret_a["free_pairs"])
    unblocked_terms = held_ft < peer_need_rt <= int(ret_a["free_terminals"])
    if not (unblocked_pairs or unblocked_terms):
      continue
    candidates.append((blocker_f_ow, peer_f_ow))

  if len(candidates) != 1:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: expected unique whole-task hold (blocker, peer) handoff, found {len(candidates)}: "
      f"{candidates}",
    )

  blocker_f_ow, peer_f_ow = candidates[0]
  b_life = owner_life[blocker_f_ow]
  p_life = owner_life[peer_f_ow]
  open_a = b_life["opens"][0]
  last_rel_a = b_life["rels"][-1]
  ret_a = b_life["tile_retire"]
  peer_open = p_life["opens"][0]

  b_ctx, b_gen = blocker_f_ow[1], blocker_f_ow[2]
  p_ctx, p_gen = peer_f_ow[1], peer_f_ow[2]
  b_owner_str = f"ctx{b_ctx}_gen{b_gen}"
  p_owner_str = f"ctx{p_ctx}_gen{p_gen}"
  b_ticket = int(b_life["ticket"])
  p_ticket = int(p_life["ticket"])
  suffix = (
    "" if spec.run_id == "profile/control_w1_last_use/n3_whole_task/cold/rep1" else f"/{spec.case_label}"
  )

  bm_hold = {
    "bookmark": f"LAST_USE_WHOLE_TASK_CONTROL{suffix}",
    "family": "LAST_USE_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": int(ret_a["edge"]),
    "track": f"Task ctx{b_ctx} (W1/phase/retire)",
    "owner": b_owner_str,
    "instance": None,
    "phase": "whole_task_hold",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": (
      f"Whole-task hold control: blocker {b_owner_str} (ticket=0x{b_ticket:x}) opened@{open_a['edge']}, "
      f"released phase@{last_rel_a['edge']} holding pairs={last_rel_a['reserved_pairs']}/"
      f"{last_rel_a['free_pairs']} until tile_retire@{ret_a['edge']} "
      f"(pairs={ret_a['reserved_pairs']}/{ret_a['free_pairs']}, ZERO MATRIX_LAST_USE); "
      f"peer {p_owner_str} (ticket=0x{p_ticket:x}) first tile_phase_open@{peer_open['edge']}"
    ),
    "raw_file": str(ret_a["raw_file"]),
    "compressed": ret_a["compressed"],
    "raw_line": int(ret_a["raw_line"]),
    "line_index": 0,
    "raw_sha256": str(ret_a["raw_sha256"]),
  }
  bm_peer = {
    "bookmark": f"LAST_USE_WHOLE_TASK_PEER_OPEN{suffix}",
    "family": "LAST_USE_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": int(peer_open["edge"]),
    "track": f"Task ctx{p_ctx} (W1/phase/retire)",
    "owner": p_owner_str,
    "instance": None,
    "phase": "whole_task_peer_open",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": (
      f"Whole-task hold peer reopen: peer {p_owner_str} (ticket=0x{p_ticket:x}) first "
      f"tile_phase_open@{peer_open['edge']} "
      f"(pairs={peer_open['reserved_pairs']}/{peer_open['free_pairs']}) strictly after "
      f"blocker {b_owner_str} (ticket=0x{b_ticket:x}) held quota past "
      f"tile_phase_release@{last_rel_a['edge']} until tile_retire@{ret_a['edge']} "
      "(ZERO MATRIX_LAST_USE)"
    ),
    "raw_file": str(peer_open["raw_file"]),
    "compressed": peer_open["compressed"],
    "raw_line": int(peer_open["raw_line"]),
    "line_index": 0,
    "raw_sha256": str(peer_open["raw_sha256"]),
  }
  return [bm_hold, bm_peer]


def _resolve_cancel_bookmarks(spec: DerivedRunSpec, facts: Mapping[str, Any]) -> list[dict[str, Any]]:
  ctx = f"CANCEL_REUSE({spec.run_id})"
  last_edge = _require_exact_int(facts.get("last_edge"), f"{ctx}.last_edge", minimum=1)
  svc_meta = facts.get("services_meta")
  if not isinstance(svc_meta, Mapping):
    raise DerivedTraceError("INCOMPLETE", f"{ctx}: missing services_meta")
  svc_rel = _require_nonempty_str(svc_meta.get("relpath"), f"{ctx}.services_meta.relpath")
  svc_sha = _require_sha256_hex(svc_meta.get("sha256"), f"{ctx}.services_meta.sha256")
  if svc_meta.get("same_dut_continuous") is not True:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: same_dut_continuous={svc_meta.get('same_dut_continuous')!r} != True"
    )
  if svc_meta.get("port_reset_called") is not False:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: port_reset_called={svc_meta.get('port_reset_called')!r} != False"
    )

  ca = facts.get("cancel_anchors")
  if not isinstance(ca, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: missing cancel_reuse_anchors in services.json")

  gen1_acc = _require_exact_int(ca.get("gen1_accept"), f"{ctx}.gen1_accept", minimum=1, maximum=last_edge)
  ce_trig = _require_exact_int(
    ca.get("cancel_trigger"), f"{ctx}.cancel_trigger", minimum=1, maximum=last_edge
  )
  ce_wire = _require_exact_int(ca.get("cancel_wire"), f"{ctx}.cancel_wire", minimum=1, maximum=last_edge)
  g1_set = _require_exact_int(ca.get("gen1_settle"), f"{ctx}.gen1_settle", minimum=1, maximum=last_edge)
  g2_inst = _require_exact_int(
    ca.get("gen2_install_e_plus_1"), f"{ctx}.gen2_install_e_plus_1", minimum=1, maximum=last_edge
  )
  g2_adm = _require_exact_int(ca.get("gen2_admit"), f"{ctx}.gen2_admit", minimum=1, maximum=last_edge)
  le_edge = _require_exact_int(
    ca.get("late_echo_inject"), f"{ctx}.late_echo_inject", minimum=1, maximum=last_edge
  )
  g2_done = _require_exact_int(
    ca.get("gen2_complete"), f"{ctx}.gen2_complete", minimum=1, maximum=last_edge
  )

  rphases = ca.get("reset_phases")
  if not isinstance(rphases, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: missing reset_phases mapping in cancel_reuse_anchors")
  phase_edges = [
    _require_exact_int(rphases.get(pname), f"{ctx}.reset_phases.{pname}", minimum=1, maximum=last_edge)
    for pname in _CANCEL_RESET_PHASE_ORDER
  ]

  if not (gen1_acc < ce_trig <= ce_wire <= g1_set < phase_edges[0]):
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: invalid pre-reset anchor order: gen1_accept={gen1_acc}, cancel_trigger={ce_trig}, "
      f"cancel_wire={ce_wire}, gen1_settle={g1_set}, FREEZE_ISSUE={phase_edges[0]}",
    )
  for idx_p in range(len(phase_edges) - 1):
    if phase_edges[idx_p] > phase_edges[idx_p + 1]:
      raise DerivedTraceError(
        "FAIL",
        f"{ctx}: reset phase order violated: "
        f"{_CANCEL_RESET_PHASE_ORDER[idx_p]}@{phase_edges[idx_p]} > "
        f"{_CANCEL_RESET_PHASE_ORDER[idx_p + 1]}@{phase_edges[idx_p + 1]}",
      )
  if not (phase_edges[-1] < g2_inst <= g2_adm < le_edge < g2_done):
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: invalid post-reset anchor order: RESUME_DONE={phase_edges[-1]}, "
      f"gen2_install_e_plus_1={g2_inst}, gen2_admit={g2_adm}, "
      f"late_echo_inject={le_edge}, gen2_complete={g2_done}",
    )

  late_echoes = facts.get("late_echoes")
  if not isinstance(late_echoes, Mapping):
    raise DerivedTraceError("FAIL", f"{ctx}: missing late_echoes summary in services.json")
  if late_echoes.get("any_echo_accepted") is not False:
    raise DerivedTraceError(
      "FAIL", f"{ctx}: late_echoes.any_echo_accepted={late_echoes.get('any_echo_accepted')!r} != False"
    )
  inj_edge = _require_exact_int(
    late_echoes.get("inject_edge"), f"{ctx}.late_echoes.inject_edge", minimum=1, maximum=last_edge
  )
  if inj_edge != le_edge:
    raise DerivedTraceError(
      "FAIL",
      f"{ctx}: late_echoes.inject_edge={inj_edge} != cancel_reuse_anchors.late_echo_inject={le_edge}",
    )

  is_canonical = spec.run_id == "cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison"
  bm_reuse = {
    "bookmark": "CANCEL_REUSE" if is_canonical else f"CANCEL_REUSE/{spec.mode_label}",
    "family": "CANCEL_REUSE",
    "kind": "positive",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": ce_trig,
    "track": "Boundary / Reset",
    "owner": "gen1->reset->gen2",
    "instance": None,
    "phase": "7_phase_reset_continuous",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": (
      f"Same-DUT continuous cancel@{ce_trig} -> 7-phase RESET "
      f"({phase_edges[0]}..{phase_edges[-1]}) -> Gen2 install@{g2_inst} "
      f"-> Gen2 admit@{g2_adm} -> Gen2 complete@{g2_done} "
      "(same_dut_continuous=True, port_reset_called=False)"
    ),
    "raw_file": svc_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": svc_sha,
  }
  bm_echo = {
    "bookmark": (
      "CANCEL_LATE_ECHO_REJECTED" if is_canonical else f"CANCEL_LATE_ECHO_REJECTED/{spec.mode_label}"
    ),
    "family": "CANCEL_LATE_ECHO_REJECTED",
    "kind": "counterexample",
    "case": spec.case_label,
    "mode": spec.mode_label,
    "run": spec.run_id,
    "edge": le_edge,
    "track": "Boundary / Reset",
    "owner": "stale_gen1_rejected_by_gen2",
    "instance": None,
    "phase": "post_reset_gen2",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": (
      f"services.json aggregate late-echo rejection summary at inject_edge={le_edge} "
      "(not independent per-packet raw probe sampling): "
      f"any_echo_accepted={late_echoes['any_echo_accepted']}, "
      f"stale_bind_rejected={late_echoes.get('stale_bind_rejected')}, "
      f"stale_mem_rsps_delta={late_echoes.get('stale_mem_rsps_delta')}, "
      f"stale_cancels_delta={late_echoes.get('stale_cancels_delta')}, "
      f"stale_retires_delta={late_echoes.get('stale_retires_delta')}, "
      f"wire_ev_refused_delta={late_echoes.get('wire_ev_refused_delta')}, "
      "group_last_use_gen_mismatch_rejected_delta="
      f"{late_echoes.get('group_last_use_gen_mismatch_rejected_delta')}"
    ),
    "raw_file": svc_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": svc_sha,
  }
  return [bm_reuse, bm_echo]


def _extract_run_bookmarks(
  spec: DerivedRunSpec, facts: Mapping[str, Any], ex5_table: Mapping[str, Any] | None, root: Path
) -> list[dict[str, Any]]:
  """Extract structured positive + counter-evidence bookmarks with exact raw file:line & SHA-256."""
  bms: list[dict[str, Any]] = []
  stall_meta = facts["stall_meta"]
  mfe_meta = facts["mfe_meta"]

  def _find_stall_line(edge: int, inst: int) -> int:
    for rec in facts["agg_lmd"].values():
      if rec["edge"] == edge and rec["instance"] == inst and rec.get("raw_lines"):
        return int(rec["raw_lines"][0])
    raise DerivedTraceError(
      "FAIL", f"{spec.run_id}: missing stall_and_am raw_line for edge={edge} instance={inst}"
    )

  # 1. FOUR_MAC positive + partial-grant counter-evidence
  if "FOUR_MAC" in spec.bookmark_tags and facts["raw_four_mac_edges"]:
    e0 = int(facts["raw_four_mac_edges"][0])
    bms.append(
      {
        "bookmark": "FOUR_MAC",
        "family": "FOUR_MAC",
        "kind": "positive",
        "case": spec.case_label,
        "mode": spec.mode_label,
        "run": spec.run_id,
        "edge": e0,
        "track": "VME 0..3 / M",
        "owner": "ctx0_gen0+ctx1_gen0",
        "instance": "0,1,2,3",
        "phase": "2+2_shared_grant",
        "chain": None,
        "pc": None,
        "tag": None,
        "summary": (
          f"Same-edge 4-instance effective PE MAC handshake "
          f"({len(facts['raw_four_mac_edges'])} total beats, first edge={e0})"
        ),
        "raw_file": stall_meta["relpath"],
        "compressed": stall_meta["compressed"],
        "raw_line": _find_stall_line(e0, 0),
        "line_index": 0,
        "raw_sha256": stall_meta["sha256"],
      }
    )
    if facts["raw_partial_grant_samples"]:
      ps = facts["raw_partial_grant_samples"][0]
      pe = int(ps["edge"])
      active_insts = ps.get("active_mac_instances") or ()
      if not active_insts:
        raise DerivedTraceError(
          "FAIL", f"{spec.run_id}: FOUR_MAC_PARTIAL_GRANT at edge={pe} has empty active_mac_instances"
        )
      bms.append(
        {
          "bookmark": "FOUR_MAC_PARTIAL_GRANT",
          "family": "FOUR_MAC_PARTIAL_GRANT",
          "kind": "counterexample",
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": pe,
          "track": "VME 0..3 / M",
          "owner": "ctx0_gen0+ctx1_gen0",
          "instance": ",".join(str(x) for x in ps["missing_instances"]),
          "phase": "2+2_shared_grant",
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            f"Full 0xF grant window with <4 active MACs: active={ps['active_mac_instances']}, "
            f"missing={ps['missing_instances']}, stalls={ps['missing_stall_bits']}"
          ),
          "raw_file": stall_meta["relpath"],
          "compressed": stall_meta["compressed"],
          "raw_line": _find_stall_line(pe, int(active_insts[0])),
          "line_index": 0,
          "raw_sha256": stall_meta["sha256"],
        }
      )

  # 2. LMD/0..3 positive + stitched-only / wrong-instance counter-evidence
  for i in range(4):
    tag = f"LMD/{i}"
    if tag in spec.bookmark_tags:
      hit = next(((sc, e) for sc, e in facts["raw_triple_lmd"] if sc.endswith(f"|inst={i}")), None)
      if hit is not None:
        sc, te = hit
        bms.append(
          {
            "bookmark": tag,
            "family": tag,
            "kind": "positive",
            "case": spec.case_label,
            "mode": spec.mode_label,
            "run": spec.run_id,
            "edge": te,
            "track": f"VME {i} / L,M,D",
            "owner": sc.split("|")[2].replace("owner=", ""),
            "instance": i,
            "phase": sc.split("|")[3],
            "chain": "block0+1+2",
            "pc": None,
            "tag": None,
            "summary": f"Single-edge triple L(C2) & M(C1) & D(C0) on physical VME {i} ({sc})",
            "raw_file": stall_meta["relpath"],
            "compressed": stall_meta["compressed"],
            "raw_line": _find_stall_line(te, i),
            "line_index": 0,
            "raw_sha256": stall_meta["sha256"],
          }
        )
  if spec.run_id == "triple_lmd_n4_2plus2/full_pool":
    # R29: Only emit real-DUT LMD_STITCHED_ONLY if an authentic gap==1 window exists in raw DUT capture!
    if facts.get("raw_lmd_adjacent_only"):
      st0 = facts["raw_lmd_adjacent_only"][0]
      bms.append(
        {
          "bookmark": "LMD_STITCHED_ONLY",
          "family": "LMD_STITCHED_ONLY",
          "kind": "counterexample",
          "observation_kind": REAL_DUT_LMD_OBSERVATION_KIND,
          "is_dut_observation": True,
          "lm_edge": int(st0["lm_edge"]),
          "md_edge": int(st0["md_edge"]),
          "edge_gap": 1,
          "pattern": str(st0.get("pattern", "t_only_LM_t_plus_1_only_MD")),
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": int(st0["lm_edge"]),
          "track": f"VME {st0['instance']} / L,M,D",
          "owner": None,
          "instance": int(st0["instance"]),
          "phase": None,
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            f"Real-DUT adjacent-cycle pairwise-only L&M@{st0['lm_edge']} vs M&D@{st0['md_edge']} "
            f"(gap=1 edge) on VME {st0['instance']} (NEVER stitched into triple L/M/D)"
          ),
          "raw_file": stall_meta["relpath"],
          "compressed": stall_meta["compressed"],
          "raw_line": _find_stall_line(int(st0["lm_edge"]), int(st0["instance"])),
          "line_index": 0,
          "raw_sha256": stall_meta["sha256"],
        }
      )
    elif facts.get("raw_lmd_nonadjacent_pairwise_only"):
      # Keep real-DUT non-adjacent pairwise observation under its own honest name (NEVER LMD_STITCHED_ONLY!)
      na0 = facts["raw_lmd_nonadjacent_pairwise_only"][0]
      bms.append(
        {
          "bookmark": "LMD_NONADJACENT_PAIRWISE_ONLY",
          "family": "LMD_NONADJACENT_PAIRWISE_ONLY",
          "kind": "counterexample",
          "observation_kind": REAL_DUT_LMD_OBSERVATION_KIND,
          "is_dut_observation": True,
          "lm_edge": int(na0["lm_edge"]),
          "md_edge": int(na0["md_edge"]),
          "edge_gap": int(na0["edge_gap"]),
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": int(na0["lm_edge"]),
          "track": f"VME {na0['instance']} / L,M,D",
          "owner": None,
          "instance": int(na0["instance"]),
          "phase": None,
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            f"Real-DUT non-adjacent pairwise-only L&M@{na0['lm_edge']} vs M&D@{na0['md_edge']} "
            f"(gap={na0['edge_gap']} edges; diagnostic only, NOT an adjacent-cycle substitute)"
          ),
          "raw_file": stall_meta["relpath"],
          "compressed": stall_meta["compressed"],
          "raw_line": _find_stall_line(int(na0["lm_edge"]), int(na0["instance"])),
          "line_index": 0,
          "raw_sha256": stall_meta["sha256"],
        }
      )
    if facts["raw_lmd_wrong_inst"]:
      wi0 = facts["raw_lmd_wrong_inst"][0]
      bms.append(
        {
          "bookmark": "LMD_WRONG_INSTANCE",
          "family": "LMD_WRONG_INSTANCE",
          "kind": "counterexample",
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": int(wi0["edge"]),
          "track": "VME 0..3 / L,M,D",
          "owner": None,
          "instance": f"L:{wi0['l2_instances']}/MD:{wi0['md_instances']}",
          "phase": None,
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            f"Cross-instance L(C2) on {wi0['l2_instances']} vs M&D on {wi0['md_instances']} "
            "(NEVER stitched across instances)"
          ),
          "raw_file": stall_meta["relpath"],
          "compressed": stall_meta["compressed"],
          "raw_line": _find_stall_line(int(wi0["edge"]), wi0["l2_instances"][0]),
          "line_index": 0,
          "raw_sha256": stall_meta["sha256"],
        }
      )

  if "LMD_DELAYED_DRAIN" in spec.bookmark_tags:
    bms.append(_resolve_ctrl_c_delayed_drain_bookmark(spec, facts, root))

  # 3. EX5/TK bookmarks (R23: parent_first vs covering elem, tag, PC, idx, strip, lane, bits, supply)
  if "EX5/TK" in spec.bookmark_tags and ex5_table is not None:
    w4_src = ex5_table["sources"]["w4_payload"]
    s2_pre = bool(ex5_table.get("stage2_preload", False))

    def _chain_bm_block(pe: Mapping[str, Any]) -> dict[str, Any]:
      return {
        "chain": int(pe["chain"]),
        "instance": int(pe["instance"]),
        "parent_tag": str(pe["parent_tag"]),
        "parent_pc": str(pe["parent_pc"]),
        "e2_edge": int(pe["e2_edge"]),
        "e2_edges_line": int(pe["e2_edges_line"]),
        "e2_uce_line": int(pe["e2_uce_line"]),
        "e2_op_seq": int(pe["e2_op_seq"]),
        "e2_lane": int(pe["e2_lane"]),
        "parent_first_edge": int(pe["parent_first_edge"]),
        "parent_first_line": int(pe["parent_first_line"]),
        "elem_edge": int(pe["edge"]),
        "elem_line": int(pe["line"]),
        "compute_idx": int(pe["compute_idx"]),
        "elem_right_edge": int(pe["right_edge"]),
        "elem_right_line": int(pe["right_line"]),
        "elem_right_compute_idx": int(pe["right_compute_idx"]),
        "pe_block": int(pe["pe_block"]),
        "pe_block_right": int(pe["pe_block_right"]),
        "strip": int(pe["strip"]),
        "row_in_strip": int(pe["row_in_strip"]),
        "k_half": int(pe["k_half"]),
        "pe_a_lane": int(pe["pe_a_lane"]),
        "tk_vec_lane": int(pe["tk_vec_lane"]),
        "valid_lanes": int(pe["valid_lanes"]),
        "mask_hex": str(pe["mask_hex"]),
        "pe_a_hex": str(pe["pe_a_hex"]),
        "pe_a_word_hex": str(pe["pe_a_word_hex"]),
        "pe_a_source": str(pe["pe_a_source"]),
        "edges_file": str(pe["edges_file"]),
        "edges_sha256": str(pe["edges_sha256"]),
        "supply_file": str(pe["supply_file"]),
        "supply_line": int(pe["supply_line"]),
        "supply_right_line": int(pe["supply_right_line"]),
        "supply_sha256": str(pe["supply_sha256"]),
        "uce_file": str(pe["uce_file"]),
        "uce_sha256": str(pe["uce_sha256"]),
        "supply_sources": list(pe["supply_sources"]),
      }

    for okey, bm_map in sorted(ex5_table["bookmarks"].items()):
      for coord_lbl in ("(0,0)", "(15,31)", "(0,15)", "(0,16)", "(3,19)"):
        rec = bm_map.get(coord_lbl)
        if rec is None:
          continue
        c2_pe = rec["c2_elem_pe"]
        c3_pe = rec["c3_elem_pe"]
        c2_blk = _chain_bm_block(c2_pe)
        c3_blk = _chain_bm_block(c3_pe)
        m_val = int(rec["m"])
        k_val = int(rec["k"])
        bms.append(
          {
            "bookmark": f"EX5/TK/{okey}{coord_lbl}",
            "family": "EX5/TK",
            "kind": "positive",
            "case": spec.case_label,
            "mode": spec.mode_label,
            "run": spec.run_id,
            "edge": int(rec["sh_vis_edge"]),
            "track": "Frame / W4",
            "owner": okey,
            "instance": f"C2:{c2_blk['instance']}/C3:{c3_blk['instance']}",
            "phase": "stage1->transpose->stage2",
            "chain": "C2+C3",
            "pc": f"C2:{c2_blk['parent_pc']}/C3:{c3_blk['parent_pc']}",
            "tag": f"C2:{c2_blk['parent_tag']}/C3:{c3_blk['parent_tag']}",
            "stage2_preload": s2_pre,
            "coord": {"m": m_val, "k": k_val, "k_pair": k_val >> 1, "k_half": k_val & 1},
            "bit_pattern": {
              "c_hw_hex": str(rec["c_hw_hex"]),
              "d_hw_hex": str(rec["d_hw_hex"]),
              "t_hw_hex": str(rec["t_hw_hex"]),
              "tk_hw_hex": str(rec["tk_hw_hex"]),
              "y_hw_hex": str(rec["y_hw_hex"]),
              "c2_pe_a_hex": c2_blk["pe_a_hex"],
              "c3_pe_a_hex": c3_blk["pe_a_hex"],
            },
            "stage2_chains": {"C2": c2_blk, "C3": c3_blk},
            "tk_supply": {
              "w4_file": w4_src["relpath"],
              "w4_sha256": w4_src["sha256"],
              "sh_vis_edge": int(rec["sh_vis_edge"]),
              "sh_vis_line": int(rec["sh_vis_line"]),
              "tk_read_rsp_edges": list(rec["tk_read_rsp_edges"]),
              "tk_read_rsp_lines": list(rec["tk_read_rsp_lines"]),
              "tk_read_deliver_edges": list(rec["tk_read_deliver_edges"]),
              "tk_read_deliver_lines": list(rec.get("tk_read_deliver_lines", ())),
            },
            "summary": (
              f"Ex5 {okey} {coord_lbl}: C={rec['c_hw_hex']}@{rec['c_vis_edge']} + D={rec['d_hw_hex']} "
              f"-> T={rec['t_hw_hex']}@{rec['t_vis_edge']} -> lhu@{rec['lhu_rsp_edge']} "
              f"-> sh TK={rec['tk_hw_hex']}@{rec['sh_vis_edge']} -> TK_rd@{rec['tk_read_rsp_edges']} "
              f"-> C2(parent_first@{c2_blk['parent_first_edge']}, elem@{c2_blk['elem_edge']}"
              f"[idx={c2_blk['compute_idx']},blk={c2_blk['pe_block']}/{c2_blk['pe_block_right']},"
              f"strip={c2_blk['strip']},lane={c2_blk['pe_a_lane']},tag={c2_blk['parent_tag']},"
              f"pc={c2_blk['parent_pc']},src={c2_blk['pe_a_source']}@"
              f"{c2_blk['supply_file']}:{c2_blk['supply_line']}]) "
              f"/ C3(parent_first@{c3_blk['parent_first_edge']}, elem@{c3_blk['elem_edge']}"
              f"[idx={c3_blk['compute_idx']},blk={c3_blk['pe_block']}/{c3_blk['pe_block_right']},"
              f"strip={c3_blk['strip']},lane={c3_blk['pe_a_lane']},tag={c3_blk['parent_tag']},"
              f"pc={c3_blk['parent_pc']},src={c3_blk['pe_a_source']}@"
              f"{c3_blk['supply_file']}:{c3_blk['supply_line']}]) "
              f"-> Y={rec['y_hw_hex']}@{rec['y_vis_edge']}"
            ),
            "raw_file": w4_src["relpath"],
            "compressed": w4_src["compressed"],
            "raw_line": int(rec["sh_vis_line"]),
            "line_index": 0,
            "raw_sha256": w4_src["sha256"],
          }
        )

  # 4. END_SCOPE positive & held counter-evidence (D2: strict raw edges C0 binding)
  if "END_SCOPE" in spec.bookmark_tags:
    bms.append(_resolve_end_scope_bookmark(spec, facts, root))

  # 5. LAST_USE positive & whole-task / mid-phase counter-evidence
  if "LAST_USE" in spec.bookmark_tags:
    if not facts["last_use_milestones"]:
      if spec.run_id in (
        "repair_p2_01_last_use_w1_reclaim/n3_peer_wake",
        "profile/control_w1_last_use/n3_last_use/cold/rep1",
      ):
        raise DerivedTraceError("FAIL", f"{spec.run_id}: missing required MATRIX_LAST_USE milestone")
    else:
      lu = facts["last_use_milestones"][0]
      bms.append(
        {
          "bookmark": "LAST_USE"
          if spec.run_id == "repair_p2_01_last_use_w1_reclaim/n3_peer_wake"
          else f"LAST_USE/{spec.run_id}",
          "family": "LAST_USE",
          "kind": "positive",
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": int(lu["edge"]),
          "track": f"Task ctx{lu['ctx_slot']} (W1/phase/retire)",
          "owner": lu["owner"],
          "instance": None,
          "phase": "post_final_matrix_phase",
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            f"MATRIX_LAST_USE commit at edge {lu['edge']} "
            f"(reserved_pairs={lu['reserved_pairs']}, free_pairs={lu['free_pairs']})"
          ),
          "raw_file": lu["raw_file"],
          "compressed": lu["compressed"],
          "raw_line": int(lu["raw_line"]),
          "line_index": 0,
          "raw_sha256": lu["raw_sha256"],
        }
      )
      if spec.run_id == "cu_n4_matmul_add_matmul/dual":
        # Ex5 Stage-1/Stage-2 mid-phase no-release counter-evidence (bound to actual owner)
        lu_owner = str(lu["owner"])
        lu_edge = int(lu["edge"])
        rel_ev = next(
          (
            w
            for w in facts["w1_dut_events"]
            if w.get("event_kind") == "tile_phase_release"
            and w.get("owner") is not None
            and f"ctx{w['owner'][0]}_gen{w['owner'][1]}" == lu_owner
            and int(w["edge"]) < lu_edge
          ),
          None,
        )
        if rel_ev is None:
          raise DerivedTraceError(
            "FAIL",
            f"{spec.run_id}: missing pre-LAST_USE tile_phase_release for owner {lu_owner} "
            f"before edge {lu_edge}",
          )
        rel_ow = rel_ev["owner"]
        rel_owner_str = f"ctx{rel_ow[0]}_gen{rel_ow[1]}"
        bms.append(
          {
            "bookmark": "LAST_USE_EX5_MID_PHASE_NO_RELEASE",
            "family": "LAST_USE_COUNTEREXAMPLE",
            "kind": "counterexample",
            "case": spec.case_label,
            "mode": spec.mode_label,
            "run": spec.run_id,
            "edge": int(rel_ev["edge"]),
            "track": f"Task ctx{rel_ow[0]} (W1/phase/retire)",
            "owner": rel_owner_str,
            "instance": None,
            "phase": "stage1_release_only",
            "chain": None,
            "pc": None,
            "tag": None,
            "summary": (
              f"Ex5 Stage-1 boundary ({rel_owner_str}) emits lease tile_phase_release only "
              "(ZERO mid-phase MATRIX_LAST_USE before Stage-2)"
            ),
            "raw_file": rel_ev["raw_file"],
            "compressed": rel_ev["compressed"],
            "raw_line": int(rel_ev["raw_line"]),
            "line_index": 0,
            "raw_sha256": rel_ev["raw_sha256"],
          }
        )
  if "LAST_USE_WHOLE" in spec.bookmark_tags:
    bms.extend(_resolve_whole_task_control_bookmarks(spec, facts))

  # 6. CANCEL_REUSE positive + late-echo rejection counter-evidence (D3 + N1)
  if "CANCEL_REUSE" in spec.bookmark_tags:
    bms.extend(_resolve_cancel_bookmarks(spec, facts))

  # 7. Y_VISIBLE positive (admit -> store -> MFE -> remote_ack -> OUTPUT_READY) & D3 strict delayed-ACK CE
  if "Y_VISIBLE_DELAYED" in spec.bookmark_tags:
    bms.append(_resolve_ctrl_f_delayed_y_bookmark(spec, facts, root))
  elif "Y_VISIBLE" in spec.bookmark_tags and facts["mfe_out_moves"]:
    cand_outs = [m for m in facts["mfe_out_moves"] if m.get("remote_ack") is not None]
    last_out = max(cand_outs, key=lambda m: int(m["remote_ack"]), default=None)
    if last_out is not None:
      ow_k = f"ctx{last_out['owner'][0]}_gen{last_out['owner'][1]}"
      ow_or = facts["output_ready_by_owner"].get(ow_k)
      bms.append(
        {
          "bookmark": (
            "Y_VISIBLE" if spec.run_id == "triple_lmd_n4_2plus2/full_pool" else f"Y_VISIBLE/{spec.run_id}"
          ),
          "family": "Y_VISIBLE",
          "kind": "positive",
          "case": spec.case_label,
          "mode": spec.mode_label,
          "run": spec.run_id,
          "edge": int(last_out["remote_ack"]),
          "track": f"MFE ctx{last_out['owner'][0]} outbound",
          "owner": ow_k,
          "instance": None,
          "phase": "outbound_publish",
          "chain": None,
          "pc": None,
          "tag": last_out["txn_id"],
          "summary": (
            f"owner={ow_k} txn={last_out['txn_id']} (min_shift=0): "
            f"first_admit@{facts['first_admit_edge']} -> submit@{last_out['submit']} -> "
            f"local_close@{last_out['local_close']} -> remote_ack@{last_out['remote_ack']} -> "
            f"wait_release@{last_out['wait_release']} -> OUTPUT_READY@{ow_or}"
          ),
          "raw_file": mfe_meta["relpath"],
          "compressed": mfe_meta["compressed"],
          "raw_line": int(last_out["remote_ack_line"]),
          "line_index": 0,
          "raw_sha256": mfe_meta["sha256"],
        }
      )

  return bms


def _render_derived_readme(
  out_root: Path,
  run_records: Sequence[Mapping[str, Any]],
  bookmarks: Sequence[Mapping[str, Any]],
  ex5_ce: Mapping[str, Any],
  v25_receipt: Mapping[str, Any],
  v26_receipt: Mapping[str, Any],
  v24_formal: Mapping[str, Any],
  coi_reports: Mapping[str, Any],
  *,
  tar_name: str = "archive-v4-27.tar.gz",
  external_witness_name: str = "witness-v4-27-external.json",
) -> str:
  """Render human-first Chinese landing page `derived/README.md` (zero absolute host paths!)."""
  safe_tar_name = Path(tar_name).name
  safe_wit_name = Path(external_witness_name).name
  by_id = {str(r["id"]): r for r in run_records}

  def _link_from_derived(rel_from_root: str, label: str | None = None) -> str:
    # derived/README.md lives at <root>/derived/README.md
    if rel_from_root.startswith("derived/"):
      rel = rel_from_root[len("derived/") :]
    else:
      rel = f"../{rel_from_root}"
    return f"[{label or Path(rel).name}]({rel})"

  def _run_links(rid: str) -> str:
    r = by_id.get(rid)
    if r is None:
      return "N/A"
    p_links = " / ".join(
      _link_from_derived(p, "Perfetto" if i == 0 else f"p{i}") for i, p in enumerate(r["perfetto_relpaths"])
    )
    parts = [
      p_links,
      _link_from_derived(r["trace_txt_relpath"], "trace.txt"),
      _link_from_derived(r["disasm_relpath"], "disasm.txt"),
      _link_from_derived(r["sql_audit_relpath"], "sql-audit"),
    ]
    if r.get("ex5_512_relpath"):
      parts.append(_link_from_derived(r["ex5_512_relpath"], "512-table"))
    return " · ".join(parts)

  def _find_bm(fam: str, kind: str | None = None, run_id: str | None = None) -> Mapping[str, Any] | None:
    for b in bookmarks:
      if (
        b.get("family") == fam
        and (kind is None or b.get("kind") == kind)
        and (run_id is None or b.get("run") == run_id)
      ):
        return b
    return None

  def _find_bm_by_name(name: str, run_id: str | None = None) -> Mapping[str, Any] | None:
    for b in bookmarks:
      if b.get("bookmark") == name and (run_id is None or b.get("run") == run_id):
        return b
    return None

  def _fmt_end_bm(bm: Mapping[str, Any] | None) -> str:
    if bm is None:
      return "N/A"
    return (
      f"edge `{bm['edge']}`, `{bm['owner']}`, `{bm['track']}`, "
      f"`instance={bm['instance']}`, `phase={bm['phase']}`, "
      f"`chain={bm['chain']}`, `op_seq={bm['op_seq']}`"
    )

  def _fmt_whole_task_pair(bm_ret: Mapping[str, Any] | None, bm_open: Mapping[str, Any] | None) -> str:
    if bm_ret is None and bm_open is None:
      return "N/A"
    ret_s = (
      f"`{bm_ret['bookmark']}`@{bm_ret['edge']} (`{bm_ret['owner']}`, `{bm_ret['track']}`)"
      if bm_ret is not None
      else "N/A"
    )
    open_s = (
      f"`{bm_open['bookmark']}`@{bm_open['edge']} (`{bm_open['owner']}`, `{bm_open['track']}`)"
      if bm_open is not None
      else "N/A"
    )
    return f"{ret_s} -> {open_s}"

  bm_fm = _find_bm("FOUR_MAC", "positive", "four_mac_n4_2plus2/default_2plus2")
  bm_fm_ce = _find_bm("FOUR_MAC_PARTIAL_GRANT", "counterexample", "four_mac_n4_2plus2/default_2plus2")
  bm_lmd0 = _find_bm("LMD/0", "positive", "triple_lmd_n4_2plus2/full_pool")
  bm_lmd3 = _find_bm("LMD/3", "positive", "triple_lmd_n4_2plus2/full_pool")
  bm_lmd_st = _find_bm("LMD_STITCHED_ONLY", "counterexample")
  bm_lmd_dd = _find_bm(
    "LMD_DELAYED_DRAIN_AM0_WAIT", "counterexample", "pipe_controls/ctrl_c_hold_c0_drain_n4"
  )
  bm_ex5 = _find_bm("EX5/TK", "positive", "cu_n4_matmul_add_matmul/dual")
  bm_es_base = _find_bm_by_name("END_SCOPE/baseline", "repair_p1_05_narrowed_end_scope/baseline")
  bm_es_disj = _find_bm_by_name(
    "END_SCOPE/disjoint_p_delayed", "repair_p1_05_narrowed_end_scope/disjoint_p_delayed"
  )
  bm_es_peer = _find_bm_by_name(
    "END_SCOPE/peer_ctx1_move_delayed", "repair_p1_05_narrowed_end_scope/peer_ctx1_move_delayed"
  )
  bm_es_ce = _find_bm_by_name("END_SCOPE_HELD", "repair_p1_05_narrowed_end_scope/related_store_held")
  bm_lu = _find_bm("LAST_USE", "positive", "repair_p2_01_last_use_w1_reclaim/n3_peer_wake")
  bm_wt_v25_ret = _find_bm_by_name(
    "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim",
    "repair_p2_01_last_use_w1_reclaim/n3_whole_task",
  )
  bm_wt_v25_open = _find_bm_by_name(
    "LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim",
    "repair_p2_01_last_use_w1_reclaim/n3_whole_task",
  )
  bm_wt_v26_ret = _find_bm_by_name(
    "LAST_USE_WHOLE_TASK_CONTROL", "profile/control_w1_last_use/n3_whole_task/cold/rep1"
  )
  bm_wt_v26_open = _find_bm_by_name(
    "LAST_USE_WHOLE_TASK_PEER_OPEN", "profile/control_w1_last_use/n3_whole_task/cold/rep1"
  )
  bm_cr = _find_bm(
    "CANCEL_REUSE", "positive", "cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison"
  )
  bm_cr_ce = _find_bm(
    "CANCEL_LATE_ECHO_REJECTED",
    "counterexample",
    "cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison",
  )
  bm_yv = _find_bm("Y_VISIBLE", "positive", "triple_lmd_n4_2plus2/full_pool")
  bm_yv_ce_n4 = _find_bm(
    "Y_VISIBLE_ACK_DELAYED", "counterexample", "pipe_controls/ctrl_f_delay_write_final_y_n4"
  )
  bm_yv_ce_n1 = _find_bm(
    "Y_VISIBLE_ACK_DELAYED", "counterexample", "pipe_controls/ctrl_f_delay_write_final_y_n1"
  )

  ctx1_ce = ex5_ce.get("contexts", {}).get("ctx1", {})
  wt_diff = ctx1_ce.get("wrong_transpose", {}).get("first_y_diff", {})
  wr_diff = ctx1_ce.get("wrong_rounding", {}).get("primary_first_diff", {})

  r27_extra_links: list[str] = []
  if (out_root / "gates/negative_mutation_gate.json").is_file():
    r27_extra_links.append("[R27 负例门](../gates/negative_mutation_gate.json)")
  if (out_root / "formal/final_dependency_map.json").is_file():
    r27_extra_links.append("[依赖闭环图](../formal/final_dependency_map.json)")
  r27_extra_str = (" · " + " · ".join(r27_extra_links)) if r27_extra_links else ""

  lines: list[str] = [
    "# Coral Nexus N=4 示例与 Policy v4 派生 Trace 交接首页 (Card V4-27)",
    "",
    (
      f"> **当前复审状态**: `review_state: {REQUIRED_REVIEW_STATE}` "
      "(打包侧自动离线校验通过后进入待审态, **独立复核与用户最终签收均尚未完成**; "
      "最终联合验收 **Card V4-28** 须待独立断网空目录冷复判及用户亲自审阅本页、"
      "全窗 Perfetto Trace、反汇编、书签与反例后明确裁决)."
    ),
    (
      "> **明确非目标与边界**: D 变体 RVV 硬件扩展保持 `suspended_original_rvv_only`; "
      "性能批次仅报事实 (`perf_verdict: facts_only`), **未评估且未批准 E3 性能门** "
      "(`e3: NOT_EVALUATED`); 不宣称硅片频率、面积或功耗; 不修改 `tasks.md`、旧冻结封印或上游子模块."
    ),
    "",
    "## 置顶观察指南 (按 Plan §6 书签名在 Perfetto 中直接搜索定位)",
    "",
    (
      "所有 Perfetto 文件均采用 `1 us = 1 DUT posedge` (SQL 中 `ts / 1000 = edge`), "
      "物理实例按 `VME 0`..`VME 3` 显式分组, 无需猜测轨道归属. "
      "点击下方链接即可打开对应全窗 Trace、文本时间线、零 `<unknown>` 反汇编、SQL 审计报告与原始证据."
    ),
    "",
    "| 搜索书签 | 正例见证 (你应当看到什么) | 反证见证 (必须能追到的反例) |",
    "| --- | --- | --- |",
    (
      f"| `FOUR_MAC` | {_run_links('four_mac_n4_2plus2/default_2plus2')} - 书签 `FOUR_MAC` "
      f"(首拍 edge `{bm_fm['edge'] if bm_fm else 'N/A'}`, 共 "
      f"`{by_id['four_mac_n4_2plus2/default_2plus2']['sql_q2_count']}` 拍): "
      "同一竖线上 `VME 0..3 / M` 均有有效 PE 握手, 分属两 Context 互斥 grant | "
      f"满授予 `0xF` 窗口内缺有效 MAC 拍: `FOUR_MAC_PARTIAL_GRANT` "
      f"(edge `{bm_fm_ce['edge'] if bm_fm_ce else 'N/A'}`, 见 [bookmarks.json](bookmarks.json) "
      "列出缺实例与当拍 stall_bits) 及单侧背压对照 "
      f"{_run_links('four_mac_n4_2plus2/single_side_backpressure_2plus2')} |"
    ),
    (
      f"| `LMD/0..3` | N=4 满池 {_run_links('triple_lmd_n4_2plus2/full_pool')} "
      f"(`LMD/0`@{bm_lmd0['edge'] if bm_lmd0 else 'N/A'} .. "
      f"`LMD/3`@{bm_lmd3['edge'] if bm_lmd3 else 'N/A'}, 共 "
      f"`{by_id['triple_lmd_n4_2plus2/full_pool']['sql_q3_count']}` 拍覆盖 `[0,1,2,3]`) "
      "及 N=1/2/3: 同实例同拍 `CU.L(block=2) & CU.M(block=1) & CU.D(block=0)`, "
      "显示 group 代次与 AM0/AM1 | "
      f"相邻拍 (t 仅 LM / t+1 仅 MD, gap=1) 不可拼接反例 `LMD_STITCHED_ONLY` "
      f"({bm_lmd_st.get('observation_kind') if bm_lmd_st else 'N/A'}, "
      f"lm={bm_lmd_st.get('lm_edge') if bm_lmd_st else 'N/A'}, "
      f"md={bm_lmd_st.get('md_edge') if bm_lmd_st else 'N/A'}, "
      "见 [lmd_adjacent_counterexample.json](lmd_adjacent_counterexample.json); "
      "绝不用相隔 367 拍实测窗口代签)、"
      "跨实例不拼接 (由 SQL Q3 `scope_key` 强制隔离)、"
      "延迟末读与 C2 等待 AM0 安全释放 `LMD_DELAYED_DRAIN_AM0_WAIT` "
      f"(edge `{bm_lmd_dd['edge'] if bm_lmd_dd else 'N/A'}`, "
      f"{_run_links('pipe_controls/ctrl_c_hold_c0_drain_n4')} / "
      f"{_run_links('pipe_controls/ctrl_b_hold_c0_mac_n4')}) "
      "及四格消融 `serial`/`operand_double_only`/`am_double_only` (`Q3=0`) |"
    ),
    (
      f"| `EX5/TK` | {_run_links('cu_n4_matmul_add_matmul/dual')} 与本地 PRELOAD 对照 "
      f"{_run_links('gen_ex5_stage2_local_preload_control/dual')} - "
      "书签 `EX5/TK/ctx0_gen0(0,0)`..`(15,31)`、`(0,15)`/`(0,16)`、`(3,19)` "
      f"(首书签 edge `{bm_ex5['edge'] if bm_ex5 else 'N/A'}`), "
      "[512 项完整原始表](cu_n4_matmul_add_matmul/dual/ex5_512_table.json) "
      "逐项串联 `C, D -> Add -> T -> lhu/sh -> TK -> C2/C3 -> Y` | "
      "数值首差异定位 [ex5_counterexamples.json](ex5_counterexamples.json) "
      f"(错转置首个 Y 差异 `(m={wt_diff.get('m')}, n={wt_diff.get('n')})` "
      f"`{wt_diff.get('oracle_y_hex')}` vs `{wt_diff.get('wrong_transpose_y_hex')}`; "
      f"错舍入/省收窄首个差异 `{wr_diff.get('stage')}` "
      f"`(m={wr_diff.get('m')}, k={wr_diff.get('k')})` "
      f"`{wr_diff.get('oracle_t_hex')}` vs `{wr_diff.get('elided_narrow_t_hex')}`) + 静态合同拒收 "
      "[wrong_concat_axis_transpose.json]"
      "(../v4_25/architecture/repair_p1_02_general_value_dag_and_widen/wrong_concat_axis_transpose.json) / "
      "[skipped_narrow_fp32_passthrough.json]"
      "(../v4_25/architecture/repair_p1_02_general_value_dag_and_widen/"
      "skipped_narrow_fp32_passthrough.json) |"
    ),
    (
      f"| `END_SCOPE` | baseline {_run_links('repair_p1_05_narrowed_end_scope/baseline')} "
      f"(`END_SCOPE/baseline`: {_fmt_end_bm(bm_es_base)})、"
      f"{_run_links('repair_p1_05_narrowed_end_scope/disjoint_p_delayed')} "
      f"(`END_SCOPE/disjoint_p_delayed`: {_fmt_end_bm(bm_es_disj)}) 与 "
      f"{_run_links('repair_p1_05_narrowed_end_scope/peer_ctx1_move_delayed')} "
      f"(`END_SCOPE/peer_ctx1_move_delayed`: {_fmt_end_bm(bm_es_peer)}): "
      "不相交自预取与对端搬运在途时目标 owner 的 C0 END 正常前进 (链 END 边界提交, 非 Task 退休) | "
      f"同范围 store 延迟保护 C0 END: `END_SCOPE_HELD` "
      f"({_fmt_end_bm(bm_es_ce)}, "
      f"{_run_links('repair_p1_05_narrowed_end_scope/related_store_held')}, "
      "C0 END 延迟 >=180 拍且严格晚于最后可见 store) |"
    ),
    (
      f"| `LAST_USE` | N=3 提前释放唤醒对端 {_run_links('repair_p2_01_last_use_w1_reclaim/n3_peer_wake')} "
      f"(`LAST_USE`@{bm_lu['edge'] if bm_lu else 'N/A'}, W1 `free_pairs` 改变后 B 在 A 的 RVV 尾段获授) "
      f"与匹配正例 {_run_links('profile/control_w1_last_use/n3_last_use/cold/rep1')} | "
      "四类反证: (1) 双份 N=3 旧整 Task 保持对照 (无早释放, 阻塞者 `tile_retire` 释放配额后对端首次 "
      "`tile_phase_open`): "
      f"V4-25 {_run_links('repair_p2_01_last_use_w1_reclaim/n3_whole_task')} "
      f"({_fmt_whole_task_pair(bm_wt_v25_ret, bm_wt_v25_open)}) 与 "
      f"V4-26 {_run_links('profile/control_w1_last_use/n3_whole_task/cold/rep1')} "
      f"({_fmt_whole_task_pair(bm_wt_v26_ret, bm_wt_v26_open)}); "
      f"(2) 回执背压 3 拍保持 {_run_links('cancel_reset_reuse_n3/during_matrix_last_use_hold')} 与 "
      "[wait_for_future_release.json]"
      "(../v4_25/architecture/at02a_v4_quota_and_deadlock_controls/wait_for_future_release.json); "
      "(3) 重复消息幂等 (见 [v4_25/receipt.json](../v4_25/receipt.json) 与 C022/W1 单测门); "
      "(4) Ex5 中段未结束后续阶段无早释放 (`LAST_USE_EX5_MID_PHASE_NO_RELEASE`, "
      f"{_run_links('cu_n4_matmul_add_matmul/dual')}) |"
    ),
    (
      "| `CANCEL_REUSE` | N=4 双向同时取消 "
      f"{_run_links('cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison')} "
      f"(`CANCEL_REUSE`@{bm_cr['edge'] if bm_cr else 'N/A'}) 及 N=1..4 全部 11 个取消点: "
      "单连续 DUT 窗 (`same_dut_continuous=true, port_reset_called=false`) "
      "内完成受理 -> 冻结 -> 7 阶段 RESET -> 同槽新代 -> 正确输出 | "
      "迟到旧代回波注入拒收 (`services.json` 聚合拒收计数摘要, 非逐包原始探针采样): "
      "`CANCEL_LATE_ECHO_REJECTED` "
      f"(edge `{bm_cr_ce['edge'] if bm_cr_ce else 'N/A'}`, `any_echo_accepted=false`, "
      "`group_last_use_gen_mismatch_rejected_delta=1`), 绝不拼接两个冷窗 |"
    ),
    (
      f"| `Y_VISIBLE` | {_run_links('triple_lmd_n4_2plus2/full_pool')} "
      f"(`Y_VISIBLE`@{bm_yv['edge'] if bm_yv else 'N/A'}) 与 {_run_links('triple_lmd_n1/full_pool')}: "
      "串联首次接纳 -> 最后有效写 -> MFE 本地读 -> `local_close` -> 远端写 ACK -> WAIT 释放 "
      "-> `OUTPUT_READY` -> Task 退休 | "
      f"延迟最后远端 ACK 防提前发布: `Y_VISIBLE_ACK_DELAYED` "
      f"(N=4 edge `{bm_yv_ce_n4['edge'] if bm_yv_ce_n4 else 'N/A'}` "
      f"{_run_links('pipe_controls/ctrl_f_delay_write_final_y_n4')} 与 "
      f"N=1 edge `{bm_yv_ce_n1['edge'] if bm_yv_ce_n1 else 'N/A'}` "
      f"{_run_links('pipe_controls/ctrl_f_delay_write_final_y_n1')}, "
      "证明 `OUTPUT_READY` 严格晚于延迟后的 ACK) |"
    ),
    "",
    (
      "核心机器索引: [index.json](index.json) · [bookmarks.json](bookmarks.json) · "
      "[ex5_counterexamples.json](ex5_counterexamples.json) · [V4-25 收据](../v4_25/receipt.json) · "
      f"[V4-26 收据](../v4_26/profile/receipt.json) · [归档清单](../archive_manifest.json){r27_extra_str} "
      "(归档根 `receipt.json` 在离线验签通过后写出)"
    ),
    "",
  ]

  def _add_table(title: str, group_filter: str) -> None:
    rows = [r for r in run_records if r["group"] == group_filter]
    lines.extend(
      [
        f"## {title} (共 {len(rows)} 项)",
        "",
        (
          "| 用例 | 模式 / 子例 | 实际执行槽 (未执行显式标注) | "
          "派生产物 (Perfetto / Trace / Disasm / SQL) | SQL 核对 (Q1/Q2/Q3/LMD) | 原始证据 |"
        ),
        "| --- | --- | --- | --- | --- | --- |",
      ]
    )
    for r in rows:
      slots_desc = ", ".join(f"{k}:{v['status']}" for k, v in sorted(r["slots_summary"].items()))
      sql_desc = (
        f"`{r['sql_verdict']}` (Q1={r['sql_q1_errors']}, Q2={r['sql_q2_count']}, "
        f"Q3={r['sql_q3_count']}, LMD={r['sql_lmd_count']})"
      )
      lines.append(
        f"| `{r['case']}` | `{r['mode']}` | {slots_desc} | {_run_links(r['id'])} | "
        f"{sql_desc} | {_link_from_derived(r['raw_capture_relpath'], 'raw')} |"
      )
    lines.append("")

  _add_table("1. 正式五例 15 对 (ctx0 / ctx1 / dual)", "formal_15")
  _add_table("2. 正式五例 5 项槽位交换对照 (slot_swap: ctx0->B, ctx1->A)", "slot_swap_5")
  _add_table("3. 架构专项、全部 11 项连续取消复位重用与泛化见证", "architecture")
  _add_table("4. R5 修缮正反例与 8 项流水线/可见性延迟对照", "repair")

  # Static refusal controls & segregated legacy regression rows from V4-25
  lines.extend(
    [
      "### 4.1 静态合同拒收、准入死锁拒收与隔离旧版回归索引 (V4-25 58/58 完整覆盖)",
      "",
      (
        "- **P1-02 通用 Value DAG 拒收反例**: "
        "[refusals_index.json]"
        "(../v4_25/architecture/repair_p1_02_general_value_dag_and_widen/refusals_index.json) "
        "(`wrong_concat_axis_transpose`、`skipped_narrow_fp32_passthrough`、"
        "`dead_chain_unreachable`、`joint_event_value_cycle`、`u32_k_preload_overflow_oom`)"
      ),
      (
        "- **AT-02a W1 准入配额与死锁拒收**: "
        "[refusals_index.json]"
        "(../v4_25/architecture/at02a_v4_quota_and_deadlock_controls/refusals_index.json) "
        "(`over_quota_grant`、`hold_one_wait_two`、`cross_owner_cycle`、"
        "`wait_before_producer_or_end`、`wait_for_future_release` + 离线 `CU_WAIT_BEFORE_PRODUCER` 重放)"
      ),
      (
        "- **AT-04 入口与搬运所有权拒收**: "
        "[refusals_index.json](../v4_25/architecture/at04_v4_entry_and_move_ownership/refusals_index.json)"
      ),
      (
        "- **隔离旧版回归 (绝不顶替 v4 行)**: "
        "[v4_25/architecture/legacy](../v4_25/architecture/legacy) "
        "(`cs1_c2_matmul_dual`、`cs1_c2_rvv_smoke`、`r5_v1_v2_isolation`) "
        "及 [v4_25/gates](../v4_25/gates) (`G1` 与 `G1 --scope cu` 双封印)"
      ),
      "",
    ]
  )

  _add_table("5. V4-26 事实型 Profile 代表性样本 (仅报事实, `e3=NOT_EVALUATED`)", "profile")
  _add_table("6. V4-26 逐实例峰值诊断代表性样本 (含 REACHED 与 NOT_REACHED 归因)", "peak")

  # Full R9 retained regressions & suspended D-variant summary from V4-26 (never hide regressions!)
  regs = v26_receipt.get("regressions_retained", [])
  susp_d = v26_receipt.get("suspended_d_rows", [])
  v26_counts = v26_receipt.get("counts", {})
  susp_d_desc = ", ".join(f"`{d['id']}` (`{d['status']}`)" for d in susp_d)
  lines.extend(
    [
      (
        "### 6.1 V4-26 R9 保留退化与暂停范围 (绝不隐去任何退化; "
        "完整 390 行见 [v4_26/profile/receipt.json](../v4_26/profile/receipt.json))"
      ),
      "",
      (
        f"- **测量汇总**: `{v26_counts.get('measurement_pairs_pass')}/"
        f"{v26_counts.get('measurement_pairs_total')}` measurement PASS, "
        f"`{v26_counts.get('peak_pairs_pass')}/{v26_counts.get('peak_pairs_total')}` peak PASS "
        f"(`REACHED={v26_counts.get('peak_reached')}`, "
        f"`NOT_REACHED={v26_counts.get('peak_not_reached')}`), "
        f"`{v26_counts.get('comparisons_total')}` 项匹配比较, **保留 `{len(regs)}` 项退化** "
        "(主窗或排队窗任一退化均原样保留)."
      ),
      f"- **暂停范围 (D 变体)**: {susp_d_desc}",
      "",
      "| # | 轴 / 基线 -> 候选 | 温度 | 退化标志 | 主窗 / 排队窗增量 (精确事实) |",
      "| --- | --- | --- | --- | --- |",
    ]
  )
  for idx_reg, reg in enumerate(regs[:20], 1):
    axis = str(reg.get("axis") or "")
    base_id = str(reg.get("baseline") or "")
    cand_id = str(reg.get("candidate") or "")
    cid = f"{axis}: {base_id} -> {cand_id}" if (base_id and cand_id) else f"reg_{idx_reg}"
    temp = str(reg.get("temperature", ""))
    flags = [
      lbl
      for key, lbl in (
        ("task_window_regression", "task_win"),
        ("enqueue_window_regression", "enq_win"),
        ("queue_wait_regression", "q_wait"),
        ("steady_window_regression", "steady"),
      )
      if reg.get(key) is True
    ]
    kind = ",".join(flags) if flags else "window_or_queue"
    lat_s = reg.get("latency_regression_str")
    qlat_s = reg.get("queued_latency_regression_str")
    be = reg.get("baseline_edges")
    ce = reg.get("candidate_edges")
    if lat_s is not None and qlat_s is not None:
      val = f"lat={lat_s}, queued={qlat_s} (edges {be}->{ce})"
    else:
      val = json.dumps(reg, sort_keys=True)[:90]
    lines.append(f"| {idx_reg} | `{cid}` | `{temp}` | `{kind}` | `{val}` |")
  if len(regs) > 20:
    lines.append(
      f"| ... | 其余 `{len(regs) - 20}` 项保留退化全集 | - | - | "
      "见 [v4_26/profile/receipt.json](../v4_26/profile/receipt.json) `regressions_retained` |"
    )
  lines.append("")

  # Exact 3-layer formal proof classification + COI reports (R2-C3)
  layers = v24_formal.get("layers", {})
  l1 = layers.get("layer1", {})
  l2 = layers.get("layer2", {})
  l3 = layers.get("layer3", {})
  c_n1 = coi_reports["v4_n1"]
  c_n4 = coi_reports["v4_n4"]
  c_mut = coi_reports["v4_n1_mut"]
  lines.extend(
    [
      "## 7. 形式化证明与只读 Tap 影响锥 (COI) 边界 (精确分类, 绝不夸大)",
      "",
      "| 目标 | 归档证明件 | 机器分类 | 严格边界说明 |",
      "| --- | --- | --- | --- |",
      (
        "| `V4-24a_supply_arb_gate` | [audit.json](../formal/v4_24/audit.json) · "
        "[leaf_green_cold_audit.json](../formal/v4_24/leaf_green_cold_audit.json) | "
        f"`{l1.get('classification')}` (`cold_replay_proved={l1.get('cold_replay_proved')}`) | "
        "生产 RTL `v2lean` 导入 + 独立冷重放, 6/6 RTL 变异全杀 |"
      ),
      (
        f"| `V4-24b_supply_arb_protocol` | [audit.json](../formal/v4_24/audit.json) | "
        f"`{l2.get('classification')}` | 抽象协议模型证明, **不等于** RTL 到规格精化证明 |"
      ),
      (
        f"| `V4-24c_whole_tile_four_mac_and_triple_lmd` | [audit.json](../formal/v4_24/audit.json) | "
        f"`{l3.get('classification')}` | 超出无环 `v2lean` 叶子边界, 整 Tile 活性仅做有界验证与 RTL 证据 |"
      ),
      (
        f"| `{coi_reports.get('_label', 'coi_r3')} COI (v4_n1)` | "
        f"[v4_n1_coi_report.json](../formal/{coi_reports.get('_subdir', 'coi_r3')}/"
        "v4_n1_coi_report.json) | "
        f"`{c_n1['classification']}` | `probe_seed_count={c_n1.get('probe_seed_count')}`, "
        f"`pass={c_n1.get('pass')}` |"
      ),
      (
        f"| `{coi_reports.get('_label', 'coi_r3')} COI (v4_n4)` | "
        f"[v4_n4_coi_report.json](../formal/{coi_reports.get('_subdir', 'coi_r3')}/"
        "v4_n4_coi_report.json) | "
        f"`{c_n4['classification']}` | `probe_seed_count={c_n4.get('probe_seed_count')}`, "
        f"`pass={c_n4.get('pass')}` |"
      ),
      (
        f"| `{coi_reports.get('_label', 'coi_r3')} COI mutant` | "
        f"[v4_n1_mutant_coi_report.json](../formal/{coi_reports.get('_subdir', 'coi_r3')}/"
        "v4_n1_mutant_coi_report.json) | "
        f"`{c_mut['classification']}` | 注入探针扇出变异被精确检出 (`pass={c_mut.get('pass')}`) |"
      ),
      "",
      "## 8. 断网只读空目录离线复判命令 (Plan §9.3, 零宿主 Python / 零外部 `/deps` 挂载)",
      "",
      "```bash",
      "# 1. 在空目录解包并核对归档外 SHA-256 与外部见证",
      "U=$(mktemp -d)",
      f"sha256sum -c {safe_tar_name}.sha256",
      f'tar -xzf {safe_tar_name} --no-same-owner -C "$U"',
      "# 2. 在锁定只读断网容器中零宿主挂载、零外部 /deps 直接复判 V4-25 / V4-26 / V4-27 三份收据",
      "docker run --rm --pull=never --network=none --read-only \\",
      '  --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,noexec,nosuid,size=4g -e HOME=/tmp \\',
      '  -v "$U:/evidence:ro" \\',
      f'  -v "/path/outside/{safe_wit_name}:/witness.json:ro" -w /tmp \\',
      "  coral-nexus-builder:c002 python3 -B /evidence/tools/replay_offline.py \\",
      "  --external-witness /witness.json \\",
      "  --witness-sha256 <WITNESS_SHA256> --compare-receipt",
      "```",
      "",
    ]
  )
  return "\n".join(lines)


def _create_normalized_tarball(src_root: Path, tar_path: Path) -> str:
  """Create deterministic `archive-v4-27.tar.gz` with exact `0o444` regular files & `0o555` dirs/tools."""
  exec_rels = frozenset({"tools/trace_processor_shell", "tools/llvm-objdump", "tools/replay_offline.py"})
  entries: list[Path] = []
  for dirpath, dirnames, filenames in os.walk(src_root, followlinks=False):
    dirnames.sort()
    filenames.sort()
    dp = Path(dirpath)
    if dp != src_root:
      entries.append(dp)
    for fn in filenames:
      entries.append(dp / fn)

  tar_path.parent.mkdir(parents=True, exist_ok=True)
  with tarfile.open(tar_path, "w:gz", compresslevel=1) as tf:
    for p in entries:
      rel = p.relative_to(src_root).as_posix()
      ti = tf.gettarinfo(str(p), arcname=rel)
      ti.uid = 0
      ti.gid = 0
      ti.uname = ""
      ti.gname = ""
      ti.mtime = 1700000000
      if p.is_dir():
        ti.mode = 0o555
        tf.addfile(ti)
      else:
        ti.mode = 0o555 if rel in exec_rels else 0o444
        with p.open("rb") as fh:
          tf.addfile(ti, fh)
  return sha256_file(tar_path)


def build_v4_27_archive(
  *,
  out_root: Path,
  v4_25_src: Path,
  v4_25_witness: Path,
  v4_26_src: Path,
  v4_26_enrollment: Path,
  v4_26_witness: Path,
  coi_r2_dir: Path,
  v4_24_dir: Path,
  tar_out: Path,
  external_witness_out: Path,
  trace_processor_bin: Path = DEFAULT_TRACE_PROCESSOR_BIN,
  objdump_bin: Path = DEFAULT_OBJDUMP_BIN,
  max_events_per_volume: int = DEFAULT_MAX_EVENTS_PER_VOLUME,
  run_full_sub_verifiers: bool = True,
  coi_subdir: str = "coi_r3",
  require_pe_ab: bool = True,
  wheels_dir: Path | None = None,
  gates_src: Path | None = None,
  live_rerun_src: Path | None = None,
  w3_src: Path | None = None,
  negative_gate_src: Path | None = None,
  case_timeout_sec: float = 120.0,
) -> dict[str, Any]:
  """Assemble complete V4-27 archive, generate all derived runs, verify, and pack tarball."""
  out_root.mkdir(parents=True, exist_ok=True)

  # 1. Stage v4_25/, v4_26/, witnesses/, tools/, formal/, gates/ (preserve pre-staged gates if omitted)
  if not (out_root / "v4_25").exists():
    print(f"[V4-27] copying v4_25 from {v4_25_src}...", flush=True)
    _copy_regular_tree(v4_25_src, out_root / "v4_25")
  if not (out_root / "v4_26").exists():
    print(f"[V4-27] copying v4_26 from {v4_26_src}...", flush=True)
    _copy_regular_tree(v4_26_src, out_root / "v4_26")

  wit_dir = out_root / "witnesses"
  wit_dir.mkdir(parents=True, exist_ok=True)
  v25_wname = v4_25_witness.name
  v26_ename = v4_26_enrollment.name
  v26_wname = v4_26_witness.name
  for src_w, dst_name in (
    (v4_25_witness, v25_wname),
    (v4_26_enrollment, v26_ename),
    (v4_26_witness, v26_wname),
  ):
    dp = wit_dir / dst_name
    if dp.exists():
      os.chmod(dp, 0o644)
    shutil.copyfile(src_w, dp)
    os.chmod(dp, 0o444)

  print(
    "[V4-27] staging tools/, formal/ and R27 gates/ (including R17 bundled pure-Python wheels)...",
    flush=True,
  )
  tools_dir = out_root / "tools"
  tools_dir.mkdir(parents=True, exist_ok=True)
  for src_bin, dst_name in ((trace_processor_bin, "trace_processor_shell"), (objdump_bin, "llvm-objdump")):
    dp = tools_dir / dst_name
    if dp.exists():
      os.chmod(dp, 0o755)
    shutil.copyfile(src_bin, dp)
    os.chmod(dp, 0o555)
  _stage_py_deps(out_root, wheels_dir=wheels_dir)
  _stage_repo_snapshot(out_root)
  _write_replay_offline_script(out_root)
  r27_srcs = (gates_src, live_rerun_src, w3_src)
  if any(p is not None for p in r27_srcs) and not all(p is not None for p in r27_srcs):
    raise ValueError("--gates-src, --live-rerun-src, and --w3-src must all be provided together")
  if gates_src is not None and live_rerun_src is not None and w3_src is not None:
    stage_r27_formal_and_gates(
      out_root,
      gates_src=gates_src,
      live_rerun_src=live_rerun_src,
      w3_src=w3_src,
      v4_24_dir=v4_24_dir,
      coi_dir=coi_r2_dir,
      coi_subdir=coi_subdir,
      v4_25_witness=out_root / "witnesses" / v25_wname,
      negative_gate_src=negative_gate_src,
      allow_narrow_test=False,
      case_timeout_sec=case_timeout_sec,
    )
  else:
    _stage_formal_evidence(out_root, coi_r2_dir, v4_24_dir, coi_subdir=coi_subdir)

  # Fail fast before deriving 108 traces: official archive build MUST NEVER publish narrow/stale gates!
  r27_sum, r27_errs = verify_r27_formal_and_gates(out_root, allow_narrow_test=False)
  neg_mode = (r27_sum.get("negative_mutation_gate") or {}).get("batch_mode")
  neg_elig = (r27_sum.get("negative_mutation_gate") or {}).get("official_delivery_eligible")
  if r27_errs or neg_mode != BATCH_MODE_OFFICIAL or neg_elig is not True:
    raise RuntimeError(
      "V4-27 official archive build refused non-official or failing R27 formal/gates "
      f"(batch_mode={neg_mode!r}, official_delivery_eligible={neg_elig!r}): {r27_errs[:5]}"
    )

  # 2. Build ELF index strictly from inside out_root and derive all ~76 runs!
  derived_dir = out_root / "derived"
  derived_dir.mkdir(parents=True, exist_ok=True)
  elf_index = build_elf_index(
    [out_root / "v4_25/packages", out_root / "v4_25/architecture", out_root / "v4_26/packages"]
  )
  disasm_cache: dict[str, dict[str, Any]] = {}

  ex5_in_dir = out_root / "v4_25/inputs/cu_n4_matmul_add_matmul/logical"
  ex5_inputs_by_ctx = {
    c: {k: (ex5_in_dir / f"ctx{c}_{k}.bin").read_bytes() for k in ("A", "B", "D", "W")} for c in (0, 1)
  }
  ex5_ce = build_ex5_first_diff_counterexamples(ex5_inputs_by_ctx)
  ex5_ce_path = derived_dir / "ex5_counterexamples.json"
  ex5_ce_path.write_text(json.dumps(ex5_ce, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  roster = build_official_run_roster()
  run_records: list[dict[str, Any]] = []
  all_bookmarks: list[dict[str, Any]] = []

  print(f"[V4-27] deriving {len(roster)} runs (disasm + trace.txt + Perfetto + SQL audit)...", flush=True)
  for idx_r, spec in enumerate(roster, 1):
    cdir = out_root / spec.raw_capture_relpath
    if not cdir.is_dir():
      raise FileNotFoundError(f"roster capture directory missing: {cdir}")
    r_out = derived_dir / spec.out_subdir
    r_out.mkdir(parents=True, exist_ok=True)

    prof = detect_capture_profile(cdir, elf_index)
    disasm_p = r_out / f"{spec.stem}.disasm.txt"
    dinfo = generate_and_verify_disasm(
      cdir, prof, disasm_p, objdump_bin=tools_dir / "llvm-objdump", disasm_cache=disasm_cache
    )
    facts = extract_raw_capture_facts(cdir, prof, dinfo, rel_prefix=spec.raw_capture_relpath)

    ex5_table: dict[str, Any] | None = None
    ex5_rel: str | None = None
    if spec.is_ex5:
      ex5_table = build_ex5_512_table(
        cdir,
        prof,
        dinfo,
        ex5_inputs_by_ctx,
        rel_prefix=spec.raw_capture_relpath,
        stage2_preload=spec.stage2_preload,
        require_pe_ab=require_pe_ab,
      )
      ex5_p = r_out / "ex5_512_table.json"
      ex5_p.write_text(json.dumps(ex5_table, indent=2, sort_keys=True) + "\n", encoding="utf-8")
      ex5_rel = ex5_p.relative_to(out_root).as_posix()

    run_bms = _extract_run_bookmarks(spec, facts, ex5_table, out_root)
    if spec.run_id == "cu_n4_matmul_add_matmul/dual":
      run_bms.append(
        {
          "bookmark": "EX5_WRONG_TRANSPOSE_AND_ROUNDING_FIRST_DIFF",
          "family": "EX5_COUNTEREXAMPLE",
          "kind": "counterexample",
          "case": "cu_n4_matmul_add_matmul",
          "mode": "dual",
          "run": "cu_n4_matmul_add_matmul/dual",
          "edge": None,
          "track": "Oracle / Ex5",
          "owner": "ctx0+ctx1",
          "instance": None,
          "phase": "stage1+stage2",
          "chain": None,
          "pc": None,
          "tag": None,
          "summary": (
            "Deterministic Ex5 first-difference localization for wrong transpose, "
            "skipped Add, and elided Stage-1 RNE narrow"
          ),
          "raw_file": "derived/ex5_counterexamples.json",
          "compressed": None,
          "raw_line": 1,
          "line_index": 0,
          "raw_sha256": sha256_file(ex5_ce_path),
        }
      )
    all_bookmarks.extend(run_bms)

    vols = emit_perfetto_traces(
      facts,
      run_bms,
      r_out,
      spec.stem,
      include_vme=prof.has_v4_probes,
      max_events_per_volume=max_events_per_volume,
    )
    vol_paths = [v["path"] for v in vols]
    sql_audit = run_perfetto_sql_audit(
      vol_paths,
      facts,
      run_bms,
      trace_processor_bin=tools_dir / "trace_processor_shell",
      require_four_mac=spec.require_four_mac,
      require_triple_instances=spec.require_triple_instances,
      require_empty_triple=spec.require_empty_triple,
      include_vme=prof.has_v4_probes,
    )
    if sql_audit["verdict"] != "PASS":
      raise RuntimeError(f"SQL audit failed on {spec.run_id}: {sql_audit['errors']}")
    sa_p = r_out / "sql-audit.json"
    sa_p.write_text(json.dumps(sql_audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    trace_p = r_out / f"{spec.stem}.trace.txt"
    trace_sha = write_trace_txt(
      trace_p,
      run_label=spec.run_id,
      profile=prof,
      disasm_info=dinfo,
      facts=facts,
      sql_audit=sql_audit,
      bookmarks_for_run=run_bms,
    )

    uce_sum = facts.get("uce_stream_summary", {})
    uce_cnts = uce_sum.get("counts", {}) if isinstance(uce_sum, Mapping) else {}
    run_records.append(
      {
        "id": spec.run_id,
        "group": spec.group,
        "case": spec.case_label,
        "mode": spec.mode_label,
        "note": spec.note,
        "profile_kind": prof.kind,
        "has_uce_stream": bool(uce_sum.get("has_uce_stream", prof.has_v4_probes)),
        "stream_class": str(uce_sum.get("stream_class", "")),
        "uce_e2_count": int(uce_cnts.get("uce_e2_total", 0)),
        "retire_pre_reset_count": int(uce_cnts.get("retire_pre_reset", 0)),
        "retire_total_count": int(uce_cnts.get("retire_total", 0)),
        "instances": prof.instances,
        "last_edge": prof.last_edge,
        "raw_capture_relpath": spec.raw_capture_relpath,
        "disasm_relpath": disasm_p.relative_to(out_root).as_posix(),
        "disasm_sha256": dinfo["disasm_sha256"],
        "trace_txt_relpath": trace_p.relative_to(out_root).as_posix(),
        "trace_txt_sha256": trace_sha,
        "perfetto_relpaths": [v["path"].relative_to(out_root).as_posix() for v in vols],
        "perfetto_volumes": [
          {
            "relpath": v["path"].relative_to(out_root).as_posix(),
            "first_edge": v["first_edge"],
            "last_edge": v["last_edge"],
            "event_count": v["event_count"],
            "bytes": v["bytes"],
            "sha256": v["sha256"],
          }
          for v in vols
        ],
        "sql_audit_relpath": sa_p.relative_to(out_root).as_posix(),
        "sql_audit_sha256": sha256_file(sa_p),
        "sql_verdict": sql_audit["verdict"],
        "sql_q1_errors": len(sql_audit["q1_stats_errors"]),
        "sql_q2_count": sql_audit["q2_four_mac_edges_count"],
        "sql_q3_count": sql_audit["q3_triple_lmd_count"],
        "sql_lmd_count": sql_audit["lmd_multiset_count"],
        "require_four_mac": spec.require_four_mac,
        "require_triple_instances": list(spec.require_triple_instances)
        if spec.require_triple_instances
        else None,
        "require_empty_triple": spec.require_empty_triple,
        "ex5_512_relpath": ex5_rel,
        "stage2_preload": spec.stage2_preload,
        "require_pe_ab": bool(require_pe_ab and spec.is_ex5),
        "slots_summary": dinfo["slots"],
        "bookmark_count": len(run_bms),
      }
    )
    if idx_r % 15 == 0 or idx_r == len(roster):
      print(f"  derived {idx_r}/{len(roster)} ({spec.run_id}: {sql_audit['verdict']})", flush=True)

  # R29: If no real DUT capture has an adjacent gap==1 (t only LM / t+1 only MD) window,
  # emit an explicitly labeled controlled synthetic counterexample (NEVER forge a DUT observation
  # and NEVER substitute a 367-cycle-apart real window!).
  has_real_adj_lmd = any(b.get("family") == "LMD_STITCHED_ONLY" for b in all_bookmarks)
  if not has_real_adj_lmd:
    lmd_adj_doc = build_lmd_adjacent_cycle_counterexample(
      out_root, trace_processor_bin=tools_dir / "trace_processor_shell", real_dut_adjacent_gap1_count=0
    )
    lmd_adj_path = out_root / CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH
    all_bookmarks.append(
      {
        "bookmark": "LMD_STITCHED_ONLY",
        "family": "LMD_STITCHED_ONLY",
        "kind": "counterexample",
        "observation_kind": CONTROLLED_LMD_OBSERVATION_KIND,
        "is_dut_observation": False,
        "lm_edge": int(lmd_adj_doc["lm_edge"]),
        "md_edge": int(lmd_adj_doc["md_edge"]),
        "edge_gap": 1,
        "pattern": str(lmd_adj_doc["pattern"]),
        "case": "lmd_adjacent_controlled_counterexample",
        "mode": "t_only_LM_t_plus_1_only_MD",
        "run": "controlled_lmd_adjacent_t_lm_t1_md",
        "edge": None,
        "track": "VME 0 / L,M,D (Controlled Synthetic)",
        "owner": "ctx0_gen0",
        "instance": 0,
        "phase": "controlled_gap1_non_stitch",
        "chain": "block0+1+2",
        "pc": None,
        "tag": None,
        "summary": (
          "CONTROLLED SYNTHETIC COUNTEREXAMPLE (NOT DUT OBSERVATION): "
          f"cycle t={lmd_adj_doc['lm_edge']} only {{CU.L(block=2), CU.M(block=1)}}, "
          f"cycle t+1={lmd_adj_doc['md_edge']} only {{CU.M(block=1), CU.D(block=0)}} -> "
          "SQL Q3=0 (gap=0 control -> Q3=1). Real DUT corpus has 0 adjacent gap=1 windows."
        ),
        "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
        "compressed": None,
        "raw_line": 1,
        "line_index": 0,
        "raw_sha256": sha256_file(lmd_adj_path),
      }
    )

  # Add AT-02a backpressure counterexample bookmark
  at02a_hold_rel = "v4_25/architecture/at02a_v4_quota_and_deadlock_controls/wait_for_future_release.json"
  all_bookmarks.append(
    {
      "bookmark": "LAST_USE_RECEIPT_BACKPRESSURE_HOLD",
      "family": "LAST_USE_COUNTEREXAMPLE",
      "kind": "counterexample",
      "case": "at02a_v4_quota_and_deadlock_controls",
      "mode": "wait_for_future_release",
      "run": "at02a_v4_quota_and_deadlock_controls",
      "edge": None,
      "track": "Task ctx0 (W1/phase/retire)",
      "owner": "ctx0_gen0",
      "instance": None,
      "phase": "option_a_3cycle_hold",
      "chain": None,
      "pc": None,
      "tag": None,
      "summary": "3-cycle Option A MATRIX_LAST_USE receipt backpressure prevents premature peer admission",
      "raw_file": at02a_hold_rel,
      "compressed": None,
      "raw_line": 1,
      "line_index": 0,
      "raw_sha256": sha256_file(out_root / at02a_hold_rel),
    }
  )

  # 3. Write derived/bookmarks.json, derived/index.json, derived/README.md
  bm_path = derived_dir / "bookmarks.json"
  bm_doc = {
    "schema": "cn_cu_v4_bookmarks/v1",
    "bookmark_count": len(all_bookmarks),
    "bookmarks": all_bookmarks,
  }
  bm_path.write_text(json.dumps(bm_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  idx_path = derived_dir / "index.json"
  uce_run_count = sum(1 for r in run_records if r.get("has_uce_stream"))
  legacy_runs = sorted(str(r["id"]) for r in run_records if not r.get("has_uce_stream"))
  idx_doc = {
    "schema": "cn_cu_v4_derived_index/v1",
    "review_state": REQUIRED_REVIEW_STATE,
    "profile_selection_policy": (
      "All 20 formal example/slot_swap runs + 100% of V4-25 architecture/repair/generalization "
      "captures have derived Perfetto+trace+disasm+SQL; V4-26 profile families include canonical "
      "rep1 representatives per family/ablation/control (all 390 raw V4-26 pairs remain verified "
      "offline inside v4_26/)."
    ),
    "stream_partition": {
      "total_runs": len(run_records),
      "expected_total_runs": EXPECTED_ARCHIVE_RUN_COUNT,
      "uce_stream_runs": uce_run_count,
      "expected_uce_stream_runs": EXPECTED_UCE_RUN_COUNT,
      "legacy_no_uce_runs": legacy_runs,
      "expected_legacy_no_uce_runs": sorted(EXPECTED_LEGACY_RUN_IDS),
    },
    "run_count": len(run_records),
    "runs": run_records,
  }
  idx_path.write_text(json.dumps(idx_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  v25_rec = json.loads((out_root / "v4_25/receipt.json").read_text(encoding="utf-8"))
  v26_rec = json.loads((out_root / "v4_26/profile/receipt.json").read_text(encoding="utf-8"))
  v24_formal = json.loads((out_root / "formal/v4_24/audit.json").read_text(encoding="utf-8"))
  coi_tag = coi_subdir.removeprefix("coi_") if coi_subdir.startswith("coi_") else coi_subdir
  coi_reports: dict[str, Any] = {
    "_subdir": coi_subdir,
    "_label": f"builds_sync_{coi_tag} ({coi_subdir})",
    "v4_n1": json.loads(
      (out_root / f"formal/{coi_subdir}/v4_n1_coi_report.json").read_text(encoding="utf-8")
    ),
    "v4_n4": json.loads(
      (out_root / f"formal/{coi_subdir}/v4_n4_coi_report.json").read_text(encoding="utf-8")
    ),
    "v4_n1_mut": json.loads(
      (out_root / f"formal/{coi_subdir}/v4_n1_mutant_coi_report.json").read_text(encoding="utf-8")
    ),
  }
  readme_text = _render_derived_readme(
    out_root,
    run_records,
    all_bookmarks,
    ex5_ce,
    v25_rec,
    v26_rec,
    v24_formal,
    coi_reports,
    tar_name=tar_out.name,
    external_witness_name=external_witness_out.name,
  )
  readme_p = derived_dir / "README.md"
  readme_p.write_text(readme_text, encoding="utf-8")

  # 4. Build archive_manifest.json (covering EVERY file inside out_root except manifest & receipt)
  print("[V4-27] hashing all archive members into archive_manifest.json...", flush=True)
  manifest_files: dict[str, dict[str, Any]] = {}
  for dirpath, dirnames, filenames in os.walk(out_root, followlinks=False):
    dirnames.sort()
    filenames.sort()
    for fn in filenames:
      fp = Path(dirpath) / fn
      rel = fp.relative_to(out_root).as_posix()
      if rel in ("archive_manifest.json", "receipt.json"):
        continue
      manifest_files[rel] = {"bytes": fp.stat().st_size, "sha256": sha256_file(fp)}
  man_doc = {
    "schema": "cn_cu_v4_archive_manifest/v1",
    "card": "V4-27",
    "file_count": len(manifest_files),
    "files": manifest_files,
  }
  man_p = out_root / "archive_manifest.json"
  man_p.write_text(json.dumps(man_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  man_sha = sha256_file(man_p)

  # 5. Publish external 0o444 witness outside out_root
  if external_witness_out.exists():
    os.chmod(external_witness_out, 0o644)
  ext_wit = {
    "schema": "cn_cu_v4_archive_witness/v1",
    "card": "V4-27",
    "review_state": REQUIRED_REVIEW_STATE,
    "archive_manifest_sha256": man_sha,
    "v4_25_witness_relpath": f"witnesses/{v25_wname}",
    "v4_25_witness_sha256": sha256_file(out_root / f"witnesses/{v25_wname}"),
    "v4_25_receipt_sha256": sha256_file(out_root / "v4_25/receipt.json"),
    "v4_26_enrollment_relpath": f"witnesses/{v26_ename}",
    "v4_26_enrollment_sha256": sha256_file(out_root / f"witnesses/{v26_ename}"),
    "v4_26_witness_relpath": f"witnesses/{v26_wname}",
    "v4_26_witness_sha256": sha256_file(out_root / f"witnesses/{v26_wname}"),
    "v4_26_receipt_sha256": sha256_file(out_root / "v4_26/profile/receipt.json"),
    "derived_index_sha256": sha256_file(idx_path),
    "derived_bookmarks_sha256": sha256_file(bm_path),
    "derived_readme_sha256": sha256_file(readme_p),
  }
  external_witness_out.parent.mkdir(parents=True, exist_ok=True)
  external_witness_out.write_text(json.dumps(ext_wit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  os.chmod(external_witness_out, 0o444)
  ext_wit_sha = sha256_file(external_witness_out)

  # 6. Run full pure-offline verification to emit canonical receipt.json
  print("[V4-27] running full offline verification to emit receipt.json...", flush=True)
  receipt, rc = verify_derived_and_archive(
    out_root,
    external_witness_path=external_witness_out,
    external_witness_sha256=ext_wit_sha,
    trace_processor_bin=tools_dir / "trace_processor_shell",
    objdump_bin=tools_dir / "llvm-objdump",
    run_sub_verifiers=run_full_sub_verifiers,
    require_full_archive_sections=True,
  )
  rec_p = out_root / "receipt.json"
  rec_p.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  if rc != 0 or receipt["verdict"] != "PASS":
    raise RuntimeError(f"V4-27 build verification failed (rc={rc}): {receipt['errors'][:10]}")

  # 7. Create deterministic normalized tarball + external 0o444 .sha256
  print(f"[V4-27] packing normalized archive tarball {tar_out}...", flush=True)
  tar_sha = _create_normalized_tarball(out_root, tar_out)
  sha_file = Path(f"{tar_out}.sha256")
  if sha_file.exists():
    os.chmod(sha_file, 0o644)
  sha_file.write_text(f"{tar_sha}  {tar_out.name}\n", encoding="utf-8")
  os.chmod(sha_file, 0o444)

  return {
    "verdict": receipt["verdict"],
    "review_state": receipt["review_state"],
    "archive_root": str(out_root),
    "tar_path": str(tar_out),
    "tar_sha256": tar_sha,
    "external_witness_path": str(external_witness_out),
    "external_witness_sha256": ext_wit_sha,
    "receipt_sha256": sha256_file(rec_p),
    "manifest_sha256": man_sha,
    "manifest_files": len(manifest_files),
    "derived_runs": len(run_records),
    "bookmarks": len(all_bookmarks),
  }


def main(argv: Sequence[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description=__doc__)
  sub = ap.add_subparsers(dest="cmd", required=True)

  bp = sub.add_parser("build")
  bp.add_argument("--out-root", type=Path, required=True)
  bp.add_argument("--v4-25-src", type=Path, required=True)
  bp.add_argument("--v4-25-witness", type=Path, required=True)
  bp.add_argument("--v4-26-src", type=Path, required=True)
  bp.add_argument("--v4-26-enrollment", type=Path, required=True)
  bp.add_argument("--v4-26-witness", type=Path, required=True)
  bp.add_argument("--coi-dir", "--coi-r2-dir", dest="coi_r2_dir", type=Path, required=True)
  bp.add_argument("--coi-subdir", default="coi_r3")
  bp.add_argument("--no-require-pe-ab", action="store_true")
  bp.add_argument("--v4-24-dir", type=Path, required=True)
  bp.add_argument("--gates-src", type=Path, default=None)
  bp.add_argument("--live-rerun-src", type=Path, default=None)
  bp.add_argument("--w3-src", type=Path, default=None)
  bp.add_argument("--negative-gate-src", type=Path, default=None)
  bp.add_argument("--case-timeout-sec", type=float, default=120.0)
  bp.add_argument("--tar-out", type=Path, required=True)
  bp.add_argument("--external-witness-out", type=Path, required=True)
  bp.add_argument("--max-events-per-volume", type=int, default=DEFAULT_MAX_EVENTS_PER_VOLUME)

  vp = sub.add_parser("verify")
  vp.add_argument("--root", type=Path, required=True)
  vp.add_argument("--external-witness", type=Path, required=True)
  vp.add_argument("--witness-sha256", required=True)
  vp.add_argument("--trace-processor", type=Path, default=DEFAULT_TRACE_PROCESSOR_BIN)
  vp.add_argument("--objdump", type=Path, default=DEFAULT_OBJDUMP_BIN)
  vp.add_argument("--readonly", action="store_true")
  vp.add_argument("--compare-receipt", action="store_true")
  vp.add_argument("--skip-sub-verifiers", action="store_true")

  args = ap.parse_args(argv)
  if args.cmd == "build":
    summary = build_v4_27_archive(
      out_root=args.out_root,
      v4_25_src=args.v4_25_src,
      v4_25_witness=args.v4_25_witness,
      v4_26_src=args.v4_26_src,
      v4_26_enrollment=args.v4_26_enrollment,
      v4_26_witness=args.v4_26_witness,
      coi_r2_dir=args.coi_r2_dir,
      coi_subdir=args.coi_subdir,
      require_pe_ab=not args.no_require_pe_ab,
      v4_24_dir=args.v4_24_dir,
      gates_src=args.gates_src,
      live_rerun_src=args.live_rerun_src,
      w3_src=args.w3_src,
      negative_gate_src=args.negative_gate_src,
      case_timeout_sec=args.case_timeout_sec,
      tar_out=args.tar_out,
      external_witness_out=args.external_witness_out,
      max_events_per_volume=args.max_events_per_volume,
    )
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0

  if args.cmd == "verify":
    receipt, rc = verify_derived_and_archive(
      args.root,
      external_witness_path=args.external_witness,
      external_witness_sha256=args.witness_sha256,
      trace_processor_bin=args.trace_processor,
      objdump_bin=args.objdump,
      run_sub_verifiers=not args.skip_sub_verifiers,
      require_full_archive_sections=True,
      compare_receipt_path=(args.root / "receipt.json") if args.compare_receipt else None,
    )
    sys.stdout.write(
      json.dumps(
        {
          "verdict": receipt["verdict"],
          "exit_code": receipt["exit_code"],
          "review_state": receipt["review_state"],
          "manifest_counts": receipt["manifest_counts"],
          "derived_counts": receipt["derived_counts"],
          "sub_receipts": receipt["sub_receipts"],
          "errors": receipt["errors"][:10],
        },
        indent=2,
        sort_keys=True,
      )
      + "\n"
    )
    return rc
  return VERDICT_EXIT["input_error"]


if __name__ == "__main__":
  raise SystemExit(main())
