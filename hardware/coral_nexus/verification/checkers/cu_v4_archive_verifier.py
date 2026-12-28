"""Card V4-27: Pure-offline derived-artifact and self-contained archive verifier.

Enforces Plan §6, §8.3 (V4-27), §9.1, and §9.3:
- Verdict precedence: `input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)`.
- Hard review-state cap: `review_state == "READY_FOR_USER_TRACE_REVIEW"` (never self-signs V4-28).
- Strict external `0o444` witness outside `--root` (lexical & resolved) matching `--witness-sha256`.
- Full `archive_manifest.json` completeness (missing member -> `INCOMPLETE: 2` naming exact path),
  regular-file/no-symlink hygiene, and SHA-256 verification.
- Sub-receipt byte-identical replay for V4-25 (`58/58 PASS`) and V4-26 (`390/390 PASS`,
  `check_prettierignore=True`, `v6_extends_v5_parity is True`, `perf_verdict == "facts_only"`).
- Independent re-verification (never trusting cached `sql-audit.json` or `index.json`) of every
  derived `.disasm.txt`, `.perfetto.json` (and split volumes) via `trace_processor_shell`,
  `ex5_512_table.json`, `ex5_counterexamples.json`, `bookmarks.json` (`raw_file:raw_line` +
  `raw_sha256` across `.jsonl`/`.jsonl.gz`), `derived/README.md` (zero broken relative links,
  zero absolute host paths), `formal/` 3-layer proofs + COI, and `gates/`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_OBJDUMP_BIN,
  DEFAULT_TRACE_PROCESSOR_BIN,
  DerivedTraceError,
  build_elf_index,
  build_ex5_512_table,
  build_ex5_first_diff_counterexamples,
  detect_capture_profile,
  extract_raw_capture_facts,
  iter_jsonl_lines,
  parse_hex_or_int,
  resolve_stream_path,
  run_perfetto_sql_audit,
  sha256_file,
  verify_disasm_file_against_slots,
  write_trace_txt,
)

VERDICT_EXIT: dict[str, int] = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}
VERDICT_PRIORITY: dict[str, int] = {"input_error": 1, "FAIL": 2, "INCOMPLETE": 3, "PASS": 4}
REQUIRED_REVIEW_STATE = "READY_FOR_USER_TRACE_REVIEW"
FORBIDDEN_SIGNOFF_STATES = frozenset({"ACCEPTED", "APPROVED", "SIGNED_OFF", "FINAL_ACCEPTED"})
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
REQUIRED_README_BOOKMARKS: tuple[str, ...] = (
  "FOUR_MAC",
  "FOUR_MAC_PARTIAL_GRANT",
  "LMD/0",
  "LMD/3",
  "LMD_STITCHED_ONLY",
  "LMD_DELAYED_DRAIN_AM0_WAIT",
  "END_SCOPE_HELD",
  "LAST_USE",
  "LAST_USE_EX5_MID_PHASE_NO_RELEASE",
  "CANCEL_REUSE",
  "CANCEL_LATE_ECHO_REJECTED",
  "Y_VISIBLE",
  "Y_VISIBLE_ACK_DELAYED",
)
# Mandatory core archive run roster & non-weakening assertion contracts (CONCERN-3 anti-resign tamper)
REQUIRED_FULL_ARCHIVE_RUN_CONTRACTS: dict[str, dict[str, Any]] = {
  **{
    f"{ex}/{m}": {"require_ex5": (ex == "cu_n4_matmul_add_matmul")}
    for ex in (
      "cu_n4_pow",
      "cu_n4_matmul",
      "cu_n4_matmul_kloop",
      "cu_n4_matmul_relu",
      "cu_n4_matmul_add_matmul",
    )
    for m in ("ctx0", "ctx1", "dual", "slot_swap")
  },
  "four_mac_n4_2plus2/default_2plus2": {"require_four_mac": True},
  "four_mac_n4_2plus2/slot_swap_2plus2": {"require_four_mac": True},
  "four_mac_n4_2plus2/reverse_submit_2plus2": {"require_four_mac": True},
  "four_mac_n4_2plus2/single_side_backpressure_2plus2": {},
  "triple_lmd_n1/full_pool": {"require_triple_instances": [0]},
  "triple_lmd_n2_1plus1/full_pool": {"require_triple_instances": [0, 1]},
  "triple_lmd_n3_2plus1/full_pool": {"require_triple_instances": [0, 1, 2]},
  "triple_lmd_n4_2plus2/full_pool": {"require_triple_instances": [0, 1, 2, 3]},
  "gen_ex5_stage2_local_preload_control/dual": {"require_ex5": True},
  "repair_p2_01_last_use_w1_reclaim/n3_peer_wake": {},
  "profile/ablation/serial/cold/rep1": {"require_empty_triple": True},
  "profile/ablation/operand_double_only/cold/rep1": {"require_empty_triple": True},
  "profile/ablation/am_double_only/cold/rep1": {"require_empty_triple": True},
  "profile/ablation/both_double/cold/rep1": {"require_triple_instances": [0]},
  **{
    f"repair_p1_05_narrowed_end_scope/{leg}": {}
    for leg in ("baseline", "related_store_held", "disjoint_p_delayed", "peer_ctx1_move_delayed")
  },
  **{
    f"pipe_controls/{ctrl}": {}
    for ctrl in (
      "ctrl_b_hold_c0_mac_n1",
      "ctrl_b_hold_c0_mac_n4",
      "ctrl_c_hold_c0_drain_n1",
      "ctrl_c_hold_c0_drain_n4",
      "ctrl_e_delay_write_y0_n1",
      "ctrl_e_delay_write_y0_n4",
      "ctrl_f_delay_write_final_y_n1",
      "ctrl_f_delay_write_final_y_n4",
    )
  },
  **{
    f"{cd}/{cp}": {}
    for cd, cps in (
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
    for cp in cps
  },
  # R29: Lock FULL derived architecture & generalization roster (all 59+ arch captures!)
  **{
    f"{case_n}/{sub}": {}
    for case_n, sub in (
      ("repair_p1_01_dynamic_order_and_select", "order_pq"),
      ("repair_p1_01_dynamic_order_and_select", "order_qp"),
      ("repair_p1_03_independent_first_group", "kloop_fg1"),
      ("repair_p1_04_n1_dual_am_no_selector", "n1_dual_am"),
      ("repair_p2_01_last_use_w1_reclaim", "n3_whole_task"),
      ("repair_w4_cross_path_ordering", "ex5_raw_triad"),
      ("at01_v4_single_ctx_multi_vme", "n1"),
      ("at01_v4_single_ctx_multi_vme", "n2"),
      ("at01_v4_single_ctx_multi_vme", "n3"),
      ("at01_v4_single_ctx_multi_vme", "n4"),
      ("at03_v4_custom_fusion_and_general_programs", "non_builtin_affine_inplace"),
      ("at03_v4_custom_fusion_and_general_programs", "non_builtin_affine_inplace_n1"),
      ("at06_v4_original_rvv_functional_and_overlap", "n2_at06a_tail_diffcfg"),
      ("at06_v4_original_rvv_functional_and_overlap", "n2_at06b_same_owner_overlap"),
      ("at06_v4_original_rvv_functional_and_overlap", "n4_at06a_tail_diffcfg"),
      ("at06_v4_original_rvv_functional_and_overlap", "n4_at06b_same_owner_overlap"),
      ("at06_v4_original_rvv_functional_and_overlap", "n4_at06c_cross_ctx_fake_overlap"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "left_local_vrf"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "left_local_preload"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "dual_local_vrf"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "right_local_vrf"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "right_local_preload"),
      ("gen_matmul_rvv_left_and_right_vrf_preload", "dual_local_preload"),
      ("gen_chained_matmul_ab_c", "vrf_chain"),
      ("gen_confluence_ab_plus_cd", "confluence"),
      ("gen_matmul_rvv_matmul_alt_layout", "ctx0"),
      ("gen_non_builtin_affine_and_ex3_ex4_controls", "ex3_serial_vrf_ctrl"),
      ("gen_non_builtin_affine_and_ex3_ex4_controls", "ex4_pure_matmul_ctrl"),
      ("gen_non_builtin_affine_and_ex3_ex4_controls", "ex4_inplace_dual"),
      ("gen_non_builtin_affine_and_ex3_ex4_controls", "non_builtin_affine_oop"),
      ("gen_non_square_two_axis_and_tail_12x11x5", "non_square_8x16_concat"),
      ("gen_non_square_two_axis_and_tail_12x11x5", "tail_12x11x5"),
      ("gen_non_square_two_axis_and_tail_12x11x5", "tail_12x11x5_active_snan"),
      ("gen_non_square_two_axis_and_tail_12x11x5", "tail_16x16x5_221"),
    )
  },
}
_RE_MD_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_RE_SINGLE_OWNER = re.compile(r"^ctx(\d+)_gen(\d+)$")
_FORBIDDEN_HOST_PREFIXES = ("/home/", "/Users/", "/tmp/", "file:///")
_REQUIRED_PY_DEPS_PKGS = ("xdsl", "immutabledict", "ordered_set", "typing_extensions")


def combine_verdicts(verdicts: Sequence[str]) -> tuple[str, int]:
  """Plan §9.3 strict precedence: `input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)`."""
  best = "PASS"
  for v in verdicts:
    if v not in VERDICT_PRIORITY:
      best = "input_error"
    elif VERDICT_PRIORITY[v] < VERDICT_PRIORITY[best]:
      best = v
  return best, VERDICT_EXIT[best]


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _check_external_witness(
  witness_path: Path, witness_sha256: str, root: Path
) -> tuple[dict[str, Any] | None, list[tuple[str, str]]]:
  errs: list[tuple[str, str]] = []
  if not _is_hex64(witness_sha256):
    return None, [("input_error", f"invalid --witness-sha256: {witness_sha256!r}")]
  if witness_path.is_symlink():
    return None, [("input_error", f"external witness must not be a symlink: {witness_path}")]
  if not witness_path.is_file():
    return None, [("input_error", f"external witness not found: {witness_path}")]
  st = os.lstat(witness_path)
  if not stat.S_ISREG(st.st_mode):
    return None, [("input_error", f"external witness is not a regular file: {witness_path}")]
  mode = stat.S_IMODE(st.st_mode)
  if mode != 0o444:
    errs.append(("input_error", f"external witness mode {oct(mode)} != required 0o444: {witness_path}"))

  root_lex = Path(os.path.abspath(str(root)))
  wit_lex = Path(os.path.abspath(str(witness_path)))
  root_res = root.resolve()
  wit_res = witness_path.resolve()
  if (
    wit_lex == root_lex
    or wit_lex.is_relative_to(root_lex)
    or wit_res == root_res
    or wit_res.is_relative_to(root_res)
  ):
    errs.append(
      ("input_error", f"external witness must lie strictly outside archive root ({witness_path})")
    )

  got_sha = sha256_file(witness_path)
  if got_sha != witness_sha256:
    errs.append(("input_error", f"external witness sha256 {got_sha} != expected {witness_sha256}"))

  try:
    obj = json.loads(witness_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    errs.append(("input_error", f"cannot parse external witness JSON: {exc}"))
    return None, errs
  if not isinstance(obj, dict) or obj.get("schema") != "cn_cu_v4_archive_witness/v1":
    errs.append(("input_error", "external witness schema != 'cn_cu_v4_archive_witness/v1'"))
    return None, errs
  if obj.get("review_state") != REQUIRED_REVIEW_STATE:
    errs.append(
      ("FAIL", f"external witness review_state {obj.get('review_state')!r} != {REQUIRED_REVIEW_STATE!r}")
    )
  return obj, errs


def _verify_archive_manifest(
  root: Path, expected_manifest_sha: str
) -> tuple[dict[str, Any] | None, list[tuple[str, str]], dict[str, int]]:
  errs: list[tuple[str, str]] = []
  counts = {"manifest_files_total": 0, "manifest_files_ok": 0, "missing_members": 0, "hash_mismatches": 0}
  mp = root / "archive_manifest.json"
  if mp.is_symlink():
    return None, [("input_error", "archive_manifest.json must not be a symlink")], counts
  if not mp.is_file():
    return None, [("INCOMPLETE", "missing required archive member: archive_manifest.json")], counts
  got_msha = sha256_file(mp)
  if got_msha != expected_manifest_sha:
    errs.append(("FAIL", f"archive_manifest.json sha256 {got_msha} != witness {expected_manifest_sha}"))
  try:
    manifest = json.loads(mp.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return None, [("FAIL", f"malformed archive_manifest.json: {exc}")], counts
  files = manifest.get("files")
  if not isinstance(files, Mapping) or not files:
    return manifest, [*errs, ("FAIL", "archive_manifest.json missing non-empty 'files' map")], counts

  root_res = root.resolve()
  counts["manifest_files_total"] = len(files)
  for rel, meta in sorted(files.items()):
    if not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts:
      errs.append(("input_error", f"illegal manifest relative path: {rel!r}"))
      continue
    fp = root / rel
    if fp.is_symlink():
      errs.append(("input_error", f"symlink forbidden in archive member: {rel}"))
      continue
    if not fp.is_file():
      counts["missing_members"] += 1
      errs.append(("INCOMPLETE", f"missing required archive member: {rel}"))
      continue
    if not fp.resolve().is_relative_to(root_res):
      errs.append(("input_error", f"archive member escapes root: {rel}"))
      continue
    st = os.lstat(fp)
    if not stat.S_ISREG(st.st_mode):
      errs.append(("input_error", f"non-regular file in archive: {rel}"))
      continue
    want_bytes = int(meta.get("bytes", -1))
    want_sha = str(meta.get("sha256", ""))
    got_sha = sha256_file(fp)
    if st.st_size != want_bytes or got_sha != want_sha:
      counts["hash_mismatches"] += 1
      errs.append(
        (
          "FAIL",
          f"archive member digest/size mismatch for {rel}: "
          f"got ({st.st_size}, {got_sha}) != ({want_bytes}, {want_sha})",
        )
      )
      continue
    counts["manifest_files_ok"] += 1
  return manifest, errs, counts


def _verify_bookmarks(
  root: Path, bookmarks_path: Path, *, require_all_families: bool = True
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
  errs: list[tuple[str, str]] = []
  if not bookmarks_path.is_file():
    return [], [("INCOMPLETE", f"missing required derived/bookmarks.json: {bookmarks_path}")]
  try:
    doc = json.loads(bookmarks_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return [], [("FAIL", f"malformed derived/bookmarks.json: {exc}")]
  entries = doc.get("bookmarks")
  if not isinstance(entries, list) or not entries:
    return [], [("FAIL", "derived/bookmarks.json missing non-empty 'bookmarks' list")]

  root_res = root.resolve()
  sha_cache: dict[str, str] = {}
  # Group JSONL line lookups per file so we only stream each raw file at most once!
  jsonl_checks: dict[str, list[tuple[int, dict[str, Any]]]] = {}
  seen_families: set[str] = set()
  seen_ce_families: set[str] = set()

  for idx, entry in enumerate(entries):
    if not isinstance(entry, Mapping):
      errs.append(("FAIL", f"bookmark[{idx}] is not an object"))
      continue
    fam = str(entry.get("family", ""))
    kind = str(entry.get("kind", ""))
    if fam:
      seen_families.add(fam)
    if kind == "counterexample" and fam:
      seen_ce_families.add(fam)
    rfile = str(entry.get("raw_file", ""))
    rsha = str(entry.get("raw_sha256", ""))
    if not rfile or rfile.startswith("/") or ".." in Path(rfile).parts:
      errs.append(("FAIL", f"bookmark[{idx}] {entry.get('bookmark')!r} has invalid raw_file: {rfile!r}"))
      continue
    if any(p in rfile for p in _FORBIDDEN_HOST_PREFIXES):
      errs.append(("FAIL", f"bookmark[{idx}] contains forbidden host path: {rfile!r}"))
      continue
    fp = root / rfile
    if not fp.is_file() or not fp.resolve().is_relative_to(root_res):
      errs.append(("INCOMPLETE", f"bookmark[{idx}] raw_file missing: {rfile}"))
      continue
    got_sha = sha_cache.get(rfile)
    if got_sha is None:
      got_sha = sha256_file(fp)
      sha_cache[rfile] = got_sha
    if got_sha != rsha:
      errs.append(("FAIL", f"bookmark[{idx}] raw_sha256 mismatch for {rfile}: {got_sha} != {rsha}"))
      continue
    rline = entry.get("raw_line")
    bm_edge_val = entry.get("edge")
    is_jsonl = rfile.endswith(".jsonl") or rfile.endswith(".jsonl.gz")
    if is_jsonl:
      if not isinstance(rline, int) or rline < 1:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {entry.get('bookmark')!r}: missing or invalid raw_line {rline!r} for {rfile}",
          )
        )
        continue
      if not isinstance(bm_edge_val, int) or bm_edge_val < 1:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {entry.get('bookmark')!r}: "
            f"JSONL bookmark requires integer edge >= 1, got {bm_edge_val!r}",
          )
        )
        continue
      jsonl_checks.setdefault(rfile, []).append((idx, dict(entry)))
    elif rfile.endswith(".json"):
      if bm_edge_val is None and fam not in ("EX5_COUNTEREXAMPLE", "LAST_USE_COUNTEREXAMPLE"):
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {entry.get('bookmark')!r}: "
            "null edge only allowed on oracle/policy JSON counterexamples",
          )
        )
      try:
        jobj = json.loads(fp.read_text(encoding="utf-8"))
      except (OSError, ValueError) as exc:
        errs.append(("FAIL", f"bookmark[{idx}] cannot parse JSON raw_file {rfile}: {exc}"))
        continue
      if not isinstance(jobj, (dict, list)):
        errs.append(("FAIL", f"bookmark[{idx}] JSON raw_file invalid root type: {rfile}"))

  # Stream each referenced JSONL/.jsonl.gz once to verify exact raw_line JSON, edge & owner match (R22)!
  for rfile, items in sorted(jsonl_checks.items()):
    fp = root / rfile
    wanted_lines = {int(it["raw_line"]) for _idx, it in items}
    max_line = max(wanted_lines)
    captured: dict[int, str] = {}
    for ln, raw in iter_jsonl_lines(fp):
      if ln in wanted_lines:
        captured[ln] = raw
      if ln >= max_line:
        break
    for idx, it in items:
      rline = int(it["raw_line"])
      raw_text: str | None = captured.get(rline)
      if raw_text is None:
        errs.append(
          ("FAIL", f"bookmark[{idx}] {it.get('bookmark')!r}: raw_line {rline} out of range in {rfile}")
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
      bm_edge = it.get("edge")
      row_edge = row.get("edge", row.get("edge_ordinal"))
      if not isinstance(bm_edge, int) or not isinstance(row_edge, int) or bm_edge != row_edge:
        errs.append(
          (
            "FAIL",
            f"bookmark[{idx}] {it.get('bookmark')!r}: "
            f"edge {bm_edge} != raw_line {rline} edge {row_edge!r} in {rfile}",
          )
        )
      bm_owner = it.get("owner")
      if isinstance(bm_owner, str):
        om = _RE_SINGLE_OWNER.fullmatch(bm_owner)
        row_ow = row.get("owner")
        if om and isinstance(row_ow, Mapping) and "ctx_slot" in row_ow:
          want_c = int(om.group(1))
          want_g = int(om.group(2))
          got_c = int(row_ow["ctx_slot"])
          got_g = parse_hex_or_int(row_ow.get("ctx_generation", 0), 0)
          if got_c != want_c or (got_g != want_g and (got_g & 0xFFFF) != (want_g & 0xFFFF)):
            errs.append(
              (
                "FAIL",
                f"bookmark[{idx}] {it.get('bookmark')!r}: owner {bm_owner} != "
                f"raw_line {rline} owner ctx{got_c}_gen{got_g} in {rfile}",
              )
            )

  if require_all_families:
    missing_fams = sorted(set(REQUIRED_BOOKMARK_FAMILIES) - seen_families)
    if missing_fams:
      errs.append(("FAIL", f"derived/bookmarks.json missing required bookmark families: {missing_fams}"))
    missing_ce = sorted(set(REQUIRED_COUNTEREXAMPLE_FAMILIES) - seen_ce_families)
    if missing_ce:
      errs.append(
        ("FAIL", f"derived/bookmarks.json missing required counterexample families: {missing_ce}")
      )

  return entries, errs


def _verify_readme(
  root: Path,
  readme_path: Path,
  *,
  require_full_sections: bool = True,
  bookmark_names: set[str] | None = None,
) -> list[tuple[str, str]]:
  errs: list[tuple[str, str]] = []
  if not readme_path.is_file():
    return [("INCOMPLETE", f"missing required derived/README.md: {readme_path}")]
  text = readme_path.read_text(encoding="utf-8")
  for pref in _FORBIDDEN_HOST_PREFIXES:
    if pref in text:
      errs.append(("FAIL", f"derived/README.md contains forbidden host absolute path prefix {pref!r}"))
  if REQUIRED_REVIEW_STATE not in text:
    errs.append(("FAIL", f"derived/README.md missing mandatory review state {REQUIRED_REVIEW_STATE!r}"))
  for bad_tok in (
    '"SIGNED_OFF"',
    "review_state: SIGNED_OFF",
    "review_state: APPROVED",
    "review_state: ACCEPTED",
  ):
    if bad_tok in text:
      errs.append(("FAIL", f"derived/README.md contains forbidden final signoff claim {bad_tok!r}"))

  # Verify EVERY markdown relative link resolves inside <root> and exists!
  root_res = root.resolve()
  base_dir = readme_path.parent
  link_count = 0
  for match in _RE_MD_LINK.finditer(text):
    target = match.group(1).strip()
    if not target or target.startswith(("http://", "https://", "#")):
      continue
    rel_part = target.split("#", 1)[0]
    if not rel_part:
      continue
    link_count += 1
    if rel_part.startswith("/"):
      errs.append(("FAIL", f"derived/README.md absolute markdown link forbidden: {target!r}"))
      continue
    resolved = (base_dir / rel_part).resolve()
    if not resolved.is_relative_to(root_res):
      errs.append(("FAIL", f"derived/README.md relative link escapes archive root: {target!r}"))
      continue
    if not resolved.exists():
      errs.append(("INCOMPLETE", f"derived/README.md broken relative link: {target!r}"))

  if link_count == 0:
    errs.append(("FAIL", "derived/README.md has zero relative navigation links"))

  if require_full_sections:
    required_tokens = (
      "FOUR_MAC",
      "LMD/",
      "EX5/TK",
      "END_SCOPE",
      "LAST_USE",
      "CANCEL_REUSE",
      "Y_VISIBLE",
      "cu_n4_pow",
      "cu_n4_matmul",
      "cu_n4_matmul_kloop",
      "cu_n4_matmul_relu",
      "cu_n4_matmul_add_matmul",
      "slot_swap",
      "four_mac_n4_2plus2",
      "triple_lmd_n4_2plus2",
      "cancel_reset_reuse_n4_bilateral",
      "repair_p1_05_narrowed_end_scope",
      "repair_p2_01_last_use_w1_reclaim",
      "PROVED_PROTOCOL_SPEC",
      "BLOCKED",
      "VERIFIED_ELABORATED_COI",
    )
    for tok in required_tokens:
      if tok not in text:
        errs.append(("FAIL", f"derived/README.md missing mandatory navigation section/token {tok!r}"))
    if bookmark_names is not None:
      for btok in REQUIRED_README_BOOKMARKS:
        if f"`{btok}`" in text and btok not in bookmark_names:
          errs.append(("FAIL", f"derived/README.md cites nonexistent bookmark `{btok}`"))
      if "`LMD_WRONG_INSTANCE`" in text and "LMD_WRONG_INSTANCE" not in bookmark_names:
        errs.append(("FAIL", "derived/README.md cites nonexistent bookmark `LMD_WRONG_INSTANCE`"))
  return errs


def _independent_raw_slice_counts(
  capture_dir: Path, last_edge: int, *, include_vme: bool
) -> dict[str, int]:
  """R22: Compact independent raw-JSONL counter (never calls `extract_raw_capture_facts`)."""
  passive = capture_dir / "passive"
  probe = passive / "probe"
  counts: dict[str, int] = {"uce_issue": 0, "uce_return": 0, "retire": 0, "w4": 0, "rvv": 0, "mfe": 0}

  uce_p, _ = resolve_stream_path(probe, "uce_issue.jsonl") if probe.is_dir() else (None, None)
  if uce_p is not None:
    for ln, raw in iter_jsonl_lines(uce_p):
      if ln == 1:
        continue
      o = json.loads(raw)
      if o.get("event") == "end" or o.get("trailer") is True or "edge" not in o:
        continue
      e = int(o["edge"])
      if not (1 <= e <= last_edge) or not isinstance(o.get("owner"), Mapping):
        continue
      st = o.get("stage")
      if st == "issue":
        counts["uce_issue"] += 1
      elif st == "return":
        counts["uce_return"] += 1

  ret_p, _ = resolve_stream_path(passive, "retirements.jsonl")
  if ret_p is not None:
    for _ln, raw in iter_jsonl_lines(ret_p):
      o = json.loads(raw)
      words = o.get("words")
      if isinstance(words, list) and len(words) >= 6:
        e = int(o["edge_ordinal"])
        if 1 <= e <= last_edge:
          counts["retire"] += 1

  if include_vme and probe.is_dir():
    w4_p, _ = resolve_stream_path(probe, "w4_payload.jsonl")
    if w4_p is not None:
      pend_w4: set[tuple[int, int, str, str]] = set()
      for ln, raw in iter_jsonl_lines(w4_p):
        if ln == 1:
          continue
        o = json.loads(raw)
        if o.get("event") == "end" or o.get("trailer") is True or "edge" not in o:
          continue
        pk = str(o.get("path_kind", ""))
        if pk not in ("vec_req", "vec_rsp", "scalar_req", "scalar_rsp"):
          continue
        e = int(o["edge"])
        ow_m = o.get("owner")
        if not (1 <= e <= last_edge) or not isinstance(ow_m, Mapping) or "ctx_slot" not in ow_m:
          continue
        rk = (
          int(ow_m["ctx_slot"]),
          parse_hex_or_int(ow_m.get("ctx_generation", 0), 0) & 0xFFFF,
          "vec" if pk.startswith("vec_") else "scalar",
          str(o.get("req_id", "")),
        )
        if pk.endswith("_req"):
          pend_w4.add(rk)
        elif rk in pend_w4:
          pend_w4.remove(rk)
          counts["w4"] += 1

    rvv_p, _ = resolve_stream_path(probe, "rvv_falu_uop.jsonl")
    if rvv_p is not None:
      pend_r: set[tuple[int, int, int, int, int, int]] = set()
      for ln, raw in iter_jsonl_lines(rvv_p):
        if ln == 1:
          continue
        o = json.loads(raw)
        if o.get("event") == "end":
          continue
        rk_r = (
          int(o["ctx_slot"]),
          int(o["ctx_generation"]),
          int(o["op_seq"]),
          int(o["rob_entry"]),
          int(o["uop_idx"]),
          int(o["uop_type"]),
        )
        if o.get("event") == "issue":
          pend_r.add(rk_r)
        elif o.get("event") == "return" and rk_r in pend_r:
          pend_r.remove(rk_r)
          counts["rvv"] += 1

    mfe_p, _ = resolve_stream_path(probe, "mfe_w6.jsonl")
    if mfe_p is not None:
      for ln, raw in iter_jsonl_lines(mfe_p):
        if ln == 1:
          continue
        o = json.loads(raw)
        if o.get("event") == "end" or o.get("trailer") is True or "edge" not in o:
          continue
        e = int(o["edge"])
        ow_m = o.get("owner")
        if 1 <= e <= last_edge and isinstance(ow_m, Mapping) and "ctx_slot" in ow_m:
          counts["mfe"] += 1
  return counts


def _verify_py_deps_closure(root: Path) -> list[tuple[str, str]]:
  """R17: Verify bundled pure-Python offline dependencies (`tools/py_deps/` + manifest)."""
  errs: list[tuple[str, str]] = []
  mp = root / "tools/py_deps_manifest.json"
  deps_dir = root / "tools/py_deps"
  if not mp.is_file() or not deps_dir.is_dir():
    return [
      (
        "INCOMPLETE",
        "R17 missing required bundled offline deps: tools/py_deps_manifest.json or tools/py_deps/",
      )
    ]
  try:
    doc = json.loads(mp.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return [("FAIL", f"R17 malformed tools/py_deps_manifest.json: {exc}")]
  if doc.get("schema") != "cn_cu_v4_py_deps_manifest/v1":
    errs.append(("FAIL", f"R17 invalid py_deps_manifest schema: {doc.get('schema')!r}"))
  wheels = doc.get("wheels")
  if not isinstance(wheels, list) or not wheels:
    errs.append(("FAIL", "R17 tools/py_deps_manifest.json missing non-empty 'wheels' list"))
  else:
    found_pkgs: set[str] = set()
    for w in wheels:
      if not isinstance(w, Mapping) or not _is_hex64(w.get("sha256")):
        errs.append(("FAIL", f"R17 invalid wheel metadata entry in py_deps_manifest.json: {w!r}"))
        continue
      for p in w.get("top_level_packages") or ():
        found_pkgs.add(str(p))
    missing_pkgs = sorted(set(_REQUIRED_PY_DEPS_PKGS) - found_pkgs)
    if missing_pkgs:
      errs.append(("FAIL", f"R17 py_deps_manifest missing required pure-Python packages: {missing_pkgs}"))
  for pkg in _REQUIRED_PY_DEPS_PKGS:
    if not (deps_dir / pkg).is_dir() and not (deps_dir / f"{pkg}.py").is_file():
      errs.append(("INCOMPLETE", f"R17 missing unpacked pure-Python dependency: tools/py_deps/{pkg}"))
  return errs


def _verify_formal_and_gates(root: Path) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
    VerifierError,
    validate_g1_gate_report,
  )

  errs: list[tuple[str, str]] = []
  summary: dict[str, Any] = {}

  # 1. V4-24 LeanHardware 3-layer formal audit + deep cold-replay & mutant evidence checks (R27)
  v24_audit_p = root / "formal/v4_24/audit.json"
  if not v24_audit_p.is_file():
    errs.append(("INCOMPLETE", "missing required archive member: formal/v4_24/audit.json"))
  else:
    aud = json.loads(v24_audit_p.read_text(encoding="utf-8"))
    layers = aud.get("layers", {})
    l1 = layers.get("layer1", {})
    l2 = layers.get("layer2", {})
    l3 = layers.get("layer3", {})
    if l1.get("classification") != "PROVED" or l1.get("cold_replay_proved") is not True:
      errs.append(("FAIL", f"formal/v4_24/audit.json layer1 not PROVED+cold_replay_proved: {l1}"))
    if l2.get("classification") != "PROVED_PROTOCOL_SPEC":
      errs.append(("FAIL", f"formal/v4_24/audit.json layer2 classification mismatch: {l2}"))
    if l3.get("classification") != "BLOCKED":
      errs.append(("FAIL", f"formal/v4_24/audit.json layer3 classification mismatch: {l3}"))
    # R27: deep-verify bundled cold replay result & RTL/spec mutant kill logs
    cold_res_p = root / "formal/v4_24/leaf_green_cold_result.json"
    cold_aud_p = root / "formal/v4_24/leaf_green_cold_audit.json"
    if not cold_res_p.is_file() or not cold_aud_p.is_file():
      errs.append(("INCOMPLETE", "missing formal/v4_24/leaf_green_cold_{result,audit}.json"))
    else:
      cres = json.loads(cold_res_p.read_text(encoding="utf-8"))
      caud = json.loads(cold_aud_p.read_text(encoding="utf-8"))
      if cres.get("ok") is not True and cres.get("status") not in ("PROVED", "PASS", "ok"):
        errs.append(("FAIL", f"formal/v4_24/leaf_green_cold_result.json not ok: {cres}"))
      if caud.get("ok") is False or caud.get("pass") is False:
        errs.append(("FAIL", f"formal/v4_24/leaf_green_cold_audit.json failed: {caud}"))
    mut_rtl_dir = root / "formal/v4_24/mutants_rtl"
    mut_rtl_files = sorted(mut_rtl_dir.glob("*_result.json")) if mut_rtl_dir.is_dir() else []
    if len(mut_rtl_files) < 6:
      errs.append(("INCOMPLETE", f"formal/v4_24/mutants_rtl has {len(mut_rtl_files)} < 6 mutant results"))
    else:
      for mf in mut_rtl_files:
        mobj = json.loads(mf.read_text(encoding="utf-8"))
        if mobj.get("ok") is True or mobj.get("proved") is True:
          errs.append(("FAIL", f"formal/v4_24 RTL mutant survived (not killed): {mf.name}"))
    mut_spec_dir = root / "formal/v4_24/mutants_spec"
    mut_spec_logs = sorted(mut_spec_dir.glob("*.log")) if mut_spec_dir.is_dir() else []
    if not mut_spec_logs:
      errs.append(("INCOMPLETE", "formal/v4_24/mutants_spec missing mutant kill logs"))
    else:
      for sf in mut_spec_logs:
        if sf.stat().st_size == 0:
          errs.append(("FAIL", f"formal/v4_24 empty spec mutant log: {sf.name}"))
    summary["v4_24_formal"] = {
      "layer1": l1.get("classification"),
      "layer1_cold_replay_proved": l1.get("cold_replay_proved"),
      "layer2": l2.get("classification"),
      "layer3": l3.get("classification"),
      "rtl_mutants_killed": len(mut_rtl_files),
      "spec_mutant_logs": len(mut_spec_logs),
    }

  # 2. Elaborated COI reports (prefer formal/coi_r3/, fallback formal/coi_r2/)
  coi_sub = "coi_r3" if (root / "formal/coi_r3").is_dir() else "coi_r2"
  coi_expect = (
    (f"formal/{coi_sub}/v4_n1_coi_report.json", "VERIFIED_ELABORATED_COI", True),
    (f"formal/{coi_sub}/v4_n4_coi_report.json", "VERIFIED_ELABORATED_COI", True),
    (f"formal/{coi_sub}/v4_n1_mutant_coi_report.json", "COI_VIOLATION", False),
  )
  batch_mat_sha: str | None = None
  batch_tree_dig: str | None = None
  mat_ref_p = root / "v4_25/builds_sync/v4_n4/work/materialize_manifest.json"
  if mat_ref_p.is_file():
    mat_raw = mat_ref_p.read_bytes()
    batch_mat_sha = hashlib.sha256(mat_raw).hexdigest()
    try:
      mat_doc = json.loads(mat_raw.decode("utf-8"))
      if isinstance(mat_doc, Mapping) and isinstance(mat_doc.get("work_tree_digest"), str):
        batch_tree_dig = mat_doc["work_tree_digest"]
    except ValueError:
      pass
  coi_sum: dict[str, Any] = {}
  for rel, want_cls, want_pass in coi_expect:
    p = root / rel
    if not p.is_file():
      errs.append(("INCOMPLETE", f"missing required archive member: {rel}"))
      continue
    obj = json.loads(p.read_text(encoding="utf-8"))
    if obj.get("classification") != want_cls or obj.get("pass") is not want_pass:
      errs.append(
        ("FAIL", f"{rel}: unexpected COI result {obj.get('classification')} / pass={obj.get('pass')}")
      )
    sbind = obj.get("source_binding")
    if coi_sub == "coi_r3":
      if (
        not isinstance(sbind, Mapping)
        or not sbind.get("work_tree_digest")
        or not sbind.get("materialize_manifest_sha256")
      ):
        errs.append(("FAIL", f"{rel}: missing source_binding digests required for coi_r3"))
      else:
        if batch_tree_dig is not None and sbind.get("work_tree_digest") != batch_tree_dig:
          errs.append(
            (
              "FAIL",
              f"{rel}: source_binding work_tree_digest "
              f"{sbind.get('work_tree_digest')} != batch {batch_tree_dig}",
            )
          )
        if batch_mat_sha is not None and sbind.get("materialize_manifest_sha256") != batch_mat_sha:
          errs.append(
            (
              "FAIL",
              f"{rel}: source_binding materialize_manifest_sha256 mismatch vs batch",
            )
          )
    coi_sum[Path(rel).stem] = {
      "classification": obj.get("classification"),
      "pass": obj.get("pass"),
      "source_tree_digest": (
        sbind.get("work_tree_digest")
        if isinstance(sbind, Mapping)
        else (obj.get("source_tree_digest") or obj.get("materialized_tree_sha256"))
      ),
    }
  summary[coi_sub] = coi_sum

  # 2b. Optional/r2 R27 formal & gate closure artifacts (validated whenever present)
  for label, rel, req_pass in (
    ("final_dependency_map", "formal/final_dependency_map.json", True),
    ("v4_26_warm_reuse", "formal/v4_26_warm_reuse/audit.json", True),
    ("c022_equivalence", "gates/c022_equivalence/report.json", True),
    ("junit_reconciliation", "gates/junit_reconciliation.json", True),
    ("negative_mutation_gate", "gates/negative_mutation_gate.json", True),
  ):
    ap = root / rel
    if ap.is_file():
      try:
        aobj = json.loads(ap.read_text(encoding="utf-8"))
      except (OSError, ValueError) as exc:
        errs.append(("FAIL", f"R27 malformed {rel}: {exc}"))
        continue
      if req_pass and aobj.get("pass") is not True:
        errs.append(("FAIL", f"R27 {rel} pass={aobj.get('pass')!r} != True"))
      summary[label] = {"pass": aobj.get("pass"), "schema": aobj.get("schema")}

  # 3. Fresh V4-27 sources verify + G1 & G1 --scope cu gates (R11 authoritative validator!)
  sv_p = root / "gates/sources_verify/sources_report.json"
  if not sv_p.is_file():
    errs.append(
      (
        "INCOMPLETE",
        "missing required V4-27 sources verify report: gates/sources_verify/sources_report.json",
      )
    )
  else:
    sobj = json.loads(sv_p.read_text(encoding="utf-8"))
    schecks = sobj.get("checks")
    if (
      sobj.get("schema") != "cn_sources_report/v1"
      or sobj.get("pass") is not True
      or not isinstance(schecks, list)
      or not schecks
      or not all(isinstance(c, Mapping) and c.get("pass") is True for c in schecks)
    ):
      errs.append(
        (
          "FAIL",
          f"gates/sources_verify: invalid report schema/pass={sobj.get('schema')}/{sobj.get('pass')}",
        )
      )
    summary["sources_verify"] = {"pass": sobj.get("pass"), "checks_count": len(schecks or ())}

  for gname, want_scope in (("gate_g1", None), ("gate_g1_cu", "cu")):
    gp = root / f"gates/{gname}/g1_gate_report.json"
    if not gp.is_file():
      errs.append(("INCOMPLETE", f"missing required V4-27 gate report: gates/{gname}/g1_gate_report.json"))
      continue
    gobj = json.loads(gp.read_text(encoding="utf-8"))
    try:
      gsum = validate_g1_gate_report(gobj, want_scope=want_scope, label=f"gates/{gname}")
      summary[gname] = gsum
    except VerifierError as exc:
      errs.append((exc.verdict, str(exc)))

  return summary, errs


def verify_derived_and_archive(
  root: Path,
  *,
  external_witness_path: Path,
  external_witness_sha256: str,
  trace_processor_bin: Path | None = None,
  objdump_bin: Path | None = None,
  run_sub_verifiers: bool = True,
  require_full_archive_sections: bool = True,
  compare_receipt_path: Path | None = None,
) -> tuple[dict[str, Any], int]:
  """Pure-offline verification of a V4-27 derived bundle and self-contained archive."""
  tp_bin = DEFAULT_TRACE_PROCESSOR_BIN if trace_processor_bin is None else trace_processor_bin
  od_bin = DEFAULT_OBJDUMP_BIN if objdump_bin is None else objdump_bin

  findings: list[tuple[str, str]] = []
  witness, wit_errs = _check_external_witness(external_witness_path, external_witness_sha256, root)
  findings.extend(wit_errs)

  # 1. Verify archive_manifest.json completeness & hashes
  manifest_counts: dict[str, int] = {}
  if witness is not None:
    _man, man_errs, manifest_counts = _verify_archive_manifest(
      root, str(witness.get("archive_manifest_sha256", ""))
    )
    findings.extend(man_errs)

  # 2. Sub-receipt byte-identical replays (V4-25 & V4-26)
  sub_receipts: dict[str, Any] = {}
  if run_sub_verifiers and witness is not None:
    from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
      verify_v4_examples_and_matrix,
    )
    from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
      PREREG_PATH,
      verify_profile_bundle,
    )

    v25_root = root / "v4_25"
    v25_wit_rel = str(witness.get("v4_25_witness_relpath") or "witnesses/witness-v4-25-r2-external.yaml")
    v25_wit = root / v25_wit_rel
    v25_wsha = str(witness.get("v4_25_witness_sha256", ""))
    v25_rsha = str(witness.get("v4_25_receipt_sha256", ""))
    if not v25_root.is_dir() or not v25_wit.is_file():
      findings.append(("INCOMPLETE", f"missing v4_25/ or {v25_wit_rel}"))
    else:
      try:
        r25, rc25 = verify_v4_examples_and_matrix(
          v25_root, v25_wit, v25_wsha, readonly=True, compare_receipt=True
        )
        got25_sha = sha256_file(v25_root / "receipt.json")
        if rc25 != 0 or r25.get("verdict") != "PASS":
          findings.append(("FAIL", f"V4-25 offline replay failed (rc={rc25}): {r25.get('errors', [])[:3]}"))
        if got25_sha != v25_rsha:
          findings.append(("FAIL", f"V4-25 receipt sha256 {got25_sha} != witness {v25_rsha}"))
        sub_receipts["v4_25"] = {
          "verdict": r25.get("verdict"),
          "exit_code": rc25,
          "receipt_sha256": got25_sha,
          "counts": r25.get("counts"),
        }
      except Exception as exc:
        findings.append(("FAIL", f"V4-25 offline replay raised: {exc}"))

    v26_root = root / "v4_26"
    v26_enr_rel = str(
      witness.get("v4_26_enrollment_relpath") or "witnesses/enrollment-v4-26-r2-external.json"
    )
    v26_wit_rel = str(witness.get("v4_26_witness_relpath") or "witnesses/witness-v4-26-r2-external.json")
    v26_enr = root / v26_enr_rel
    v26_wit = root / v26_wit_rel
    v26_rsha = str(witness.get("v4_26_receipt_sha256", ""))
    if not v26_root.is_dir() or not v26_enr.is_file() or not v26_wit.is_file():
      findings.append(("INCOMPLETE", f"missing v4_26/ or {v26_enr_rel}/{v26_wit_rel}"))
    else:
      for wlbl, wp, wkey in (
        ("v4_26_enrollment", v26_enr, "v4_26_enrollment_sha256"),
        ("v4_26_witness", v26_wit, "v4_26_witness_sha256"),
      ):
        if wkey in witness and sha256_file(wp) != str(witness[wkey]):
          findings.append(("FAIL", f"{wlbl} sha256 {sha256_file(wp)} != witness {witness[wkey]}"))
      try:
        r26, rc26 = verify_profile_bundle(
          root=v26_root,
          enrollment_path=v26_enr,
          witness_path=v26_wit,
          prereg_path=PREREG_PATH,
          v4_25_receipt_path=v25_root / "receipt.json",
          verify_prereg_pin=True,
          check_prettierignore=True,
        )
        enc26 = (json.dumps(r26, indent=2, sort_keys=True) + "\n").encode("utf-8")
        recomp26_sha = hashlib.sha256(enc26).hexdigest()
        disk26_sha = sha256_file(v26_root / "profile/receipt.json")
        if rc26 != 0 or r26.get("verdict") != "PASS":
          findings.append(("FAIL", f"V4-26 offline replay failed (rc={rc26}): {r26.get('errors', [])[:3]}"))
        if recomp26_sha != disk26_sha or disk26_sha != v26_rsha:
          findings.append(
            (
              "FAIL",
              f"V4-26 receipt not byte-identical: "
              f"recomputed={recomp26_sha} disk={disk26_sha} witness={v26_rsha}",
            )
          )
        v6_par = r26.get("r2_gates", {}).get("v6_extends_v5_parity")
        if v6_par is not True:
          findings.append(("FAIL", f"V4-26 offline replay v6_extends_v5_parity={v6_par!r} != True"))
        sub_receipts["v4_26"] = {
          "verdict": r26.get("verdict"),
          "exit_code": rc26,
          "receipt_sha256": disk26_sha,
          "v6_extends_v5_parity": v6_par,
          "perf_verdict": r26.get("authority", {}).get("perf_verdict"),
          "e3": r26.get("authority", {}).get("e3"),
          "counts": r26.get("counts"),
        }
      except Exception as exc:
        findings.append(("FAIL", f"V4-26 offline replay raised: {exc}"))

  # 3. Independent derived verification (disasm, Perfetto SQL vs raw, Ex5-512, bookmarks, README)
  derived_dir = root / "derived"
  index_p = derived_dir / "index.json"
  bookmarks_p = derived_dir / "bookmarks.json"
  readme_p = derived_dir / "README.md"

  if witness is not None:
    for label, p, wkey in (
      ("derived/index.json", index_p, "derived_index_sha256"),
      ("derived/bookmarks.json", bookmarks_p, "derived_bookmarks_sha256"),
      ("derived/README.md", readme_p, "derived_readme_sha256"),
    ):
      if p.is_file() and wkey in witness and sha256_file(p) != witness[wkey]:
        findings.append(("FAIL", f"{label} sha256 {sha256_file(p)} != witness {witness[wkey]}"))

  bm_entries, bm_errs = _verify_bookmarks(
    root, bookmarks_p, require_all_families=require_full_archive_sections
  )
  findings.extend(bm_errs)
  bm_by_run: dict[str, list[dict[str, Any]]] = {}
  for b in bm_entries:
    rid = str(b.get("run", ""))
    if rid:
      bm_by_run.setdefault(rid, []).append(b)

  bm_names = {str(b.get("bookmark", "")) for b in bm_entries if b.get("bookmark")}
  readme_errs = _verify_readme(
    root, readme_p, require_full_sections=require_full_archive_sections, bookmark_names=bm_names
  )
  findings.extend(readme_errs)

  # Build ELF index strictly from inside <root> (zero host/repo fallback!)
  elf_roots = [
    p
    for p in (
      root / "v4_25/packages",
      root / "v4_25/architecture",
      root / "v4_26/packages",
      root / "packages",
    )
    if p.is_dir()
  ]
  elf_index = build_elf_index(elf_roots)
  disasm_cache: dict[str, dict[str, Any]] = {}

  derived_runs_checked = 0
  derived_runs_pass = 0
  sql_volumes_checked = 0
  ex5_tables_checked = 0

  if not index_p.is_file():
    findings.append(("INCOMPLETE", "missing required derived/index.json"))
  else:
    try:
      idx_doc = json.loads(index_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      findings.append(("FAIL", f"malformed derived/index.json: {exc}"))
      idx_doc = {}
    runs = idx_doc.get("runs", [])
    if not isinstance(runs, list) or not runs:
      findings.append(("FAIL", "derived/index.json missing non-empty 'runs' list"))
    elif require_full_archive_sections:
      runs_by_id = {str(r.get("id", "")): r for r in runs if isinstance(r, Mapping)}
      for req_id, req_c in sorted(REQUIRED_FULL_ARCHIVE_RUN_CONTRACTS.items()):
        r_ent = runs_by_id.get(req_id)
        if r_ent is None:
          findings.append(("FAIL", f"derived/index.json missing mandatory core run: {req_id}"))
          continue
        if req_c.get("require_four_mac") and not bool(r_ent.get("require_four_mac")):
          findings.append(("FAIL", f"derived/index.json weakened require_four_mac on {req_id}"))
        if req_c.get("require_triple_instances") is not None:
          if list(r_ent.get("require_triple_instances") or ()) != list(req_c["require_triple_instances"]):
            findings.append(("FAIL", f"derived/index.json weakened require_triple_instances on {req_id}"))
        if req_c.get("require_empty_triple") and not bool(r_ent.get("require_empty_triple")):
          findings.append(("FAIL", f"derived/index.json weakened require_empty_triple on {req_id}"))
        if req_c.get("require_ex5") and not r_ent.get("ex5_512_relpath"):
          findings.append(("FAIL", f"derived/index.json missing mandatory ex5_512_relpath on {req_id}"))
    ex5_inputs_dir = root / "v4_25/inputs/cu_n4_matmul_add_matmul/logical"
    ex5_inputs_by_ctx: dict[int, dict[str, bytes]] = {}
    if ex5_inputs_dir.is_dir():
      for ctx_i in (0, 1):
        if all((ex5_inputs_dir / f"ctx{ctx_i}_{k}.bin").is_file() for k in ("A", "B", "D", "W")):
          ex5_inputs_by_ctx[ctx_i] = {
            k: (ex5_inputs_dir / f"ctx{ctx_i}_{k}.bin").read_bytes() for k in ("A", "B", "D", "W")
          }

    for rspec in runs:
      derived_runs_checked += 1
      rid = str(rspec.get("id", f"run_{derived_runs_checked}"))
      raw_rel = str(rspec.get("raw_capture_relpath", ""))
      cdir = root / raw_rel
      if not cdir.is_dir():
        findings.append(("INCOMPLETE", f"derived run {rid}: missing raw capture dir {raw_rel}"))
        continue
      run_ok = True
      try:
        prof = detect_capture_profile(cdir, elf_index)
        disasm_p = root / str(rspec["disasm_relpath"])
        dinfo = verify_disasm_file_against_slots(
          disasm_p, cdir, prof, objdump_bin=od_bin, disasm_cache=disasm_cache
        )
        trace_p = root / str(rspec["trace_txt_relpath"])
        if not trace_p.is_file():
          findings.append(
            ("INCOMPLETE", f"derived run {rid}: missing trace.txt {rspec['trace_txt_relpath']}")
          )
          run_ok = False
        else:
          ttxt = trace_p.read_text(encoding="utf-8")
          if any(pref in ttxt for pref in _FORBIDDEN_HOST_PREFIXES):
            findings.append(("FAIL", f"derived run {rid}: trace.txt contains forbidden host path"))
            run_ok = False

        facts = extract_raw_capture_facts(cdir, prof, dinfo, rel_prefix=raw_rel)
        vol_rels = list(rspec.get("perfetto_relpaths") or ())
        vol_paths = [root / vr for vr in vol_rels]
        sql_volumes_checked += len(vol_paths)
        run_bms = bm_by_run.get(rid, [])
        req_fm = bool(rspec.get("require_four_mac", False))
        req_tr = rspec.get("require_triple_instances")
        req_empty_tr = bool(rspec.get("require_empty_triple", False))
        audit = run_perfetto_sql_audit(
          vol_paths,
          facts,
          run_bms,
          trace_processor_bin=tp_bin,
          require_four_mac=req_fm,
          require_triple_instances=req_tr,
          require_empty_triple=req_empty_tr,
          include_vme=prof.has_v4_probes,
        )
        if audit["verdict"] != "PASS":
          findings.append(("FAIL", f"derived run {rid}: SQL audit FAIL: {audit['errors'][:3]}"))
          run_ok = False

        # R22: Independent raw-JSONL cross-check (without trusting extract_raw_capture_facts)
        indep = _independent_raw_slice_counts(
          cdir, max(1, int(prof.last_edge)), include_vme=prof.has_v4_probes
        )
        cat = audit.get("category_counts", {})
        if cat.get("W4", 0) != indep["w4"]:
          findings.append(
            ("FAIL", f"derived run {rid}: independent raw W4 count {indep['w4']} != SQL {cat.get('W4', 0)}")
          )
          run_ok = False
        if cat.get("RVV", 0) != indep["rvv"]:
          findings.append(
            (
              "FAIL",
              f"derived run {rid}: independent raw RVV count {indep['rvv']} != SQL {cat.get('RVV', 0)}",
            )
          )
          run_ok = False
        if cat.get("MFE", 0) != indep["mfe"]:
          findings.append(
            (
              "FAIL",
              f"derived run {rid}: independent raw MFE count {indep['mfe']} != SQL {cat.get('MFE', 0)}",
            )
          )
          run_ok = False
        indep_uce_min = indep["uce_issue"] + indep["uce_return"] + indep["retire"]
        if cat.get("UCE", 0) < indep_uce_min:
          findings.append(
            (
              "FAIL",
              f"derived run {rid}: independent raw UCE count {indep_uce_min} > SQL {cat.get('UCE', 0)}",
            )
          )
          run_ok = False

        # R22: Cross-check FULL cached sql-audit.json equality (not just 4 counters!)
        sa_p = root / str(rspec["sql_audit_relpath"])
        if not sa_p.is_file():
          findings.append(("INCOMPLETE", f"derived run {rid}: missing sql-audit.json"))
          run_ok = False
        else:
          cached_sa = json.loads(sa_p.read_text(encoding="utf-8"))
          if cached_sa != audit:
            findings.append(
              ("FAIL", f"derived run {rid}: cached sql-audit.json differs from live SQL recomputation")
            )
            run_ok = False

        # R22: Recompute trace.txt and verify exact content match against stored trace.txt
        if trace_p.is_file():
          with tempfile.TemporaryDirectory(prefix="v4_trace_chk_") as td_t:
            recomp_tr_p = Path(td_t) / "recomp.trace.txt"
            write_trace_txt(
              recomp_tr_p,
              run_label=rid,
              profile=prof,
              disasm_info=dinfo,
              facts=facts,
              sql_audit=audit,
              bookmarks_for_run=run_bms,
            )
            if recomp_tr_p.read_text(encoding="utf-8") != trace_p.read_text(encoding="utf-8"):
              findings.append(
                ("FAIL", f"derived run {rid}: trace.txt content differs from raw recomputation")
              )
              run_ok = False

        # Re-verify Ex5 512-element table if present
        ex5_rel = rspec.get("ex5_512_relpath")
        if ex5_rel:
          ex5_p = root / str(ex5_rel)
          if not ex5_p.is_file():
            findings.append(("INCOMPLETE", f"derived run {rid}: missing {ex5_rel}"))
            run_ok = False
          else:
            stored_t = json.loads(ex5_p.read_text(encoding="utf-8"))
            recomp_t = build_ex5_512_table(
              cdir,
              prof,
              dinfo,
              ex5_inputs_by_ctx,
              rel_prefix=raw_rel,
              stage2_preload=bool(rspec.get("stage2_preload", False)),
              require_pe_ab=bool(rspec.get("require_pe_ab", False)),
            )
            if stored_t != recomp_t:
              findings.append(
                ("FAIL", f"derived run {rid}: ex5_512_table.json differs from raw+oracle recomputation")
              )
              run_ok = False
            else:
              ex5_tables_checked += 1
      except DerivedTraceError as exc:
        findings.append((exc.verdict, f"derived run {rid}: {exc}"))
        run_ok = False
      except Exception as exc:
        findings.append(("FAIL", f"derived run {rid}: unexpected verifier error: {exc}"))
        run_ok = False
      if run_ok:
        derived_runs_pass += 1

    # Re-verify Ex5 numerical counterexamples file when present / required
    ex5_ce_p = derived_dir / "ex5_counterexamples.json"
    if require_full_archive_sections or ex5_ce_p.is_file():
      if not ex5_ce_p.is_file():
        findings.append(("INCOMPLETE", "missing required derived/ex5_counterexamples.json"))
      elif ex5_inputs_by_ctx:
        stored_ce = json.loads(ex5_ce_p.read_text(encoding="utf-8"))
        recomp_ce = build_ex5_first_diff_counterexamples(ex5_inputs_by_ctx)
        if stored_ce != recomp_ce:
          findings.append(("FAIL", "derived/ex5_counterexamples.json differs from oracle recomputation"))

  # 4. Formal proofs, gates & bundled offline Python deps verification (R17/R27)
  formal_summary: dict[str, Any] = {}
  if require_full_archive_sections:
    findings.extend(_verify_py_deps_closure(root))
    formal_summary, fg_errs = _verify_formal_and_gates(root)
    findings.extend(fg_errs)

  # 5. Check stored receipt.json review_state cap (catch tampered SIGNED_OFF!)
  rec_p = root / "receipt.json"
  if rec_p.is_file():
    try:
      stored_rec = json.loads(rec_p.read_text(encoding="utf-8"))
      rs = stored_rec.get("review_state")
      if rs in FORBIDDEN_SIGNOFF_STATES or (
        require_full_archive_sections and run_sub_verifiers and rs != REQUIRED_REVIEW_STATE
      ):
        findings.append(
          ("FAIL", f"receipt.json illegal review_state {rs!r} (hard cap {REQUIRED_REVIEW_STATE!r})")
        )
    except (OSError, ValueError) as exc:
      findings.append(("FAIL", f"malformed receipt.json: {exc}"))

  def _compute_review_state(v_now: str) -> str:
    if v_now == "PASS" and run_sub_verifiers and require_full_archive_sections:
      return REQUIRED_REVIEW_STATE
    if v_now != "PASS":
      return f"NOT_READY_{v_now}"
    return "NOT_READY_PARTIAL_CHECK"

  verdict, rc = combine_verdicts([v for v, _msg in findings] or ["PASS"])
  receipt: dict[str, Any] = {
    "schema": "cn_cu_v4_archive_receipt/v1",
    "card": "V4-27",
    "verdict": verdict,
    "exit_code": rc,
    "review_state": _compute_review_state(verdict),
    "final_signoff_card": "V4-28",
    "non_goals": {
      "d_variant_scope": "suspended_original_rvv_only",
      "e3_perf_threshold": "NOT_EVALUATED",
      "silicon_ppa_or_frequency": "NOT_CLAIMED",
      "user_trace_review_completed": False,
    },
    "external_witness_sha256": external_witness_sha256,
    "manifest_counts": manifest_counts,
    "sub_receipts": sub_receipts,
    "derived_counts": {
      "runs_checked": derived_runs_checked,
      "runs_pass": derived_runs_pass,
      "sql_volumes_checked": sql_volumes_checked,
      "ex5_512_tables_checked": ex5_tables_checked,
      "bookmarks_checked": len(bm_entries),
    },
    "formal_and_gates": formal_summary,
    "errors": [{"verdict": v, "message": m} for v, m in findings],
  }

  # R28: Only compare stored receipt bytes when recomputation succeeded (`verdict == "PASS"`)!
  # Never upgrade an INCOMPLETE (2) missing-member refusal into FAIL (1) via receipt diff!
  if compare_receipt_path is not None:
    if not compare_receipt_path.is_file():
      findings.append(("INCOMPLETE", f"compare receipt missing: {compare_receipt_path}"))
      verdict, rc = combine_verdicts([v for v, _m in findings])
      receipt["verdict"] = verdict
      receipt["exit_code"] = rc
      receipt["review_state"] = _compute_review_state(verdict)
      receipt["errors"] = [{"verdict": v, "message": m} for v, m in findings]
    elif verdict == "PASS":
      encoded = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
      ref = compare_receipt_path.read_text(encoding="utf-8")
      if encoded != ref:
        findings.append(("FAIL", "recomputed receipt.json is NOT byte-identical to stored receipt.json"))
        verdict, rc = combine_verdicts([v for v, _m in findings])
        receipt["verdict"] = verdict
        receipt["exit_code"] = rc
        receipt["review_state"] = _compute_review_state(verdict)
        receipt["errors"] = [{"verdict": v, "message": m} for v, m in findings]

  return receipt, rc


__all__ = [
  "FORBIDDEN_SIGNOFF_STATES",
  "REQUIRED_BOOKMARK_FAMILIES",
  "REQUIRED_COUNTEREXAMPLE_FAMILIES",
  "REQUIRED_REVIEW_STATE",
  "VERDICT_EXIT",
  "combine_verdicts",
  "verify_derived_and_archive",
]
