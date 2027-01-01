"""R29 & R23 shared derived-trace contracts, 108-run roster, cross-stream UCE/retire audit,
controlled adjacent-cycle LMD counterexample, and independent Ex5 40-bookmark gate.

Strictly adheres to Coral Nexus V4 boundaries:
- Never fabricates DUT observations (controlled adjacent-cycle LMD counterexample is explicitly
  tagged `CONTROLLED_SYNTHETIC_COUNTEREXAMPLE_NOT_DUT_OBSERVATION` with `is_dut_observation=False`).
- Reconstructs N=1 E2 accepts from actual `uce_issue.jsonl` and cross-checks N>=2 multi-way E2
  1-to-1 against `edges.jsonl` `frontend.e2` + `uce_issue.jsonl` `issue`.
- Reconciles all 11 cancel+reset+reuse captures' pre-reset Gen-1 retires from `uce_issue.jsonl`
  and verifies 1-to-1 post-reset parity against `retirements.jsonl` with zero duplication.
- Segregates the 107 UCE-bearing V4 captures from the 1 legacy non-fused control capture.
- Enforces the exact 108-run archive roster (zero missing, zero duplicates, zero extras) while
  preserving all stress, positive, negative, Ex5, ablation, cancel, and legacy contracts.
- Independently cross-checks all 40 Ex5 coordinate bookmarks against raw `edges.jsonl`,
  `stall_and_am.jsonl`, `uce_issue.jsonl`, and `w4_payload.jsonl` files.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import (
  UceReturnStreamVerifier,
  authenticate_uce_row_owner,
  build_owner_lookup,
)
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES

_RET_IDX = {name: i for i, name in enumerate(CN_RETIRE_WORD_NAMES)}
_RE_SINGLE_OWNER = re.compile(r"^ctx(\d+)_gen(\d+)$")
_FORBIDDEN_HOST_PREFIXES = ("/home/", "/Users/", "/tmp/", "file:///")

EXPECTED_ARCHIVE_RUN_COUNT = 108
EXPECTED_UCE_RUN_COUNT = 107
EXPECTED_LEGACY_RUN_IDS: frozenset[str] = frozenset({"profile/fused/A_nonfused/cold/rep1"})
EXPECTED_N1_RUN_COUNT = 13
EXPECTED_CANCEL_RUN_COUNT = 11
EXPECTED_EX5_RUN_IDS: tuple[str, ...] = (
  "cu_n4_matmul_add_matmul/ctx0",
  "cu_n4_matmul_add_matmul/ctx1",
  "cu_n4_matmul_add_matmul/dual",
  "cu_n4_matmul_add_matmul/slot_swap",
  "gen_ex5_stage2_local_preload_control/dual",
)
REQUIRED_EX5_COORDS: tuple[tuple[int, int], ...] = ((0, 0), (15, 31), (0, 15), (0, 16), (3, 19))
EXPECTED_EX5_BOOKMARK_COUNT = 40  # (1 + 1 + 2 + 2 + 2) owners * 5 coords = 40

CONTROLLED_LMD_OBSERVATION_KIND = "CONTROLLED_SYNTHETIC_COUNTEREXAMPLE_NOT_DUT_OBSERVATION"
REAL_DUT_LMD_OBSERVATION_KIND = "REAL_DUT_OBSERVATION"
CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH = "derived/lmd_adjacent_counterexample.json"
CONTROLLED_LMD_PERFETTO_RELPATH = "derived/counterexamples/lmd_adjacent_t_lm_t1_md.perfetto.json"


def _sha256_file(path: Path) -> str:
  h = hashlib.sha256()
  with path.open("rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
      h.update(chunk)
  return h.hexdigest()


def _parse_int(val: Any, default: int = 0) -> int:
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  s = str(val).strip()
  if not s:
    return default
  return int(s, 16) if s.startswith(("0x", "0X")) else int(s)


def _resolve_stream(base_dir: Path, filename: str) -> tuple[Path | None, str | None]:
  plain = base_dir / filename
  if plain.is_file():
    return plain, None
  gz = base_dir / f"{filename}.gz"
  if gz.is_file():
    return gz, "gzip"
  return None, None


def _iter_lines(path: Path) -> Iterator[tuple[int, str]]:
  if path.suffix == ".gz":
    with gzip.open(path, "rt", encoding="utf-8") as fh:
      for lineno, line in enumerate(fh, 1):
        s = line.rstrip("\r\n")
        if s:
          yield lineno, s
  else:
    with path.open("r", encoding="utf-8") as fh:
      for lineno, line in enumerate(fh, 1):
        s = line.rstrip("\r\n")
        if s:
          yield lineno, s


def _owner_pair(obj: Any) -> tuple[int, int] | None:
  if not isinstance(obj, Mapping):
    return None
  ctx = obj.get("ctx_slot")
  gen = obj.get("ctx_generation")
  if ctx is None or gen is None:
    return None
  return (int(ctx), _parse_int(gen))


def _owner_task_key(obj: Any) -> tuple[int, int, int, int, int, int] | None:
  if not isinstance(obj, Mapping):
    return None
  tk = obj.get("task_key")
  if not isinstance(tk, Mapping):
    return None
  return (
    _parse_int(obj.get("tile_id", 0)),
    _parse_int(tk.get("launch_generation", 0)),
    _parse_int(tk.get("root_launch_generation", 0)),
    _parse_int(tk.get("dispatch_ordinal", 0)),
    _parse_int(tk.get("task_id", 0)),
    _parse_int(tk.get("context_handle", 0)),
  )


# ---------------------------------------------------------------------------
# 1. Exact 108-Run Official Archive Roster & Non-Weakening Contracts (R29)
# ---------------------------------------------------------------------------
def _build_official_108_contracts() -> dict[str, dict[str, Any]]:
  """Authoritative 108-run contract registry (107 V4 UCE runs + 1 segregated legacy control)."""
  c: dict[str, dict[str, Any]] = {}

  def _add(
    run_id: str,
    *,
    group: str,
    raw_capture_relpath: str,
    contract_role: str = "positive",
    has_uce_stream: bool = True,
    is_legacy: bool = False,
    is_cancel: bool = False,
    expected_instances: int | None = None,
    require_four_mac: bool = False,
    require_triple_instances: tuple[int, ...] | None = None,
    require_empty_triple: bool = False,
    require_ex5: bool = False,
    stage2_preload: bool = False,
  ) -> None:
    assert run_id not in c, f"duplicate contract run_id {run_id!r}"
    c[run_id] = {
      "group": group,
      "raw_capture_relpath": raw_capture_relpath,
      "contract_role": contract_role,
      "has_uce_stream": has_uce_stream,
      "is_legacy": is_legacy,
      "is_cancel": is_cancel,
      "expected_instances": expected_instances,
      "require_four_mac": require_four_mac,
      "require_triple_instances": list(require_triple_instances)
      if require_triple_instances is not None
      else None,
      "require_empty_triple": require_empty_triple,
      "require_ex5": require_ex5,
      "stage2_preload": stage2_preload,
    }

  # A + B: 15 formal example runs + 5 slot_swap controls = 20 runs
  for ex in (
    "cu_n4_pow",
    "cu_n4_matmul",
    "cu_n4_matmul_kloop",
    "cu_n4_matmul_relu",
    "cu_n4_matmul_add_matmul",
  ):
    for mode in ("ctx0", "ctx1", "dual", "slot_swap"):
      _add(
        f"{ex}/{mode}",
        group="slot_swap_5" if mode == "slot_swap" else "formal_15",
        raw_capture_relpath=f"v4_25/runs/{ex}/{mode}",
        contract_role="positive",
        expected_instances=4,
        require_ex5=(ex == "cu_n4_matmul_add_matmul"),
      )

  # C1: FOUR_MAC (4 runs)
  for sub, req_fm, role in (
    ("default_2plus2", True, "positive"),
    ("slot_swap_2plus2", True, "positive"),
    ("reverse_submit_2plus2", True, "positive"),
    ("single_side_backpressure_2plus2", False, "stress_control"),
  ):
    _add(
      f"four_mac_n4_2plus2/{sub}",
      group="architecture",
      raw_capture_relpath=f"v4_25/architecture/four_mac_n4_2plus2/{sub}",
      contract_role=role,
      expected_instances=4,
      require_four_mac=req_fm,
    )

  # C2: Per-instance triple L/M/D across N=1..4 (4 runs)
  for name, insts in (
    ("triple_lmd_n1", (0,)),
    ("triple_lmd_n2_1plus1", (0, 1)),
    ("triple_lmd_n3_2plus1", (0, 1, 2)),
    ("triple_lmd_n4_2plus2", (0, 1, 2, 3)),
  ):
    _add(
      f"{name}/full_pool",
      group="architecture",
      raw_capture_relpath=f"v4_25/architecture/{name}/full_pool",
      contract_role="positive",
      expected_instances=len(insts),
      require_triple_instances=insts,
    )

  # C3: All 8 pipe_controls stress controls (4 N=1 + 4 N=4)
  for ctrl in (
    "ctrl_b_hold_c0_mac_n1",
    "ctrl_b_hold_c0_mac_n4",
    "ctrl_c_hold_c0_drain_n1",
    "ctrl_c_hold_c0_drain_n4",
    "ctrl_e_delay_write_y0_n1",
    "ctrl_e_delay_write_y0_n4",
    "ctrl_f_delay_write_final_y_n1",
    "ctrl_f_delay_write_final_y_n4",
  ):
    _add(
      f"pipe_controls/{ctrl}",
      group="repair",
      raw_capture_relpath=f"v4_25/architecture/pipe_controls/{ctrl}",
      contract_role="stress_control",
      expected_instances=1 if ctrl.endswith("_n1") else 4,
    )

  # C4: 4 P1-05 narrowed END scope legs (3 positive + 1 negative control)
  for leg, role in (
    ("baseline", "positive"),
    ("related_store_held", "negative_control"),
    ("disjoint_p_delayed", "positive"),
    ("peer_ctx1_move_delayed", "positive"),
  ):
    _add(
      f"repair_p1_05_narrowed_end_scope/{leg}",
      group="repair",
      raw_capture_relpath=f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{leg}",
      contract_role=role,
      expected_instances=4,
    )

  # C5: All 11 continuous cancel + 7-phase RESET + Gen2 reuse streams across N=1..4
  for cdir, n_inst, cps in (
    ("cancel_reset_reuse_n1", 1, ("mid_dma_load", "active_mac")),
    ("cancel_reset_reuse_n2", 2, ("drain_or_mid_rvv_tail", "during_memory_backpressure")),
    (
      "cancel_reset_reuse_n3",
      3,
      (
        "during_matrix_last_use_hold",
        "cross_line_split_preload",
        "preload_partial_write",
        "w6_backpressure",
      ),
    ),
    (
      "cancel_reset_reuse_n4_bilateral",
      4,
      ("ctx0_first_cancel", "ctx1_first_cancel", "bilateral_simultaneous_cancel_and_poison"),
    ),
  ):
    for cp in cps:
      _add(
        f"{cdir}/{cp}",
        group="architecture",
        raw_capture_relpath=f"v4_25/architecture/{cdir}/{cp}",
        contract_role="stress_control",
        is_cancel=True,
        expected_instances=n_inst,
      )

  # C6: 36 remaining repair, AT-01, AT-03, AT-06, and generalization captures
  extra_specs: tuple[tuple[str, str, str, str, int, bool, bool], ...] = (
    ("repair", "repair_p1_01_dynamic_order_and_select", "order_pq", "positive", 4, False, False),
    ("repair", "repair_p1_01_dynamic_order_and_select", "order_qp", "positive", 4, False, False),
    ("repair", "repair_p1_03_independent_first_group", "kloop_fg1", "positive", 4, False, False),
    ("repair", "repair_p1_04_n1_dual_am_no_selector", "n1_dual_am", "positive", 1, False, False),
    ("repair", "repair_p2_01_last_use_w1_reclaim", "n3_peer_wake", "positive", 3, False, False),
    ("repair", "repair_p2_01_last_use_w1_reclaim", "n3_whole_task", "negative_control", 3, False, False),
    ("repair", "repair_w4_cross_path_ordering", "ex5_raw_triad", "positive", 4, False, False),
    ("architecture", "at01_v4_single_ctx_multi_vme", "n1", "positive", 1, False, False),
    ("architecture", "at01_v4_single_ctx_multi_vme", "n2", "positive", 2, False, False),
    ("architecture", "at01_v4_single_ctx_multi_vme", "n3", "positive", 3, False, False),
    ("architecture", "at01_v4_single_ctx_multi_vme", "n4", "positive", 4, False, False),
    (
      "architecture",
      "at03_v4_custom_fusion_and_general_programs",
      "non_builtin_affine_inplace",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "at03_v4_custom_fusion_and_general_programs",
      "non_builtin_affine_inplace_n1",
      "positive",
      1,
      False,
      False,
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n2_at06a_tail_diffcfg",
      "positive",
      2,
      False,
      False,
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n2_at06b_same_owner_overlap",
      "positive",
      2,
      False,
      False,
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06a_tail_diffcfg",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06b_same_owner_overlap",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "at06_v4_original_rvv_functional_and_overlap",
      "n4_at06c_cross_ctx_fake_overlap",
      "negative_control",
      4,
      False,
      False,
    ),
    ("architecture", "gen_ex5_stage2_local_preload_control", "dual", "positive", 4, True, True),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "left_local_vrf",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "left_local_preload",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "dual_local_vrf",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "right_local_vrf",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "right_local_preload",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_matmul_rvv_left_and_right_vrf_preload",
      "dual_local_preload",
      "positive",
      4,
      False,
      False,
    ),
    ("architecture", "gen_chained_matmul_ab_c", "vrf_chain", "positive", 4, False, False),
    ("architecture", "gen_confluence_ab_plus_cd", "confluence", "positive", 4, False, False),
    ("architecture", "gen_matmul_rvv_matmul_alt_layout", "ctx0", "positive", 4, False, False),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex3_serial_vrf_ctrl",
      "negative_control",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_pure_matmul_ctrl",
      "negative_control",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_inplace_dual",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "non_builtin_affine_oop",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "non_square_8x16_concat",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_12x11x5",
      "positive",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_12x11x5_active_snan",
      "negative_control",
      4,
      False,
      False,
    ),
    (
      "architecture",
      "gen_non_square_two_axis_and_tail_12x11x5",
      "tail_16x16x5_221",
      "positive",
      4,
      False,
      False,
    ),
  )
  for grp, case_n, sub, role, n_inst, is_ex5, s2p in extra_specs:
    _add(
      f"{case_n}/{sub}",
      group=grp,
      raw_capture_relpath=f"v4_25/architecture/{case_n}/{sub}",
      contract_role=role,
      expected_instances=n_inst,
      require_ex5=is_ex5,
      stage2_preload=s2p,
    )

  # D: All 17 V4-26 profile representative runs (16 V4 UCE runs + 1 segregated legacy control)
  profile_specs: tuple[tuple[str, str, int, tuple[int, ...] | None, bool, bool, bool], ...] = (
    ("dense_steady/B_serial/cold/rep1", "profile", 1, None, False, True, False),
    ("dense_steady/N4_dual_interleaved/cold/rep1", "profile", 4, None, False, True, False),
    ("dense_steady/N4_dual_interleaved/warm/rep1", "profile", 4, None, False, True, False),
    ("dense_steady/N4_dual_2x_scale/cold/rep1", "profile", 4, None, False, True, False),
    ("ablation/serial/cold/rep1", "negative_control", 3, None, True, True, False),
    ("ablation/operand_double_only/cold/rep1", "negative_control", 3, None, True, True, False),
    ("ablation/am_double_only/cold/rep1", "negative_control", 3, None, True, True, False),
    ("ablation/both_double/cold/rep1", "positive", 3, (0,), False, True, False),
    ("control_mfe_prefetch/n1_serial/cold/rep1", "stress_control", 1, None, False, True, False),
    ("control_mfe_prefetch/n1_prefetched/cold/rep1", "stress_control", 1, None, False, True, False),
    ("control_w1_last_use/n3_whole_task/cold/rep1", "negative_control", 3, None, False, True, False),
    ("control_w1_last_use/n3_last_use/cold/rep1", "positive", 3, None, False, True, False),
    ("fused/A_nonfused/cold/rep1", "legacy_control", 1, None, False, False, True),
    ("fused/N4_fused/cold/rep1", "profile", 4, None, False, True, False),
    ("short_tail/N4_batch/cold/rep1", "profile", 4, None, False, True, False),
    ("rvv_steady/N4_dual/cold/rep1", "profile", 4, None, False, True, False),
    ("dual_contention/N4_dual/cold/rep1", "profile", 4, None, False, True, False),
  )
  for rel, role, n_inst, req_tr, req_empty, has_uce, is_leg in profile_specs:
    _add(
      f"profile/{rel}",
      group="profile",
      raw_capture_relpath=f"v4_26/profile/runs/{rel}",
      contract_role=role,
      has_uce_stream=has_uce,
      is_legacy=is_leg,
      expected_instances=n_inst,
      require_triple_instances=req_tr,
      require_empty_triple=req_empty,
    )

  # E: All 4 peak diagnosis representatives
  for pid, n_inst in (
    ("cu_c2_n3_vme2_tk2_peak_q", 3),
    ("cu_c2_n4_vme3_tk2_peak_q", 4),
    ("cu_c2_n4_vme0_tk2_peak_q", 4),
    ("cu_c2_n4_vme3_tk2_peak_p", 4),
  ):
    _add(
      f"peak/{pid}",
      group="peak",
      raw_capture_relpath=f"v4_26/profile/peak/{pid}",
      contract_role="peak",
      expected_instances=n_inst,
    )

  assert len(c) == EXPECTED_ARCHIVE_RUN_COUNT, f"expected 108 contracts, got {len(c)}"
  assert sum(1 for v in c.values() if v["has_uce_stream"]) == EXPECTED_UCE_RUN_COUNT
  assert {k for k, v in c.items() if v["is_legacy"]} == EXPECTED_LEGACY_RUN_IDS
  assert sum(1 for v in c.values() if v["is_cancel"]) == EXPECTED_CANCEL_RUN_COUNT
  assert sum(1 for v in c.values() if v["has_uce_stream"] and v["expected_instances"] == 1) == (
    EXPECTED_N1_RUN_COUNT
  )
  return c


OFFICIAL_ARCHIVE_RUN_CONTRACTS: dict[str, dict[str, Any]] = _build_official_108_contracts()


def validate_full_archive_run_roster(
  runs: Sequence[Any], *, index_doc: Mapping[str, Any] | None = None
) -> list[tuple[str, str]]:
  """R29: Strictly enforce the exact 108-item roster with zero extras, duplicates, or missing runs."""
  errs: list[tuple[str, str]] = []
  seen_ids: dict[str, Mapping[str, Any]] = {}
  dup_ids: list[str] = []
  extra_ids: list[str] = []

  for idx, r in enumerate(runs):
    if not isinstance(r, Mapping):
      errs.append(("FAIL", f"derived/index.json runs[{idx}] is not a mapping"))
      continue
    rid = str(r.get("id", ""))
    if not rid:
      errs.append(("FAIL", f"derived/index.json runs[{idx}] missing 'id'"))
      continue
    if rid in seen_ids:
      dup_ids.append(rid)
      continue
    seen_ids[rid] = r
    if rid not in OFFICIAL_ARCHIVE_RUN_CONTRACTS:
      extra_ids.append(rid)

  if dup_ids:
    errs.append(("FAIL", f"derived/index.json contains duplicate run IDs: {sorted(set(dup_ids))}"))
  if extra_ids:
    errs.append(("FAIL", f"derived/index.json contains unexpected extra run IDs: {sorted(extra_ids)}"))

  missing_ids = sorted(set(OFFICIAL_ARCHIVE_RUN_CONTRACTS) - set(seen_ids))
  if missing_ids:
    errs.append(
      (
        "FAIL",
        f"derived/index.json missing {len(missing_ids)} mandatory 108-roster run(s): {missing_ids[:10]}",
      )
    )
  if len(runs) != EXPECTED_ARCHIVE_RUN_COUNT:
    errs.append(
      ("FAIL", f"derived/index.json run_count {len(runs)} != exact required {EXPECTED_ARCHIVE_RUN_COUNT}")
    )

  # Enforce per-run stress / positive / negative / Ex5 / legacy contracts without weakening!
  for req_id, req_c in sorted(OFFICIAL_ARCHIVE_RUN_CONTRACTS.items()):
    r_ent = seen_ids.get(req_id)
    if r_ent is None:
      continue
    if str(r_ent.get("raw_capture_relpath", "")) != req_c["raw_capture_relpath"]:
      errs.append(
        (
          "FAIL",
          f"derived/index.json {req_id}: raw_capture_relpath "
          f"{r_ent.get('raw_capture_relpath')!r} != {req_c['raw_capture_relpath']!r}",
        )
      )
    if "group" in r_ent and str(r_ent.get("group")) != req_c["group"]:
      errs.append(
        ("FAIL", f"derived/index.json {req_id}: group {r_ent.get('group')!r} != {req_c['group']!r}")
      )
    if req_c["require_four_mac"] and not bool(r_ent.get("require_four_mac")):
      errs.append(("FAIL", f"derived/index.json weakened require_four_mac on {req_id}"))
    if req_c["require_triple_instances"] is not None:
      if list(r_ent.get("require_triple_instances") or ()) != list(req_c["require_triple_instances"]):
        errs.append(("FAIL", f"derived/index.json weakened require_triple_instances on {req_id}"))
    if req_c["require_empty_triple"] and not bool(r_ent.get("require_empty_triple")):
      errs.append(("FAIL", f"derived/index.json weakened require_empty_triple on {req_id}"))
    if req_c["require_ex5"] and not r_ent.get("ex5_512_relpath"):
      errs.append(("FAIL", f"derived/index.json missing mandatory ex5_512_relpath on {req_id}"))
    if req_c["stage2_preload"] and not bool(r_ent.get("stage2_preload")):
      errs.append(("FAIL", f"derived/index.json weakened stage2_preload on {req_id}"))
    if "has_uce_stream" in r_ent and bool(r_ent["has_uce_stream"]) != bool(req_c["has_uce_stream"]):
      errs.append(
        (
          "FAIL",
          f"derived/index.json {req_id}: has_uce_stream={r_ent['has_uce_stream']!r} "
          f"!= expected {req_c['has_uce_stream']!r}",
        )
      )
    if req_c["is_legacy"] and r_ent.get("profile_kind") not in (None, "legacy_cs1_nonfused"):
      errs.append(
        (
          "FAIL",
          f"derived/index.json {req_id}: legacy control misclassified as {r_ent.get('profile_kind')!r}",
        )
      )
    if (not req_c["is_legacy"]) and r_ent.get("profile_kind") == "legacy_cs1_nonfused":
      errs.append(("FAIL", f"derived/index.json {req_id}: V4 run illegally downgraded to legacy"))

  if index_doc is not None and "stream_partition" in index_doc:
    sp = index_doc["stream_partition"]
    if not isinstance(sp, Mapping):
      errs.append(("FAIL", "derived/index.json stream_partition is not a mapping"))
    else:
      if sp.get("total_runs") != EXPECTED_ARCHIVE_RUN_COUNT:
        errs.append(
          ("FAIL", f"derived/index.json stream_partition.total_runs != {EXPECTED_ARCHIVE_RUN_COUNT}")
        )
      if sp.get("uce_stream_runs") != EXPECTED_UCE_RUN_COUNT:
        errs.append(
          ("FAIL", f"derived/index.json stream_partition.uce_stream_runs != {EXPECTED_UCE_RUN_COUNT}")
        )
      leg_list = sp.get("legacy_no_uce_runs")
      if not isinstance(leg_list, list) or set(leg_list) != EXPECTED_LEGACY_RUN_IDS:
        errs.append(
          (
            "FAIL",
            f"derived/index.json stream_partition.legacy_no_uce_runs {leg_list!r} "
            f"!= {sorted(EXPECTED_LEGACY_RUN_IDS)!r}",
          )
        )
  return errs


# ---------------------------------------------------------------------------
# 2. R29 Cross-Stream UCE E2 & Pre-Reset / Post-Reset Retire Reconciler
# ---------------------------------------------------------------------------
def reconcile_uce_e2_and_retires(
  capture_dir: Path,
  *,
  instances: int,
  last_edge: int,
  has_v4_probes: bool,
  rel_prefix: str,
  owners: set[tuple[int, int]] | None = None,
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]] | None = None,
  require_uce_stream_for_v4: bool = True,
  slot_elf: Mapping[str, tuple[bytes, int]] | None = None,
  slot_by_owner: Mapping[tuple[int, int], str] | None = None,
) -> dict[str, Any]:
  """Independently cross-check `uce_issue.jsonl`, `edges.jsonl` (E2), and `retirements.jsonl`.

  Enforces full `UceReturnStreamVerifier` issue/E2/return/retire lockstep in the same single
  pass over `uce_issue.jsonl(.gz)` (including slot ELF verification when `slot_elf` is supplied).
  Returns grounded, provenance-tagged E2 & retire lists without fabricating missing fields or
  duplicating new-generation retires on cancel+reset+reuse captures.
  Raises `ValueError` prefixed with `INCOMPLETE:` or `FAIL:` on stream mismatch.
  """
  passive = capture_dir / "passive"
  probe_dir = passive / "probe"
  man_p = passive / "manifest.json"
  svc_p = passive / "services.json"
  win_p = passive / "window.json"

  man_obj = json.loads(man_p.read_text(encoding="utf-8")) if man_p.is_file() else {}
  svc_obj = json.loads(svc_p.read_text(encoding="utf-8")) if svc_p.is_file() else {}
  win_obj = json.loads(win_p.read_text(encoding="utf-8")) if win_p.is_file() else {}
  is_cancel_run = isinstance(man_obj.get("cancel_point"), str)

  known_owners: set[tuple[int, int]] = set(owners or ())
  owner_admissions: dict[tuple[int, int], Mapping[str, Any]] = {}
  admitted_tk_by_owner: dict[tuple[int, int], tuple[int, int, int, int, int, int]] = {}
  for src in (man_obj, win_obj):
    for adm in src.get("admissions") or ():
      if not isinstance(adm, Mapping):
        continue
      ow_d = adm.get("owner")
      pair = _owner_pair(ow_d)
      if pair is not None:
        known_owners.add(pair)
        owner_admissions.setdefault(pair, adm)
        tk = _owner_task_key(ow_d)
        if tk is not None:
          admitted_tk_by_owner[pair] = tk

  gen1_owners: set[tuple[int, int]] = set()
  gen2_owners: set[tuple[int, int]] = set()
  for k, target_set in (("gen1_owners", gen1_owners), ("gen2_owners", gen2_owners)):
    gmap = svc_obj.get(k)
    g_items = gmap.values() if isinstance(gmap, Mapping) else (gmap if isinstance(gmap, list) else ())
    for gv in g_items:
      pair = _owner_pair(gv)
      if pair is not None:
        known_owners.add(pair)
        target_set.add(pair)

  lo32_to_full: dict[tuple[int, int], tuple[int, int]] = {}
  for c, g in sorted(known_owners):
    k32 = (c, g & 0xFFFFFFFF)
    if k32 in lo32_to_full and lo32_to_full[k32] != (c, g):
      raise ValueError(f"FAIL: ambiguous 32-bit ctx_generation alias on ctx {c}")
    lo32_to_full[k32] = (c, g)

  uce_p, uce_comp = _resolve_stream(probe_dir, "uce_issue.jsonl") if probe_dir.is_dir() else (None, None)
  edges_p, _edges_comp = _resolve_stream(passive, "edges.jsonl")
  ret_p, _ret_comp = _resolve_stream(passive, "retirements.jsonl")

  uce_rel = f"{rel_prefix}/{uce_p.relative_to(capture_dir).as_posix()}" if uce_p is not None else None
  edges_rel = f"{rel_prefix}/{edges_p.relative_to(capture_dir).as_posix()}" if edges_p is not None else None
  ret_rel = f"{rel_prefix}/{ret_p.relative_to(capture_dir).as_posix()}" if ret_p is not None else None

  # Legacy non-fused control: explicitly segregated (no UCE probe stream)
  if not has_v4_probes:
    if uce_p is not None:
      raise ValueError(f"FAIL: legacy non-V4 capture unexpectedly carries uce_issue stream: {uce_rel}")
    legacy_rets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if ret_p is not None:
      i_c = _RET_IDX["ctx_slot"]
      i_g = _RET_IDX["ctx_generation"]
      i_s = _RET_IDX["op_seq"]
      i_p = _RET_IDX["pc"]
      i_w = _RET_IDX["instruction"]
      for ln, raw in _iter_lines(ret_p):
        o = json.loads(raw)
        ws = o.get("words")
        if not isinstance(ws, list) or len(ws) < 6:
          continue
        e = int(o["edge_ordinal"])
        if e < 1 or (last_edge > 0 and e > last_edge):
          continue
        c = int(ws[i_c])
        g32 = int(ws[i_g])
        full_ow = lo32_to_full.get((c, g32), (c, g32))
        legacy_rets[c].append(
          {
            "edge": e,
            "ctx": c,
            "gen": full_ow[1],
            "op_seq": int(ws[i_s]),
            "pc_hex": hex(int(ws[i_p])),
            "word_hex": hex(int(ws[i_w])),
            "raw_line": ln,
            "raw_file": ret_rel,
            "source": "retirements.jsonl_legacy",
            "generation_phase": "legacy_nonfused",
          }
        )
    ret_total = sum(len(v) for v in legacy_rets.values())
    return {
      "has_uce_stream": False,
      "stream_class": "legacy_nonfused_no_uce_stream",
      "is_cancel_run": False,
      "uce_issues_by_ctx": {},
      "uce_returns_by_ctx": {},
      "uce_stall_spans_by_ctx": {},
      "e2_events": [],
      "retires_by_ctx": dict(legacy_rets),
      "counts": {
        "uce_issue": 0,
        "uce_return": 0,
        "uce_e2_from_side_n1": 0,
        "uce_e2_cross_checked_multi": 0,
        "uce_e2_total": 0,
        "retire_pre_reset": 0,
        "retire_post_reset": 0,
        "retire_main": ret_total,
        "retire_total": ret_total,
        "cancelled_unretired_ops": 0,
        "uce_stall_l0": 0,
      },
      "uce_meta": {"relpath": None, "compressed": None},
    }

  if uce_p is None:
    if require_uce_stream_for_v4:
      raise ValueError(f"INCOMPLETE: V4 capture missing required probe/uce_issue.jsonl in {probe_dir}")
    # Fallback disabled for V4 captures when require_uce_stream_for_v4=True (default)
    raise ValueError(f"INCOMPLETE: missing uce_issue.jsonl in {probe_dir}")

  # 1. Stream uce_issue.jsonl: issue, return, e2_accept, retire, stall(lane==0)
  #    with full single-pass UceReturnStreamVerifier semantic & ELF verification (R05).
  if not owner_admissions:
    raise ValueError(
      f"INCOMPLETE: V4 capture {capture_dir} missing manifest/window admissions for UCE return verification"
    )
  cancelled_owners: dict[tuple[int, int], tuple[int, int]] = {}
  if is_cancel_run:
    anchors = svc_obj.get("cancel_reuse_anchors")
    if not isinstance(anchors, Mapping) or "cancel_wire" not in anchors or "gen1_settle" not in anchors:
      raise ValueError(f"INCOMPLETE: cancel capture {capture_dir} missing cancel_reuse_anchors")
    c_wire = int(anchors["cancel_wire"])
    g1_settle = int(anchors["gen1_settle"])
    raw_g1 = svc_obj.get("gen1_owners")
    g1_items = (
      raw_g1.values() if isinstance(raw_g1, Mapping) else (raw_g1 if isinstance(raw_g1, list) else ())
    )
    for g1_o in g1_items:
      g1_pair = _owner_pair(g1_o)
      if g1_pair is not None:
        g1_le = int(g1_o["last_edge"]) if isinstance(g1_o, Mapping) and "last_edge" in g1_o else g1_settle
        cancelled_owners[g1_pair] = (c_wire, max(g1_settle, g1_le))

  try:
    ret_lo32, ret_lo16, ret_expected_tk = build_owner_lookup(owner_admissions)
  except CaptureError as exc:
    raise ValueError(f"{exc.verdict}: {uce_rel}: {exc}") from exc

  return_verifier = UceReturnStreamVerifier(
    instances=instances,
    owners=owner_admissions,
    slot_by_owner=slot_by_owner,
    slot_elf=slot_elf,
    cancelled_owners=cancelled_owners if is_cancel_run else None,
  )

  uce_issues_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  uce_returns_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  uce_stall_l0_raw: dict[int, list[tuple[int, int, str, int]]] = defaultdict(list)
  # Map (ctx, full_gen, op_seq) -> (issue_edge, pc_int, word_int, raw_line)
  issued_by_key: dict[tuple[int, int, int], tuple[int, int, int, int]] = {}
  uce_e2_rows: list[dict[str, Any]] = []
  uce_ret_rows: list[dict[str, Any]] = []
  seen_ret_keys: set[tuple[int, int, int]] = set()

  for ln, raw in _iter_lines(uce_p):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or obj.get("trailer") is True or obj.get("complete") is True:
      continue
    st = str(obj.get("stage", ""))
    if st not in ("issue", "return", "stall", "e2_accept", "retire"):
      continue
    if "edge" not in obj:
      continue
    e = int(obj["edge"])
    if e < 1 or (last_edge > 0 and e > last_edge):
      continue
    ow_obj = obj.get("owner")
    ow = _owner_pair(ow_obj)
    if ow is None:
      raise ValueError(f"FAIL: {uce_rel}:{ln}: stage={st!r} missing owner")
    if admitted_tk_by_owner:
      got_tk = _owner_task_key(ow_obj)
      if got_tk is not None:
        exp_tk = admitted_tk_by_owner.get(ow)
        if exp_tk is not None and got_tk != exp_tk:
          raise ValueError(
            f"FAIL: {uce_rel}:{ln}: stage={st!r} owner {ow} task_key {got_tk} != admitted {exp_tk}"
          )
    try:
      auth_ow, auth_err = authenticate_uce_row_owner(
        obj,
        owners=owner_admissions,
        owners_lo32=ret_lo32,
        owners_lo16=ret_lo16,
        expected_tk=ret_expected_tk,
      )
      if auth_err is not None:
        return_verifier._err(f"{uce_rel}:{ln}: {auth_err}")
      elif auth_ow is not None:
        return_verifier.observe_uce_row(obj, auth_ow)
    except CaptureError as exc:
      raise ValueError(f"{exc.verdict}: {uce_rel}:{ln}: {exc}") from exc
    except KeyError as exc:
      raise ValueError(f"FAIL: {uce_rel}:{ln}: missing required UCE field {exc}") from exc

    op_seq = int(obj.get("op_seq", 0))
    if st == "issue":
      pc_i = _parse_int(obj.get("pc"))
      w_i = _parse_int(obj.get("insn_word"))
      k_iss = (ow[0], ow[1], op_seq)
      if k_iss in issued_by_key:
        raise ValueError(f"FAIL: {uce_rel}:{ln}: duplicate uce_issue op_seq={op_seq} for owner {ow}")
      issued_by_key[k_iss] = (e, pc_i, w_i, ln)
      uce_issues_by_ctx[ow[0]].append(
        {
          "edge": e,
          "ctx": ow[0],
          "gen": ow[1],
          "op_seq": op_seq,
          "pc_hex": hex(pc_i),
          "word_hex": hex(w_i),
          "raw_line": ln,
        }
      )
    elif st == "return":
      uce_returns_by_ctx[ow[0]].append(
        {
          "edge": e,
          "ctx": ow[0],
          "gen": ow[1],
          "op_seq": op_seq,
          "parent_tag": str(obj.get("parent_tag") or ""),
          "return_source": str(obj.get("return_source") or ""),
          "raw_line": ln,
        }
      )
    elif st == "stall":
      if int(obj.get("lane", -1)) == 0:
        uce_stall_l0_raw[ow[0]].append((e, ow[1], str(obj.get("pc", "0x0")), op_seq))
    elif st == "e2_accept":
      pc_i = _parse_int(obj.get("pc"))
      tag_i = _parse_int(obj.get("parent_tag"), -1)
      if tag_i < 0:
        raise ValueError(f"FAIL: {uce_rel}:{ln}: e2_accept missing parent_tag")
      uce_e2_rows.append(
        {
          "edge": e,
          "owner": ow,
          "ctx_slot": ow[0],
          "op_seq": op_seq,
          "pc": pc_i,
          "tag": tag_i,
          "lane": int(obj.get("lane", 0)),
          "uce_raw_line": ln,
        }
      )
    elif st == "retire":
      pc_i = _parse_int(obj.get("pc"))
      w_i = _parse_int(obj.get("insn_word"))
      k_ret = (ow[0], ow[1], op_seq)
      if k_ret in seen_ret_keys:
        raise ValueError(f"FAIL: {uce_rel}:{ln}: duplicate uce_issue retire op_seq={op_seq} for owner {ow}")
      seen_ret_keys.add(k_ret)
      uce_ret_rows.append(
        {
          "edge": e,
          "owner": ow,
          "ctx": ow[0],
          "gen": ow[1],
          "op_seq": op_seq,
          "pc": pc_i,
          "word": w_i,
          "uce_raw_line": ln,
        }
      )

  return_verifier.finalize_uce()
  if return_verifier.first_error is not None:
    raise ValueError(f"FAIL: {uce_rel}: {return_verifier.first_error}")

  # Cross-check every uce_issue e2_accept & retire against uce_issue issue on (owner, op_seq, pc[, word])
  for er in uce_e2_rows:
    k_e2 = (er["owner"][0], er["owner"][1], int(er["op_seq"]))
    iss = issued_by_key.get(k_e2)
    if iss is None:
      raise ValueError(
        f"FAIL: {uce_rel}:{er['uce_raw_line']}: e2_accept owner={er['owner']} op_seq={er['op_seq']} "
        f"tag={hex(er['tag'])} has no matching uce_issue.issue"
      )
    if iss[1] != er["pc"] or er["edge"] < iss[0]:
      raise ValueError(
        f"FAIL: {uce_rel}:{er['uce_raw_line']}: e2_accept (edge={er['edge']}, pc={hex(er['pc'])}) "
        f"disagrees with issue (edge={iss[0]}, pc={hex(iss[1])}) "
        f"for owner={er['owner']} op_seq={er['op_seq']}"
      )
    er["word_hex"] = hex(iss[2])
    er["issue_raw_line"] = iss[3]

  for rr in uce_ret_rows:
    k_rr = (rr["owner"][0], rr["owner"][1], int(rr["op_seq"]))
    iss = issued_by_key.get(k_rr)
    if iss is None:
      raise ValueError(
        f"FAIL: {uce_rel}:{rr['uce_raw_line']}: uce_issue retire owner={rr['owner']} op_seq={rr['op_seq']} "
        "has no matching uce_issue.issue"
      )
    if iss[1] != rr["pc"] or iss[2] != rr["word"] or rr["edge"] < iss[0]:
      raise ValueError(
        f"FAIL: {uce_rel}:{rr['uce_raw_line']}: uce_issue retire "
        f"(edge={rr['edge']}, pc={hex(rr['pc'])}, word={hex(rr['word'])}) "
        f"disagrees with issue (edge={iss[0]}, pc={hex(iss[1])}, word={hex(iss[2])})"
      )

  # Coalesce lane==0 UCE stalls
  uce_stall_spans_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  for ctx_i, srows in uce_stall_l0_raw.items():
    srows.sort(key=lambda x: (x[0], x[1], x[3]))
    dedup: list[tuple[int, int, str, int]] = []
    for item in srows:
      if not dedup or dedup[-1][0] != item[0]:
        dedup.append(item)
    cur_s0, cur_gen, cur_pc, cur_seq = dedup[0]
    cur_s1 = cur_s0
    for e_i, g_i, pc_i_s, seq_i in dedup[1:]:
      if g_i == cur_gen and pc_i_s == cur_pc and e_i == cur_s1 + 1:
        cur_s1 = e_i
      else:
        uce_stall_spans_by_ctx[ctx_i].append(
          {
            "start": cur_s0,
            "end": cur_s1,
            "ctx": ctx_i,
            "gen": cur_gen,
            "pc_hex": cur_pc,
            "op_seq": cur_seq,
          }
        )
        cur_s0, cur_s1, cur_gen, cur_pc, cur_seq = e_i, e_i, g_i, pc_i_s, seq_i
    uce_stall_spans_by_ctx[ctx_i].append(
      {"start": cur_s0, "end": cur_s1, "ctx": ctx_i, "gen": cur_gen, "pc_hex": cur_pc, "op_seq": cur_seq}
    )

  # 2. Stream edges.jsonl `frontend.e2` and cross-check against uce_issue `e2_accept`
  edges_e2_by_key: dict[tuple[int, int, int, int], list[dict[str, Any]]] = defaultdict(list)
  edges_e2_total = 0
  if edges_p is not None:
    for ln, raw in _iter_lines(edges_p):
      if ln == 1 or '"frontend"' not in raw:
        continue
      obj = json.loads(raw)
      if obj.get("event") == "end" or obj.get("instance") != 0:
        continue
      e = int(obj["edge"])
      if e < 1 or (last_edge > 0 and e > last_edge):
        continue
      for fe in obj.get("frontend") or ():
        if fe.get("stage") == "e2":
          f_ctx = int(fe["ctx_slot"])
          f_pc = int(fe.get("pc", 0))
          f_tag = int(fe["tag"])
          edges_e2_by_key[(e, f_ctx, f_pc, f_tag)].append(
            {
              "edge": e,
              "ctx_slot": f_ctx,
              "pc": f_pc,
              "tag": f_tag,
              "operation": int(fe.get("operation", -1)),
              "instance_mask": int(fe.get("instance_mask", 0)),
              "am_bank": int(fe.get("am_bank", 0)),
              "edges_raw_line": ln,
            }
          )
          edges_e2_total += 1

  e2_events: list[dict[str, Any]] = []
  e2_from_side_n1 = 0
  e2_cross_checked_multi = 0

  if instances == 1 and edges_e2_total == 0:
    # R29 N=1 gap closure: reconstruct all N=1 E2 accepts directly from uce_issue.jsonl with provenance!
    for er in uce_e2_rows:
      e2_events.append(
        {
          "edge": er["edge"],
          "ctx_slot": er["ctx_slot"],
          "owner": er["owner"],
          "op_seq": er["op_seq"],
          "pc": er["pc"],
          "word_hex": er["word_hex"],
          "tag": er["tag"],
          "lane": er["lane"],
          "operation": None,
          "instance_mask": None,
          "am_bank": None,
          "source": "uce_issue.e2_accept",
          "raw_file": uce_rel,
          "raw_line": er["uce_raw_line"],
          "uce_raw_line": er["uce_raw_line"],
          "edges_raw_line": None,
        }
      )
      e2_from_side_n1 += 1
  else:
    # Multi-way (or N=1 unexpectedly carrying frontend.e2): STRICT 1-to-1 cross-stream parity!
    if instances > 1 and uce_e2_rows and edges_e2_total == 0:
      raise ValueError(
        f"FAIL: multi-way (N={instances}) capture has {len(uce_e2_rows)} uce_issue e2_accept rows "
        f"but 0 edges.jsonl frontend.e2 rows"
      )
    for er in uce_e2_rows:
      ek = (er["edge"], er["ctx_slot"], er["pc"], er["tag"])
      bucket = edges_e2_by_key.get(ek)
      if not bucket:
        raise ValueError(
          f"FAIL: E2 cross-stream mismatch: uce_issue {uce_rel}:{er['uce_raw_line']} "
          f"(owner={er['owner']}, edge={er['edge']}, op_seq={er['op_seq']}, pc={hex(er['pc'])}, "
          f"tag={hex(er['tag'])}) missing from edges.jsonl frontend.e2"
        )
      fe = bucket.pop(0)
      if not bucket:
        edges_e2_by_key.pop(ek, None)
      e2_events.append(
        {
          "edge": er["edge"],
          "ctx_slot": er["ctx_slot"],
          "owner": er["owner"],
          "op_seq": er["op_seq"],
          "pc": er["pc"],
          "word_hex": er["word_hex"],
          "tag": er["tag"],
          "lane": er["lane"],
          "operation": fe["operation"],
          "instance_mask": fe["instance_mask"],
          "am_bank": fe["am_bank"],
          "source": "edges.frontend.e2+uce_issue.e2_accept",
          "raw_file": edges_rel,
          "raw_line": fe["edges_raw_line"],
          "uce_raw_line": er["uce_raw_line"],
          "edges_raw_line": fe["edges_raw_line"],
        }
      )
      e2_cross_checked_multi += 1
    if edges_e2_by_key:
      sample_k, sample_rows = next(iter(edges_e2_by_key.items()))
      raise ValueError(
        f"FAIL: E2 cross-stream mismatch: edges.jsonl:{sample_rows[0]['edges_raw_line']} "
        f"frontend.e2 {sample_k} missing from uce_issue.jsonl e2_accept "
        f"({sum(len(v) for v in edges_e2_by_key.values())} unmatched)"
      )

  # 3. Stream retirements.jsonl and cross-check against uce_issue `retire`
  # Key: (ctx_slot, gen_lo32, edge, op_seq, pc, word) -> list of 1-based line numbers in retirements.jsonl
  main_ret_by_key: dict[tuple[int, int, int, int, int, int], list[int]] = defaultdict(list)
  main_ret_total = 0
  if ret_p is not None:
    i_c = _RET_IDX["ctx_slot"]
    i_g = _RET_IDX["ctx_generation"]
    i_s = _RET_IDX["op_seq"]
    i_p = _RET_IDX["pc"]
    i_w = _RET_IDX["instruction"]
    for ln, raw in _iter_lines(ret_p):
      o = json.loads(raw)
      ws = o.get("words")
      if not isinstance(ws, list) or len(ws) < 6:
        continue
      e = int(o["edge_ordinal"])
      if e < 1 or (last_edge > 0 and e > last_edge):
        continue
      rk = (int(ws[i_c]), int(ws[i_g]), e, int(ws[i_s]), int(ws[i_p]), int(ws[i_w]))
      main_ret_by_key[rk].append(ln)
      main_ret_total += 1

  retires_by_ctx: dict[int, list[dict[str, Any]]] = defaultdict(list)
  retire_pre_reset = 0
  retire_post_reset = 0

  if is_cancel_run:
    we = svc_obj.get("window_edges") if isinstance(svc_obj, Mapping) else None
    if not isinstance(we, Mapping) or "gen2_start" not in we:
      raise ValueError(
        f"INCOMPLETE: cancel capture {capture_dir} missing services.json window_edges.gen2_start"
      )
    gen2_start = int(we["gen2_start"])
    reset_start = int(we.get("reset_start", gen2_start))
    # Verify retirements.jsonl contains ZERO pre-reset rows (all rows must be post-reset Gen2)
    pre_in_main = [k for k in main_ret_by_key if k[2] < gen2_start]
    if pre_in_main:
      raise ValueError(
        f"FAIL: cancel capture retirements.jsonl unexpectedly contains pre-reset row {pre_in_main[0]} "
        f"(edge < gen2_start={gen2_start})"
      )
    for rr in uce_ret_rows:
      c = rr["ctx"]
      g = rr["gen"]
      rk = (c, g & 0xFFFFFFFF, rr["edge"], rr["op_seq"], rr["pc"], rr["word"])
      if rr["edge"] < gen2_start:
        # Pre-reset Gen-1 retirement: grounded in uce_issue.jsonl (not in retirements.jsonl!)
        if gen1_owners and rr["owner"] not in gen1_owners:
          raise ValueError(
            f"FAIL: {uce_rel}:{rr['uce_raw_line']}: pre-reset retire owner {rr['owner']} "
            f"not in services.json gen1_owners={sorted(gen1_owners)}"
          )
        if rr["edge"] > reset_start and rr["edge"] >= gen2_start:
          raise ValueError(f"FAIL: {uce_rel}:{rr['uce_raw_line']}: pre-reset edge ordering violation")
        retires_by_ctx[c].append(
          {
            "edge": rr["edge"],
            "ctx": c,
            "gen": g,
            "op_seq": rr["op_seq"],
            "pc_hex": hex(rr["pc"]),
            "word_hex": hex(rr["word"]),
            "raw_file": uce_rel,
            "raw_line": rr["uce_raw_line"],
            "uce_raw_line": rr["uce_raw_line"],
            "source": "uce_issue.retire_pre_reset",
            "generation_phase": "pre_reset_gen1",
          }
        )
        retire_pre_reset += 1
      else:
        # Post-reset Gen-2 retirement: MUST match retirements.jsonl 1-to-1 and emit ONCE (no duplication!)
        if gen2_owners and rr["owner"] not in gen2_owners:
          raise ValueError(
            f"FAIL: {uce_rel}:{rr['uce_raw_line']}: post-reset retire owner {rr['owner']} "
            f"not in services.json gen2_owners={sorted(gen2_owners)}"
          )
        bucket_r = main_ret_by_key.get(rk)
        if not bucket_r:
          raise ValueError(
            f"FAIL: cancel post-reset retire mismatch: {uce_rel}:{rr['uce_raw_line']} "
            f"(owner={rr['owner']}, edge={rr['edge']}, op_seq={rr['op_seq']}, pc={hex(rr['pc'])}, "
            f"word={hex(rr['word'])}) missing from retirements.jsonl"
          )
        main_ln = bucket_r.pop(0)
        if not bucket_r:
          main_ret_by_key.pop(rk, None)
        retires_by_ctx[c].append(
          {
            "edge": rr["edge"],
            "ctx": c,
            "gen": g,
            "op_seq": rr["op_seq"],
            "pc_hex": hex(rr["pc"]),
            "word_hex": hex(rr["word"]),
            "raw_file": ret_rel,
            "raw_line": main_ln,
            "uce_raw_line": rr["uce_raw_line"],
            "source": "retirements.jsonl+uce_issue.retire_post_reset",
            "generation_phase": "post_reset_gen2",
          }
        )
        retire_post_reset += 1
    if main_ret_by_key:
      sample_rk = next(iter(main_ret_by_key))
      raise ValueError(
        f"FAIL: cancel retirements.jsonl contains post-reset row {sample_rk} missing from uce_issue.jsonl "
        f"({sum(len(v) for v in main_ret_by_key.values())} unmatched)"
      )
  else:
    # Non-cancel V4 capture: exact 1-to-1 parity between uce_issue.retire and retirements.jsonl!
    if ret_p is None and uce_ret_rows:
      raise ValueError(
        f"INCOMPLETE: V4 capture missing retirements.jsonl to cross-check {len(uce_ret_rows)} uce retires"
      )
    for rr in uce_ret_rows:
      c = rr["ctx"]
      g = rr["gen"]
      rk = (c, g & 0xFFFFFFFF, rr["edge"], rr["op_seq"], rr["pc"], rr["word"])
      bucket_r = main_ret_by_key.get(rk)
      if not bucket_r:
        raise ValueError(
          f"FAIL: retire cross-stream mismatch: {uce_rel}:{rr['uce_raw_line']} "
          f"(owner={rr['owner']}, edge={rr['edge']}, op_seq={rr['op_seq']}, pc={hex(rr['pc'])}, "
          f"word={hex(rr['word'])}) missing from retirements.jsonl"
        )
      main_ln = bucket_r.pop(0)
      if not bucket_r:
        main_ret_by_key.pop(rk, None)
      retires_by_ctx[c].append(
        {
          "edge": rr["edge"],
          "ctx": c,
          "gen": g,
          "op_seq": rr["op_seq"],
          "pc_hex": hex(rr["pc"]),
          "word_hex": hex(rr["word"]),
          "raw_file": ret_rel,
          "raw_line": main_ln,
          "uce_raw_line": rr["uce_raw_line"],
          "source": "retirements.jsonl+uce_issue.retire",
          "generation_phase": "single_gen",
        }
      )
    if main_ret_by_key:
      sample_rk = next(iter(main_ret_by_key))
      raise ValueError(
        f"FAIL: retirements.jsonl contains row {sample_rk} missing from uce_issue.jsonl "
        f"({sum(len(v) for v in main_ret_by_key.values())} unmatched)"
      )

  # Ensure deterministic ordering per context
  for c in retires_by_ctx:
    retires_by_ctx[c].sort(key=lambda x: (int(x["edge"]), int(x["gen"]), int(x["op_seq"])))

  # Issued-but-unretired ops are the ONLY genuinely cancelled ops (must be 0 on non-cancel runs)
  cancelled_unretired = len(issued_by_key) - len(seen_ret_keys)
  if (not is_cancel_run) and cancelled_unretired != 0:
    raise ValueError(
      f"FAIL: non-cancel V4 capture has {cancelled_unretired} issued-but-unretired UCE ops "
      f"(issued={len(issued_by_key)}, retired={len(seen_ret_keys)})"
    )
  if cancelled_unretired < 0:
    raise ValueError(f"FAIL: more retired ops ({len(seen_ret_keys)}) than issued ({len(issued_by_key)})")

  ret_total = sum(len(v) for v in retires_by_ctx.values())
  stall_l0_total = sum(len(v) for v in uce_stall_spans_by_ctx.values())
  return {
    "has_uce_stream": True,
    "stream_class": "v4_uce_n1_side_e2"
    if (instances == 1 and edges_e2_total == 0)
    else "v4_uce_cross_checked",
    "is_cancel_run": is_cancel_run,
    "uce_issues_by_ctx": dict(uce_issues_by_ctx),
    "uce_returns_by_ctx": dict(uce_returns_by_ctx),
    "uce_stall_spans_by_ctx": dict(uce_stall_spans_by_ctx),
    "e2_events": e2_events,
    "retires_by_ctx": dict(retires_by_ctx),
    "counts": {
      "uce_issue": len(issued_by_key),
      "uce_return": sum(len(v) for v in uce_returns_by_ctx.values()),
      "uce_e2_from_side_n1": e2_from_side_n1,
      "uce_e2_cross_checked_multi": e2_cross_checked_multi,
      "uce_e2_total": len(e2_events),
      "retire_pre_reset": retire_pre_reset,
      "retire_post_reset": retire_post_reset,
      "retire_main": main_ret_total,
      "retire_total": ret_total,
      "cancelled_unretired_ops": cancelled_unretired,
      "uce_stall_l0": stall_l0_total,
    },
    "uce_meta": {"relpath": uce_rel, "compressed": uce_comp},
  }


# ---------------------------------------------------------------------------
# 3. R29 Controlled Adjacent-Cycle LMD Counterexample (t only LM / t+1 only MD)
# ---------------------------------------------------------------------------
def _make_lmd_adjacent_facts(
  *, run_id: str, lm_edge: int, md_edge: int, stitch_for_positive_control: bool = False
) -> dict[str, Any]:
  """Construct controlled synthetic facts with t only {L(2), M(1)} and t+1 only {M(1), D(0)}."""
  scope = f"{run_id}|tile=0|owner=ctx0_gen0|phase=1|inst=0"
  d_edge = lm_edge if stitch_for_positive_control else md_edge
  agg_lmd: dict[tuple[int, int, str, int], dict[str, Any]] = {
    (lm_edge, 0, "CU.L", 2): {
      "name": "CU.L",
      "edge": lm_edge,
      "instance": 0,
      "scope_key": scope,
      "block": 2,
      "chain": 2,
      "owner": "ctx0_gen0",
      "phase_generation": 1,
      "operand_group": 0,
      "group_generation": "0x2",
      "word_count": 1,
      "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
      "raw_lines": [1],
    },
    (lm_edge, 0, "CU.M", 1): {
      "name": "CU.M",
      "edge": lm_edge,
      "instance": 0,
      "scope_key": scope,
      "block": 1,
      "chain": 1,
      "owner": "ctx0_gen0",
      "phase_generation": 1,
      "am_bank": 1,
      "source_kind": "preload_mac",
      "effective_work": 32,
      "pe_beats": 1,
      "active_mask_hex": "0xffffffff",
      "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
      "raw_lines": [1],
    },
    (md_edge, 0, "CU.M", 1): {
      "name": "CU.M",
      "edge": md_edge,
      "instance": 0,
      "scope_key": scope,
      "block": 1,
      "chain": 1,
      "owner": "ctx0_gen0",
      "phase_generation": 1,
      "am_bank": 1,
      "source_kind": "preload_mac",
      "effective_work": 32,
      "pe_beats": 1,
      "active_mask_hex": "0xffffffff",
      "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
      "raw_lines": [1],
    },
    (d_edge, 0, "CU.D", 0): {
      "name": "CU.D",
      "edge": d_edge,
      "instance": 0,
      "scope_key": scope,
      "block": 0,
      "chain": 0,
      "owner": "ctx0_gen0",
      "phase_generation": 1,
      "am_bank": 0,
      "drain_words": 1,
      "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
      "raw_lines": [1],
    },
  }
  raw_lmd_multiset = sorted(
    (str(v["name"]), int(v["edge"]), int(v["instance"]), str(v["scope_key"]), int(v["block"]))
    for v in agg_lmd.values()
  )
  raw_triple_lmd = [(scope, lm_edge)] if stitch_for_positive_control else []
  return {
    "run_id": run_id,
    "instances": 1,
    "last_edge": max(lm_edge, md_edge) + 2,
    "grants": [
      {
        "owner": (0, 0),
        "t_open": 1,
        "t_rel": max(lm_edge, md_edge) + 2,
        "grant_mask": 1,
        "phase_generation": 1,
      }
    ],
    "w1_dut_events": [],
    "w1_counters": [],
    "agg_lmd": agg_lmd,
    "diag_zero_events": [],
    "stall_spans_by_inst": {},
    "raw_lmd_multiset": raw_lmd_multiset,
    "raw_four_mac_edges": [],
    "raw_triple_lmd": raw_triple_lmd,
    "mfe_events": [],
    "rvv_spans": [],
    "w4_spans": [],
    "boundary_events": [],
    "e2_events": [],
    "uce_issues_by_ctx": {},
    "uce_returns_by_ctx": {},
    "uce_stall_spans_by_ctx": {},
    "retires_by_ctx": {},
    "cancel_anchors": None,
  }


def build_lmd_adjacent_cycle_counterexample(
  out_root: Path,
  *,
  trace_processor_bin: Path,
  real_dut_adjacent_gap1_count: int = 0,
  real_dut_nonadjacent_note: str | None = None,
  lm_edge: int = 100,
  md_edge: int = 101,
) -> dict[str, Any]:
  """Build & SQL-verify a clearly labeled controlled t-only-LM / t+1-only-MD counterexample (R29).

  Explicitly tagged `CONTROLLED_SYNTHETIC_COUNTEREXAMPLE_NOT_DUT_OBSERVATION` (`is_dut_observation=False`)
  so it can NEVER be confused with a real DUT observation, while proving Plan §6.3 SQL Q3 rejects
  adjacent-cycle stitching (`gap=1 -> Q3=0`) and discriminates same-cycle triple (`gap=0 -> Q3=1`).
  """
  from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
    emit_perfetto_traces,
    run_perfetto_sql_audit,
  )

  if md_edge != lm_edge + 1:
    raise ValueError(f"adjacent counterexample requires md_edge == lm_edge + 1, got ({lm_edge}, {md_edge})")

  run_id = "controlled_lmd_adjacent_t_lm_t1_md"
  perf_dir = out_root / "derived/counterexamples"
  perf_dir.mkdir(parents=True, exist_ok=True)

  # 1. Controlled negative (t only LM, t+1 only MD -> gap=1 -> Q3 MUST be 0!)
  facts_adj = _make_lmd_adjacent_facts(run_id=run_id, lm_edge=lm_edge, md_edge=md_edge)
  vols = emit_perfetto_traces(facts_adj, [], perf_dir, "lmd_adjacent_t_lm_t1_md", include_vme=True)
  perf_path = vols[0]["path"]
  sql_adj = run_perfetto_sql_audit(
    [perf_path],
    facts_adj,
    [],
    trace_processor_bin=trace_processor_bin,
    require_empty_triple=True,
    include_vme=True,
  )
  if sql_adj["verdict"] != "PASS" or sql_adj["q3_triple_lmd_count"] != 0:
    raise RuntimeError(f"Controlled adjacent LMD counterexample failed SQL Q3==0: {sql_adj['errors']}")

  # 2. Discrimination control (move CU.D(block=0) from t+1 to t -> gap=0 -> Q3 MUST become 1!)
  facts_pos = _make_lmd_adjacent_facts(
    run_id=run_id, lm_edge=lm_edge, md_edge=md_edge, stitch_for_positive_control=True
  )
  import tempfile

  with tempfile.TemporaryDirectory(prefix="v4_lmd_adj_ctrl_") as td:
    vols_pos = emit_perfetto_traces(facts_pos, [], Path(td), "lmd_same_edge_control", include_vme=True)
    sql_pos = run_perfetto_sql_audit(
      [vols_pos[0]["path"]],
      facts_pos,
      [],
      trace_processor_bin=trace_processor_bin,
      require_triple_instances=(0,),
      include_vme=True,
    )
  if sql_pos["verdict"] != "PASS" or sql_pos["q3_triple_lmd_count"] != 1:
    raise RuntimeError(
      f"Controlled adjacent LMD positive discrimination control failed SQL Q3==1: {sql_pos['errors']}"
    )

  doc: dict[str, Any] = {
    "schema": "cn_cu_v4_lmd_adjacent_counterexample/v1",
    "observation_kind": CONTROLLED_LMD_OBSERVATION_KIND,
    "is_dut_observation": False,
    "provenance_warning": (
      "Explicitly controlled synthetic counterexample (NOT a DUT hardware observation). "
      "Constructed to verify Plan §6.3 SQL Q3 and raw L/M/D non-stitching on exact adjacent cycles "
      "(t only LM / t+1 only MD) because the real DUT corpus contains 0 adjacent gap=1 windows."
    ),
    "real_dut_corpus_adjacent_gap1_count": int(real_dut_adjacent_gap1_count),
    "real_dut_nonadjacent_note": (
      real_dut_nonadjacent_note
      or "Real DUT pairwise-only windows (e.g., 367-cycle gap on triple_lmd_n4_2plus2/full_pool) "
      "are tracked separately and NEVER substituted for an adjacent-cycle counterexample."
    ),
    "instance": 0,
    "scope_key": f"{run_id}|tile=0|owner=ctx0_gen0|phase=1|inst=0",
    "pattern": "t_only_LM_t_plus_1_only_MD",
    "lm_edge": lm_edge,
    "md_edge": md_edge,
    "edge_gap": 1,
    "cycle_t_events": ["CU.L(block=2)", "CU.M(block=1)"],
    "cycle_t_plus_1_events": ["CU.M(block=1)", "CU.D(block=0)"],
    "perfetto_relpath": CONTROLLED_LMD_PERFETTO_RELPATH,
    "perfetto_sha256": _sha256_file(perf_path),
    "sql_q3_adjacent_count": int(sql_adj["q3_triple_lmd_count"]),
    "sql_q3_adjacent_verdict": str(sql_adj["verdict"]),
    "sql_q3_same_edge_discrimination_count": int(sql_pos["q3_triple_lmd_count"]),
    "sql_q3_same_edge_discrimination_verdict": str(sql_pos["verdict"]),
  }
  out_json = out_root / CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH
  out_json.parent.mkdir(parents=True, exist_ok=True)
  out_json.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return doc


def verify_lmd_adjacent_counterexample(
  root: Path, doc_path: Path, *, trace_processor_bin: Path
) -> list[tuple[str, str]]:
  """Independently re-verify the controlled t-only-LM / t+1-only-MD counterexample via SQL Q3."""
  from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import run_perfetto_sql_audit

  errs: list[tuple[str, str]] = []
  if not doc_path.is_file():
    return [("INCOMPLETE", f"missing R29 controlled LMD adjacent counterexample: {doc_path}")]
  try:
    doc = json.loads(doc_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return [("FAIL", f"malformed {doc_path.name}: {exc}")]
  if doc.get("schema") != "cn_cu_v4_lmd_adjacent_counterexample/v1":
    errs.append(("FAIL", f"{doc_path.name}: unexpected schema {doc.get('schema')!r}"))
  if (
    doc.get("observation_kind") != CONTROLLED_LMD_OBSERVATION_KIND
    or doc.get("is_dut_observation") is not False
  ):
    errs.append(
      (
        "FAIL",
        f"{doc_path.name}: controlled LMD counterexample MUST be explicitly marked "
        f"{CONTROLLED_LMD_OBSERVATION_KIND!r} with is_dut_observation=False",
      )
    )
  lm_e = doc.get("lm_edge")
  md_e = doc.get("md_edge")
  if (
    not isinstance(lm_e, int)
    or not isinstance(md_e, int)
    or abs(md_e - lm_e) != 1
    or doc.get("edge_gap") != 1
  ):
    errs.append(
      ("FAIL", f"{doc_path.name}: adjacent counterexample requires edge_gap==1, got ({lm_e}, {md_e})")
    )
    return errs
  if doc.get("cycle_t_events") != ["CU.L(block=2)", "CU.M(block=1)"] or doc.get(
    "cycle_t_plus_1_events"
  ) != ["CU.M(block=1)", "CU.D(block=0)"]:
    errs.append(("FAIL", f"{doc_path.name}: invalid cycle_t/cycle_t_plus_1_events"))
  perf_rel = str(doc.get("perfetto_relpath", ""))
  if not perf_rel or perf_rel.startswith("/") or ".." in Path(perf_rel).parts:
    errs.append(("FAIL", f"{doc_path.name}: invalid perfetto_relpath {perf_rel!r}"))
    return errs
  perf_p = root / perf_rel
  if not perf_p.is_file():
    errs.append(("INCOMPLETE", f"{doc_path.name}: missing controlled Perfetto trace {perf_rel}"))
    return errs
  if _sha256_file(perf_p) != str(doc.get("perfetto_sha256", "")):
    errs.append(("FAIL", f"{doc_path.name}: perfetto_sha256 mismatch for {perf_rel}"))
  facts_adj = _make_lmd_adjacent_facts(
    run_id="controlled_lmd_adjacent_t_lm_t1_md", lm_edge=lm_e, md_edge=md_e
  )
  audit = run_perfetto_sql_audit(
    [perf_p],
    facts_adj,
    [],
    trace_processor_bin=trace_processor_bin,
    require_empty_triple=True,
    include_vme=True,
  )
  if audit["verdict"] != "PASS" or audit["q3_triple_lmd_count"] != 0:
    errs.append(
      ("FAIL", f"{doc_path.name}: controlled adjacent Perfetto failed SQL Q3==0: {audit['errors']}")
    )
  return errs


def verify_real_dut_lmd_adjacent_bookmark(root: Path, entry: Mapping[str, Any]) -> list[tuple[str, str]]:
  """Independently confirm a REAL_DUT_OBSERVATION LMD_STITCHED_ONLY bookmark has t=LM-only & t+1=MD-only."""
  rfile = str(entry.get("raw_file", ""))
  fp = root / rfile
  lm_e = entry.get("lm_edge")
  md_e = entry.get("md_edge")
  inst = entry.get("instance")
  if not isinstance(lm_e, int) or not isinstance(md_e, int) or not isinstance(inst, int):
    return [("FAIL", "R29 REAL_DUT LMD_STITCHED_ONLY requires int lm_edge, md_edge, instance")]
  if not fp.is_file():
    return [("INCOMPLETE", f"R29 REAL_DUT LMD_STITCHED_ONLY missing raw file: {rfile}")]
  kinds_at: dict[int, set[str]] = {lm_e: set(), md_e: set()}
  max_e = max(lm_e, md_e)
  for ln, raw in _iter_lines(fp):
    if ln == 1:
      continue
    obj = json.loads(raw)
    if obj.get("event") == "end" or obj.get("trailer") is True or "edge" not in obj:
      continue
    e = int(obj["edge"])
    if e > max_e:
      break
    if e not in kinds_at or int(obj.get("instance", -1)) != inst:
      continue
    sdk = str(obj.get("source_delivery_kind", ""))
    if sdk in ("preload_l_write", "vrf_l_write"):
      kinds_at[e].add("L")
    elif (
      sdk in ("preload_mac", "vrf_mac")
      and int(obj.get("effective_work", 0)) > 0
      and not int(obj.get("diag_zero_or_cancel", 0))
    ):
      kinds_at[e].add("M")
    elif sdk == "am_drain":
      kinds_at[e].add("D")
  if kinds_at[lm_e] != {"L", "M"} or kinds_at[md_e] != {"M", "D"}:
    return [
      (
        "FAIL",
        f"R29 REAL_DUT LMD_STITCHED_ONLY stream check failed on inst {inst}: "
        f"edge {lm_e} has {sorted(kinds_at[lm_e])} (want ['L','M']), "
        f"edge {md_e} has {sorted(kinds_at[md_e])} (want ['M','D'])",
      )
    ]
  return []


# ---------------------------------------------------------------------------
# 4. R23 Independent Ex5 40-Coordinate Bookmark Gate
# ---------------------------------------------------------------------------
def verify_ex5_coordinate_bookmarks(
  root: Path,
  ex5_entries: Sequence[tuple[int, Mapping[str, Any]]],
  *,
  require_all_40: bool = True,
  sha_cache: dict[str, str] | None = None,
  missing_verdict: str = "FAIL",
) -> list[tuple[str, str]]:
  """R23: Independently cross-check EVERY EX5/TK coordinate bookmark against raw JSONL files.

  Verifies for both C2 and C3:
  - Separate `parent_first_edge`/`parent_first_line` vs covering element `elem_edge`/`elem_line`
    (and `elem_right_edge`/`elem_right_line`), enforcing `elem_edge > parent_first_edge` on m>0.
  - `parent_tag`, `parent_pc` against `edges.jsonl` (`frontend.e2`) and `uce_issue.jsonl` (`e2_accept`).
  - `compute_idx` (in-row index in `edges.jsonl` `compute[]`), `pe_block`, `pe_block_right`, `strip`,
    `row_in_strip`, `k_half`, `pe_a_lane`, `tk_vec_lane`, `valid_lanes`, `mask_hex`.
  - Exact BF16 bit pattern (`tk_hw_hex == pe_a_hex == extracted halfword`) in supply files
    (`stall_and_am.jsonl` for VRF; `edges.jsonl` + `stall_and_am.jsonl` for PRELOAD; `w4_payload.jsonl`).
  """
  errs: list[tuple[str, str]] = []
  root_res = root.resolve()
  scache: dict[str, str] = {} if sha_cache is None else sha_cache

  # Collect line requests per raw file so each JSONL file is streamed at most once!
  wanted_lines: dict[str, set[int]] = defaultdict(set)
  validated_items: list[tuple[int, Mapping[str, Any], int, int, int, int, int]] = []
  seen_coords_by_run_owner: dict[tuple[str, str], set[tuple[int, int]]] = defaultdict(set)

  def _check_rel_and_sha(idx: int, label: str, rel: str, want_sha: str) -> bool:
    if (
      not rel
      or rel.startswith("/")
      or ".." in Path(rel).parts
      or any(p in rel for p in _FORBIDDEN_HOST_PREFIXES)
    ):
      errs.append(("FAIL", f"R23 bookmark[{idx}] {label}: invalid relative path {rel!r}"))
      return False
    fp = root / rel
    if not fp.is_file() or not fp.resolve().is_relative_to(root_res):
      errs.append(("INCOMPLETE", f"R23 bookmark[{idx}] {label}: missing raw file {rel}"))
      return False
    got = scache.get(rel)
    if got is None:
      got = _sha256_file(fp)
      scache[rel] = got
    if got != want_sha:
      errs.append(("FAIL", f"R23 bookmark[{idx}] {label}: sha256 mismatch for {rel}: {got} != {want_sha}"))
      return False
    return True

  for idx, entry in ex5_entries:
    bname = str(entry.get("bookmark", ""))
    rid = str(entry.get("run", ""))
    ow_s = str(entry.get("owner", ""))
    om = _RE_SINGLE_OWNER.fullmatch(ow_s)
    if om is None:
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: invalid single owner {ow_s!r}"))
      continue
    ow_ctx, ow_gen = int(om.group(1)), int(om.group(2))

    coord = entry.get("coord")
    bp = entry.get("bit_pattern")
    s2 = entry.get("stage2_chains")
    tks = entry.get("tk_supply")
    if (
      not isinstance(coord, Mapping)
      or not isinstance(bp, Mapping)
      or not isinstance(s2, Mapping)
      or not isinstance(tks, Mapping)
    ):
      errs.append(
        (
          "FAIL",
          f"R23 bookmark[{idx}] {bname!r}: missing structured coord/bit_pattern/stage2_chains/tk_supply",
        )
      )
      continue
    m_r = coord.get("m")
    k_c = coord.get("k")
    if not isinstance(m_r, int) or not isinstance(k_c, int) or not (0 <= m_r < 16 and 0 <= k_c < 32):
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: invalid coord {coord!r}"))
      continue
    if coord.get("k_pair") != (k_c >> 1) or coord.get("k_half") != (k_c & 1):
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: k_pair/k_half disagrees with k={k_c}"))
      continue
    seen_coords_by_run_owner[(rid, ow_s)].add((m_r, k_c))

    tk_hex = str(bp.get("tk_hw_hex", ""))
    if not tk_hex.startswith("0x") or len(tk_hex) != 6:
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: invalid tk_hw_hex {tk_hex!r}"))
      continue
    tk_u16 = int(tk_hex, 16)
    if bp.get("t_hw_hex") != tk_hex or bp.get("c2_pe_a_hex") != tk_hex or bp.get("c3_pe_a_hex") != tk_hex:
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: bit_pattern T/TK/C2/C3 mismatch: {bp}"))
      continue

    # Check W4 TK read & sh_vis file references
    w4_rel = str(tks.get("w4_file", ""))
    w4_sha = str(tks.get("w4_sha256", ""))
    if not _check_rel_and_sha(idx, "tk_supply.w4_file", w4_rel, w4_sha):
      continue
    for ln_k in ("sh_vis_line",):
      lv = tks.get(ln_k)
      if not isinstance(lv, int) or lv < 1:
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: invalid tk_supply.{ln_k}={lv!r}"))
      else:
        wanted_lines[w4_rel].add(lv)
    tk_rd_lines = tks.get("tk_read_rsp_lines")
    if (
      not isinstance(tk_rd_lines, list)
      or not tk_rd_lines
      or not all(isinstance(x, int) and x >= 1 for x in tk_rd_lines)
    ):
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: invalid tk_read_rsp_lines={tk_rd_lines!r}"))
      continue
    for lv in tk_rd_lines:
      wanted_lines[w4_rel].add(int(lv))

    # Validate C2 and C3 structured metadata & queue raw file lines
    chains_ok = True
    exp_pe_blk = 2 * (m_r >> 3)
    exp_strip = (m_r >> 1) & 3
    exp_row = m_r & 1
    exp_khalf = k_c & 1
    exp_pe_a_lane = exp_row * 2 + exp_khalf
    s2_pre = bool(entry.get("stage2_preload", False))

    for ch_lbl, want_ch_num in (("C2", 2), ("C3", 3)):
      cd = s2.get(ch_lbl)
      if not isinstance(cd, Mapping):
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: missing stage2_chains.{ch_lbl}"))
        chains_ok = False
        continue
      if cd.get("chain") != want_ch_num:
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: chain != {want_ch_num}"))
        chains_ok = False
      ch_inst = cd.get("instance")
      if not isinstance(ch_inst, int) or isinstance(ch_inst, bool) or ch_inst < 0:
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: invalid instance {ch_inst!r}"))
        chains_ok = False
      if (
        cd.get("pe_block") != exp_pe_blk
        or cd.get("pe_block_right") != exp_pe_blk + 1
        or cd.get("strip") != exp_strip
        or cd.get("row_in_strip") != exp_row
        or cd.get("k_half") != exp_khalf
        or cd.get("pe_a_lane") != exp_pe_a_lane
        or cd.get("tk_vec_lane") != m_r
      ):
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: geometry/lane mismatch for (m={m_r},k={k_c}): "
            f"got blk={cd.get('pe_block')}/{cd.get('pe_block_right')} strip={cd.get('strip')} "
            f"row={cd.get('row_in_strip')} khalf={cd.get('k_half')} "
            f"pe_a_lane={cd.get('pe_a_lane')} tk_vec_lane={cd.get('tk_vec_lane')}",
          )
        )
        chains_ok = False
      if cd.get("pe_a_hex") != tk_hex:
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: pe_a_hex != tk_hw_hex"))
        chains_ok = False
      pf_e = cd.get("parent_first_edge")
      el_e = cd.get("elem_edge")
      el_r_e = cd.get("elem_right_edge")
      if not (isinstance(pf_e, int) and isinstance(el_e, int) and isinstance(el_r_e, int) and el_e >= pf_e):
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: invalid parent_first/elem edges"))
        chains_ok = False
      elif (exp_pe_blk > 0 or exp_strip > 0) and el_e <= pf_e:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: non-origin coord ({m_r},{k_c}) "
            f"elem_edge {el_e} must be > parent_first_edge {pf_e}",
          )
        )
        chains_ok = False

      ed_rel = str(cd.get("edges_file", ""))
      ed_sha = str(cd.get("edges_sha256", ""))
      sup_rel = str(cd.get("supply_file", ""))
      sup_sha = str(cd.get("supply_sha256", ""))
      uce_rel = str(cd.get("uce_file", ""))
      uce_sha = str(cd.get("uce_sha256", ""))
      if not (
        _check_rel_and_sha(idx, f"{ch_lbl}.edges_file", ed_rel, ed_sha)
        and _check_rel_and_sha(idx, f"{ch_lbl}.supply_file", sup_rel, sup_sha)
        and _check_rel_and_sha(idx, f"{ch_lbl}.uce_file", uce_rel, uce_sha)
      ):
        chains_ok = False
        continue
      for ln_f, target_rel in (
        ("parent_first_line", ed_rel),
        ("elem_line", ed_rel),
        ("elem_right_line", ed_rel),
        ("e2_edges_line", ed_rel),
        ("supply_line", sup_rel),
        ("supply_right_line", sup_rel),
        ("e2_uce_line", uce_rel),
      ):
        lv = cd.get(ln_f)
        if not isinstance(lv, int) or lv < 1:
          errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: invalid {ln_f}={lv!r}"))
          chains_ok = False
        else:
          wanted_lines[target_rel].add(lv)
      # Verify top-level pc/tag strings include both chains' values
      ptag_s = str(cd.get("parent_tag", ""))
      ppc_s = str(cd.get("parent_pc", ""))
      if ptag_s not in str(entry.get("tag") or "") or ppc_s not in str(entry.get("pc") or ""):
        errs.append(
          ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: top-level tag/pc missing {ptag_s}/{ppc_s}")
        )
        chains_ok = False
      # Verify summary explicitly distinguishes parent_first and elem edges
      summ = str(entry.get("summary", ""))
      if f"parent_first@{pf_e}" not in summ or f"elem@{el_e}" not in summ:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: summary does not separately list "
            f"parent_first@{pf_e} and elem@{el_e}",
          )
        )
        chains_ok = False
      if s2_pre and cd.get("pe_a_source") != "edges+stall_and_am":
        errs.append(
          ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: PRELOAD pe_a_source != edges+stall_and_am")
        )
        chains_ok = False
      if (not s2_pre) and cd.get("pe_a_source") != "stall_and_am":
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: VRF pe_a_source != stall_and_am"))
        chains_ok = False

    if chains_ok:
      want_top_inst = f"C2:{s2['C2']['instance']}/C3:{s2['C3']['instance']}"
      if entry.get("instance") != want_top_inst:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r}: top-level instance {entry.get('instance')!r} "
            f"!= {want_top_inst!r}",
          )
        )
        chains_ok = False

    if chains_ok:
      validated_items.append((idx, entry, ow_ctx, ow_gen, m_r, k_c, tk_u16))

  # Stream each referenced raw file ONCE and capture all requested lines
  captured_by_file: dict[str, dict[int, dict[str, Any]]] = {}
  for rel, lset in sorted(wanted_lines.items()):
    if not lset:
      continue
    fp = root / rel
    max_ln = max(lset)
    rows_map: dict[int, dict[str, Any]] = {}
    for ln, raw in _iter_lines(fp):
      if ln in lset:
        try:
          obj = json.loads(raw)
          if isinstance(obj, Mapping):
            rows_map[ln] = dict(obj)
        except ValueError:
          pass
      if ln >= max_ln:
        break
    captured_by_file[rel] = rows_map

  # Independently verify EVERY field of EVERY bookmark against captured raw JSONL lines!
  for idx, entry, ow_ctx, ow_gen, m_r, k_c, tk_u16 in validated_items:
    bname = str(entry.get("bookmark", ""))
    s2 = entry["stage2_chains"]
    tks = entry["tk_supply"]
    s2_pre = bool(entry.get("stage2_preload", False))
    exp_pe_blk = 2 * (m_r >> 3)
    exp_strip = (m_r >> 1) & 3
    exp_row = m_r & 1
    exp_khalf = k_c & 1

    # 1. Verify W4 sh_vis line & TK read vector payload at BF16 lane `m_r` (byte offset 2*m_r)
    w4_rows = captured_by_file.get(str(tks["w4_file"]), {})
    sh_row = w4_rows.get(int(tks["sh_vis_line"]))
    if sh_row is None or sh_row.get("edge") != tks.get("sh_vis_edge"):
      errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: w4 sh_vis_line/edge mismatch"))
    else:
      sh_ow = _owner_pair(sh_row.get("owner"))
      if sh_ow != (ow_ctx, ow_gen):
        errs.append(
          ("FAIL", f"R23 bookmark[{idx}] {bname!r}: w4 sh_vis_line owner {sh_ow} != {(ow_ctx, ow_gen)}")
        )
    for rd_ln in tks["tk_read_rsp_lines"]:
      rrow = w4_rows.get(int(rd_ln))
      if rrow is None:
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: missing w4 tk_read line {rd_ln}"))
        continue
      phex = str(rrow.get("payload_hex", ""))
      pb = bytes.fromhex(phex) if phex else b""
      boff = 2 * m_r
      if boff + 2 > len(pb):
        errs.append(("FAIL", f"R23 bookmark[{idx}] {bname!r}: w4 tk_read line {rd_ln} payload too short"))
      else:
        got_tk = int.from_bytes(pb[boff : boff + 2], "little")
        if got_tk != tk_u16:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r}: w4 tk_read line {rd_ln} lane {m_r} "
              f"0x{got_tk:04x} != tk_hw_hex 0x{tk_u16:04x}",
            )
          )

    # 2. Independently verify C2 and C3 against edges.jsonl, uce_issue.jsonl, and stall_and_am.jsonl
    for ch_lbl, want_ch_num in (("C2", 2), ("C3", 3)):
      cd = s2[ch_lbl]
      want_inst = int(cd["instance"])
      want_tag = _parse_int(cd["parent_tag"], -1)
      want_pc = _parse_int(cd["parent_pc"], -1)
      want_word = _parse_int(cd["pe_a_word_hex"], -1)
      want_mask = _parse_int(cd["mask_hex"], -1)
      ed_rows = captured_by_file.get(str(cd["edges_file"]), {})
      sup_rows = captured_by_file.get(str(cd["supply_file"]), {})
      uce_rows = captured_by_file.get(str(cd["uce_file"]), {})

      # 2a. Parent first beat in edges.jsonl (must be block=0, strip=0 origin beat of parent_tag!)
      pf_row = ed_rows.get(int(cd["parent_first_line"]))
      if pf_row is None or pf_row.get("edge") != cd["parent_first_edge"]:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: parent_first_line/edge mismatch in edges.jsonl",
          )
        )
      elif pf_row.get("instance") != want_inst:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: parent_first_line instance "
            f"{pf_row.get('instance')!r} != {want_inst}",
          )
        )
      else:
        pf_origin_match = any(
          int(c.get("tag", -1)) == want_tag
          and int(c.get("valid_lanes", 0)) > 0
          and int(c.get("pe_block", -1)) == 0
          and int(c.get("strip", -1)) == 0
          for c in (pf_row.get("compute") or ())
        )
        if not pf_origin_match:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: parent_tag {hex(want_tag)} origin beat "
              f"(pe_block=0, strip=0) not active on parent_first_line {cd['parent_first_line']}",
            )
          )

      # 2b. Covering element left/right beats in edges.jsonl (tag, idx, block, strip, lanes, mask, a)
      for side_lbl, ln_k, e_k, ci_k, blk_v in (
        ("left", "elem_line", "elem_edge", "compute_idx", exp_pe_blk),
        ("right", "elem_right_line", "elem_right_edge", "elem_right_compute_idx", exp_pe_blk + 1),
      ):
        erow = ed_rows.get(int(cd[ln_k]))
        if erow is None or erow.get("edge") != cd[e_k]:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): {ln_k}/edge mismatch in edges.jsonl",
            )
          )
          continue
        e_ow = _owner_pair(erow.get("owner"))
        if e_ow != (ow_ctx, ow_gen):
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): "
              f"edges owner {e_ow} != {(ow_ctx, ow_gen)}",
            )
          )
        if erow.get("instance") != want_inst:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): "
              f"edges instance {erow.get('instance')!r} != {want_inst}",
            )
          )
        comps = erow.get("compute") or []
        c_idx = int(cd[ci_k])
        if not (0 <= c_idx < len(comps)):
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): compute_idx {c_idx} out of range",
            )
          )
          continue
        comp = comps[c_idx]
        if (
          int(comp.get("tag", -1)) != want_tag
          or int(comp.get("pe_block", -1)) != blk_v
          or int(comp.get("strip", -1)) != exp_strip
          or int(comp.get("valid_lanes", 0)) <= 0
        ):
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): "
              f"edges compute[{c_idx}] mismatch: {comp}",
            )
          )
          continue
        if side_lbl == "left":
          if (
            int(comp.get("valid_lanes", 0)) != int(cd["valid_lanes"])
            or int(comp.get("mask", -1)) != want_mask
          ):
            errs.append(
              ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: edges valid_lanes/mask mismatch")
            )
        if "a" in comp:
          a_arr = comp["a"]
          if not isinstance(a_arr, list) or len(a_arr) < 2:
            errs.append(
              ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): malformed edges compute.a")
            )
          else:
            aw = int(a_arr[exp_row])
            got_u16 = (aw >> (16 * exp_khalf)) & 0xFFFF
            if got_u16 != tk_u16 or aw != want_word:
              errs.append(
                (
                  "FAIL",
                  f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): edges compute.a[{exp_row}] "
                  f"0x{aw:08x} (u16=0x{got_u16:04x}) != expected 0x{want_word:08x} (0x{tk_u16:04x})",
                )
              )
        elif s2_pre:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): PRELOAD edges compute missing 'a'",
            )
          )

      # 2c. Parent PC & tag check against uce_issue.jsonl (e2_accept) and edges.jsonl (frontend.e2)
      urow = uce_rows.get(int(cd["e2_uce_line"]))
      if urow is None:
        errs.append(
          ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: missing e2_uce_line {cd['e2_uce_line']}")
        )
      else:
        u_ow = _owner_pair(urow.get("owner"))
        if (
          urow.get("stage") != "e2_accept"
          or urow.get("edge") != cd["e2_edge"]
          or u_ow != (ow_ctx, ow_gen)
          or int(urow.get("op_seq", -1)) != int(cd["e2_op_seq"])
          or int(urow.get("lane", -1)) != int(cd["e2_lane"])
          or _parse_int(urow.get("parent_tag"), -1) != want_tag
          or _parse_int(urow.get("pc"), -1) != want_pc
        ):
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: "
              f"uce_issue e2_accept mismatch at line {cd['e2_uce_line']}",
            )
          )

      fe_row = ed_rows.get(int(cd["e2_edges_line"]))
      if fe_row is None or fe_row.get("edge") != cd["e2_edge"]:
        errs.append(
          (
            "FAIL",
            f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: missing/bad e2_edges_line {cd['e2_edges_line']}",
          )
        )
      else:
        fe_match = any(
          fe.get("stage") == "e2"
          and int(fe.get("ctx_slot", -1)) == ow_ctx
          and int(fe.get("tag", -1)) == want_tag
          and int(fe.get("pc", -1)) == want_pc
          for fe in (fe_row.get("frontend") or ())
        )
        if not fe_match:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl}: edges frontend.e2 missing tag={hex(want_tag)} "
              f"pc={hex(want_pc)} at line {cd['e2_edges_line']}",
            )
          )

      # 2d. Actual side-stream supply file (`stall_and_am.jsonl`) left & right PE_A verification!
      want_sdk = "preload_mac" if s2_pre else "vrf_mac"
      for side_lbl, ln_k, e_k, blk_v in (
        ("left", "supply_line", "elem_edge", exp_pe_blk),
        ("right", "supply_right_line", "elem_right_edge", exp_pe_blk + 1),
      ):
        srow = sup_rows.get(int(cd[ln_k]))
        if srow is None:
          errs.append(
            ("FAIL", f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): missing supply_line {cd[ln_k]}")
          )
          continue
        s_ow = _owner_pair(srow.get("owner"))
        pa = srow.get("pe_a")
        if (
          srow.get("edge") != cd[e_k]
          or srow.get("instance") != want_inst
          or s_ow != (ow_ctx, ow_gen)
          or int(srow.get("chain", -1)) != want_ch_num
          or _parse_int(srow.get("parent_tag"), -1) != want_tag
          or int(srow.get("pe_block", -1)) != blk_v
          or int(srow.get("pe_strip", -1)) != exp_strip
          or str(srow.get("source_delivery_kind", "")) != want_sdk
          or not isinstance(pa, list)
          or len(pa) < 2
        ):
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): "
              f"stall_and_am supply mismatch at line {cd[ln_k]}",
            )
          )
          continue
        aw_s = int(pa[exp_row])
        got_s = (aw_s >> (16 * exp_khalf)) & 0xFFFF
        if got_s != tk_u16 or aw_s != want_word:
          errs.append(
            (
              "FAIL",
              f"R23 bookmark[{idx}] {bname!r} {ch_lbl} ({side_lbl}): stall_and_am pe_a[{exp_row}] "
              f"0x{aw_s:08x} (u16=0x{got_s:04x}) != expected 0x{want_word:08x} (0x{tk_u16:04x})",
            )
          )

  if require_all_40:
    expected_run_owners = (
      ("cu_n4_matmul_add_matmul/ctx0", "ctx0_gen0"),
      ("cu_n4_matmul_add_matmul/ctx1", "ctx1_gen0"),
      ("cu_n4_matmul_add_matmul/dual", "ctx0_gen0"),
      ("cu_n4_matmul_add_matmul/dual", "ctx1_gen0"),
      ("cu_n4_matmul_add_matmul/slot_swap", "ctx0_gen0"),
      ("cu_n4_matmul_add_matmul/slot_swap", "ctx1_gen0"),
      ("gen_ex5_stage2_local_preload_control/dual", "ctx0_gen0"),
      ("gen_ex5_stage2_local_preload_control/dual", "ctx1_gen0"),
    )
    if len(ex5_entries) != EXPECTED_EX5_BOOKMARK_COUNT:
      cnt_v = missing_verdict if len(ex5_entries) < EXPECTED_EX5_BOOKMARK_COUNT else "FAIL"
      errs.append(
        (
          cnt_v,
          f"R23 expected exactly {EXPECTED_EX5_BOOKMARK_COUNT} EX5/TK coordinate bookmarks, "
          f"got {len(ex5_entries)}",
        )
      )
    want_set = set(REQUIRED_EX5_COORDS)
    expected_ro_set = set(expected_run_owners)
    for ro in expected_run_owners:
      got_coords = seen_coords_by_run_owner.get(ro, set())
      if got_coords != want_set:
        missing_c = sorted(want_set - got_coords)
        extra_c = sorted(got_coords - want_set)
        coord_v = "FAIL" if extra_c else missing_verdict
        errs.append(
          (
            coord_v,
            f"R23 EX5/TK coordinate set mismatch for {ro[0]} {ro[1]}: missing={missing_c}, extra={extra_c}",
          )
        )
    extra_ros = sorted(set(seen_coords_by_run_owner.keys()) - expected_ro_set)
    if extra_ros:
      errs.append(("FAIL", f"R23 unexpected EX5/TK run/owner entries: {extra_ros}"))

  return errs


__all__ = [
  "CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH",
  "CONTROLLED_LMD_OBSERVATION_KIND",
  "CONTROLLED_LMD_PERFETTO_RELPATH",
  "EXPECTED_ARCHIVE_RUN_COUNT",
  "EXPECTED_CANCEL_RUN_COUNT",
  "EXPECTED_EX5_BOOKMARK_COUNT",
  "EXPECTED_EX5_RUN_IDS",
  "EXPECTED_LEGACY_RUN_IDS",
  "EXPECTED_N1_RUN_COUNT",
  "EXPECTED_UCE_RUN_COUNT",
  "OFFICIAL_ARCHIVE_RUN_CONTRACTS",
  "REAL_DUT_LMD_OBSERVATION_KIND",
  "REQUIRED_EX5_COORDS",
  "build_lmd_adjacent_cycle_counterexample",
  "reconcile_uce_e2_and_retires",
  "validate_full_archive_run_roster",
  "verify_ex5_coordinate_bookmarks",
  "verify_lmd_adjacent_counterexample",
  "verify_real_dut_lmd_adjacent_bookmark",
]
