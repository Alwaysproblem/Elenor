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

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_bookmark_check import (
  REQUIRED_BOOKMARK_FAMILIES,
  REQUIRED_COUNTEREXAMPLE_FAMILIES,
  verify_bookmarks_semantics,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_contracts import (
  CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
  OFFICIAL_ARCHIVE_RUN_CONTRACTS,
  reconcile_uce_e2_and_retires,
  validate_full_archive_run_roster,
  verify_lmd_adjacent_counterexample,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_OBJDUMP_BIN,
  DEFAULT_TRACE_PROCESSOR_BIN,
  DerivedTraceError,
  _extract_owners_and_slots,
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
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import extract_elf32_text_bytes

VERDICT_EXIT: dict[str, int] = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}
EXIT_TO_VERDICT: dict[int, str] = {rc: v for v, rc in VERDICT_EXIT.items()}
VERDICT_PRIORITY: dict[str, int] = {"input_error": 1, "FAIL": 2, "INCOMPLETE": 3, "PASS": 4}
REQUIRED_REVIEW_STATE = "READY_FOR_USER_TRACE_REVIEW"
FORBIDDEN_SIGNOFF_STATES = frozenset({"ACCEPTED", "APPROVED", "SIGNED_OFF", "FINAL_ACCEPTED"})
REQUIRED_README_BOOKMARKS: tuple[str, ...] = (
  "FOUR_MAC",
  "FOUR_MAC_PARTIAL_GRANT",
  "LMD/0",
  "LMD/3",
  "LMD_STITCHED_ONLY",
  "LMD_DELAYED_DRAIN_AM0_WAIT",
  "END_SCOPE/baseline",
  "END_SCOPE/disjoint_p_delayed",
  "END_SCOPE/peer_ctx1_move_delayed",
  "END_SCOPE_HELD",
  "LAST_USE",
  "LAST_USE_EX5_MID_PHASE_NO_RELEASE",
  "LAST_USE_WHOLE_TASK_CONTROL",
  "LAST_USE_WHOLE_TASK_PEER_OPEN",
  "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim",
  "LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim",
  "CANCEL_REUSE",
  "CANCEL_LATE_ECHO_REJECTED",
  "Y_VISIBLE",
  "Y_VISIBLE_ACK_DELAYED",
)
# Mandatory exact 108-run archive roster & non-weakening assertion contracts (R29 / CONCERN-3)
REQUIRED_FULL_ARCHIVE_RUN_CONTRACTS: dict[str, dict[str, Any]] = OFFICIAL_ARCHIVE_RUN_CONTRACTS
_RE_MD_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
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


def _sub_verifier_verdict(rec: Mapping[str, Any], rc: int) -> str:
  """Preserve exact Plan §9.3 sub-verifier verdict without upgrading INCOMPLETE or downgrading 3."""
  cands: list[str] = []
  raw_v = rec.get("verdict")
  if isinstance(raw_v, str) and raw_v in VERDICT_PRIORITY:
    cands.append(raw_v)
  else:
    cands.append("FAIL")
  if rc in EXIT_TO_VERDICT:
    cands.append(EXIT_TO_VERDICT[rc])
  else:
    cands.append("FAIL")
  return combine_verdicts(cands)[0]


def _exc_to_verdict(exc: BaseException, *, default: str = "FAIL") -> str:
  """Extract structured Plan §9.3 verdict from sub-verifier exceptions without flattening."""
  for attr in ("verdict", "code"):
    val = getattr(exc, attr, None)
    if isinstance(val, str) and val in VERDICT_PRIORITY:
      return val
  return default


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
  root: Path,
  bookmarks_path: Path,
  *,
  require_all_families: bool = True,
  trace_processor_bin: Path | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
  return verify_bookmarks_semantics(
    root, bookmarks_path, require_all_families=require_all_families, trace_processor_bin=trace_processor_bin
  )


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
  capture_dir: Path,
  last_edge: int,
  *,
  instances: int,
  include_vme: bool,
  rel_prefix: str = "",
  slot_elf: Mapping[str, tuple[bytes, int]] | None = None,
  slot_by_owner: Mapping[tuple[int, int], str] | None = None,
) -> dict[str, Any]:
  """R29: Independent raw-JSONL verifier & slice counter (never calls `extract_raw_capture_facts`)."""
  passive = capture_dir / "passive"
  probe = passive / "probe"
  uce_rec = reconcile_uce_e2_and_retires(
    capture_dir,
    instances=instances,
    last_edge=last_edge,
    has_v4_probes=include_vme,
    rel_prefix=rel_prefix or capture_dir.name,
    require_uce_stream_for_v4=True,
    slot_elf=slot_elf,
    slot_by_owner=slot_by_owner,
  )
  uc = uce_rec["counts"]
  counts: dict[str, Any] = {
    "has_uce_stream": uce_rec["has_uce_stream"],
    "stream_class": uce_rec["stream_class"],
    "uce_issue": int(uc["uce_issue"]),
    "uce_return": int(uc["uce_return"]),
    "uce_e2": int(uc["uce_e2_total"]),
    "uce_e2_from_side_n1": int(uc["uce_e2_from_side_n1"]),
    "uce_e2_cross_checked_multi": int(uc["uce_e2_cross_checked_multi"]),
    "retire": int(uc["retire_total"]),
    "retire_pre_reset": int(uc["retire_pre_reset"]),
    "retire_post_reset": int(uc["retire_post_reset"]),
    "uce_stall_l0": int(uc["uce_stall_l0"]),
    "uce_total": int(
      uc["uce_issue"] + uc["uce_return"] + uc["uce_e2_total"] + uc["retire_total"] + uc["uce_stall_l0"]
    ),
    "cancelled_unretired_ops": int(uc["cancelled_unretired_ops"]),
    "w4": 0,
    "rvv": 0,
    "mfe": 0,
  }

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
  from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import verify_r27_formal_and_gates

  return verify_r27_formal_and_gates(root)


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
    from pipeline_validator.cosim.run import CosimInputError

    v25_root = root / "v4_25"
    v25_wit_rel = str(witness.get("v4_25_witness_relpath") or "witnesses/witness-v4-25-r2-external.yaml")
    v25_wit = root / v25_wit_rel
    v25_wsha = str(witness.get("v4_25_witness_sha256", ""))
    v25_rsha = str(witness.get("v4_25_receipt_sha256", ""))
    if v25_root.is_symlink() or v25_wit.is_symlink():
      findings.append(("input_error", f"symlink forbidden for v4_25/ or {v25_wit_rel}"))
    elif not v25_root.is_dir() or not v25_wit.is_file():
      findings.append(("INCOMPLETE", f"missing v4_25/ or {v25_wit_rel}"))
    else:
      v25_rec_p = v25_root / "receipt.json"
      got25_sha: str | None = None
      if v25_rec_p.is_symlink():
        findings.append(("input_error", f"V4-25 receipt symlink forbidden: {v25_rec_p}"))
      elif not v25_rec_p.is_file():
        findings.append(("INCOMPLETE", f"missing V4-25 receipt: {v25_rec_p}"))
      else:
        got25_sha = sha256_file(v25_rec_p)
        if got25_sha != v25_rsha:
          findings.append(("FAIL", f"V4-25 receipt sha256 {got25_sha} != witness {v25_rsha}"))
      try:
        r25, rc25 = verify_v4_examples_and_matrix(
          v25_root, v25_wit, v25_wsha, readonly=True, compare_receipt=True
        )
        sub_v25 = _sub_verifier_verdict(r25, rc25)
        if sub_v25 != "PASS":
          findings.append(
            (sub_v25, f"V4-25 offline replay {sub_v25} (rc={rc25}): {r25.get('errors', [])[:3]}")
          )
        sub_receipts["v4_25"] = {
          "verdict": r25.get("verdict"),
          "exit_code": rc25,
          "receipt_sha256": got25_sha,
          "counts": r25.get("counts"),
        }
      except Exception as exc:
        exc_v25 = (
          "input_error" if isinstance(exc, CosimInputError) else _exc_to_verdict(exc, default="FAIL")
        )
        findings.append((exc_v25, f"V4-25 offline replay raised ({exc_v25}): {exc}"))
        sub_receipts["v4_25"] = {
          "verdict": exc_v25,
          "exit_code": VERDICT_EXIT[exc_v25],
          "receipt_sha256": got25_sha,
          "counts": None,
        }

    v26_root = root / "v4_26"
    v26_enr_rel = str(
      witness.get("v4_26_enrollment_relpath") or "witnesses/enrollment-v4-26-r2-external.json"
    )
    v26_wit_rel = str(witness.get("v4_26_witness_relpath") or "witnesses/witness-v4-26-r2-external.json")
    v26_enr = root / v26_enr_rel
    v26_wit = root / v26_wit_rel
    v26_rsha = str(witness.get("v4_26_receipt_sha256", ""))
    if v26_root.is_symlink() or v26_enr.is_symlink() or v26_wit.is_symlink():
      findings.append(("input_error", f"symlink forbidden for v4_26/ or {v26_enr_rel}/{v26_wit_rel}"))
    elif not v26_root.is_dir() or not v26_enr.is_file() or not v26_wit.is_file():
      findings.append(("INCOMPLETE", f"missing v4_26/ or {v26_enr_rel}/{v26_wit_rel}"))
    else:
      for wlbl, wp, wkey in (
        ("v4_26_enrollment", v26_enr, "v4_26_enrollment_sha256"),
        ("v4_26_witness", v26_wit, "v4_26_witness_sha256"),
      ):
        if wkey in witness and sha256_file(wp) != str(witness[wkey]):
          findings.append(("FAIL", f"{wlbl} sha256 {sha256_file(wp)} != witness {witness[wkey]}"))
      v26_rec_p = v26_root / "profile/receipt.json"
      disk26_sha: str | None = None
      if v26_rec_p.is_symlink():
        findings.append(("input_error", f"V4-26 receipt symlink forbidden: {v26_rec_p}"))
      elif not v26_rec_p.is_file():
        findings.append(("INCOMPLETE", f"missing V4-26 receipt: {v26_rec_p}"))
      else:
        disk26_sha = sha256_file(v26_rec_p)
        if disk26_sha != v26_rsha:
          findings.append(("FAIL", f"V4-26 receipt sha256 {disk26_sha} != witness {v26_rsha}"))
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
        sub_v26 = _sub_verifier_verdict(r26, rc26)
        r2_gates = r26.get("r2_gates")
        v6_par = r2_gates.get("v6_extends_v5_parity") if isinstance(r2_gates, Mapping) else None
        if sub_v26 != "PASS":
          findings.append(
            (sub_v26, f"V4-26 offline replay {sub_v26} (rc={rc26}): {r26.get('errors', [])[:3]}")
          )
        else:
          enc26 = (json.dumps(r26, indent=2, sort_keys=True) + "\n").encode("utf-8")
          recomp26_sha = hashlib.sha256(enc26).hexdigest()
          if disk26_sha is not None and recomp26_sha != disk26_sha:
            findings.append(
              (
                "FAIL",
                f"V4-26 receipt not byte-identical: "
                f"recomputed={recomp26_sha} disk={disk26_sha} witness={v26_rsha}",
              )
            )
        if (sub_v26 == "PASS" or isinstance(r2_gates, Mapping)) and v6_par is not True:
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
        exc_v26 = (
          "input_error" if isinstance(exc, CosimInputError) else _exc_to_verdict(exc, default="FAIL")
        )
        findings.append((exc_v26, f"V4-26 offline replay raised ({exc_v26}): {exc}"))
        sub_receipts["v4_26"] = {
          "verdict": exc_v26,
          "exit_code": VERDICT_EXIT[exc_v26],
          "receipt_sha256": disk26_sha,
          "v6_extends_v5_parity": None,
          "perf_verdict": None,
          "e3": None,
          "counts": None,
        }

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
    root, bookmarks_p, require_all_families=require_full_archive_sections, trace_processor_bin=tp_bin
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
      findings.extend(validate_full_archive_run_roster(runs, index_doc=idx_doc))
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

        # R29: Independent raw-JSONL cross-check (without trusting extract_raw_capture_facts)
        try:
          indep_slot_elf = (
            {sl: extract_elf32_text_bytes(entry.elf_path) for sl, entry in prof.slots.items()}
            if (prof.has_v4_probes and prof.slots)
            else None
          )
          _ind_ow, _ind_lo16, indep_slot_by_owner = _extract_owners_and_slots(cdir, prof, dinfo)
          indep = _independent_raw_slice_counts(
            cdir,
            max(1, int(prof.last_edge)),
            instances=prof.instances,
            include_vme=prof.has_v4_probes,
            rel_prefix=raw_rel,
            slot_elf=indep_slot_elf,
            slot_by_owner=indep_slot_by_owner if indep_slot_elf is not None else None,
          )
        except CaptureError as exc:
          raise DerivedTraceError(exc.verdict, str(exc)) from exc
        except ValueError as exc:
          msg = str(exc)
          if msg.startswith("input_error:"):
            raise DerivedTraceError("input_error", msg[len("input_error:") :].strip()) from exc
          if msg.startswith("INCOMPLETE:"):
            raise DerivedTraceError("INCOMPLETE", msg[len("INCOMPLETE:") :].strip()) from exc
          raise DerivedTraceError(
            "FAIL", msg[len("FAIL:") :].strip() if msg.startswith("FAIL:") else msg
          ) from exc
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
        if cat.get("UCE", 0) != indep["uce_total"]:
          findings.append(
            (
              "FAIL",
              f"derived run {rid}: independent raw UCE count {indep['uce_total']} "
              f"(issue={indep['uce_issue']}, return={indep['uce_return']}, e2={indep['uce_e2']}, "
              f"retire={indep['retire']}, stall={indep['uce_stall_l0']}) != SQL {cat.get('UCE', 0)}",
            )
          )
          run_ok = False
        if require_full_archive_sections and rid in REQUIRED_FULL_ARCHIVE_RUN_CONTRACTS:
          want_uce = bool(REQUIRED_FULL_ARCHIVE_RUN_CONTRACTS[rid]["has_uce_stream"])
          if bool(indep["has_uce_stream"]) != want_uce:
            findings.append(
              (
                "FAIL",
                f"derived run {rid}: raw UCE stream presence "
                f"{indep['has_uce_stream']} != contract {want_uce}",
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

    # R29: Independently verify controlled adjacent-cycle LMD counterexample when present
    lmd_adj_p = root / CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH
    if lmd_adj_p.is_file():
      findings.extend(verify_lmd_adjacent_counterexample(root, lmd_adj_p, trace_processor_bin=tp_bin))

  # 4. Formal proofs, gates & bundled offline Python deps verification (R17/R27)
  formal_summary: dict[str, Any] = {}
  if require_full_archive_sections:
    findings.extend(_verify_py_deps_closure(root))
    formal_summary, fg_errs = _verify_formal_and_gates(root)
    findings.extend(fg_errs)

  # 5. Check stored receipt.json review_state cap (catch tampered SIGNED_OFF!)
  rec_p = root / "receipt.json"
  if rec_p.is_symlink():
    findings.append(("input_error", f"receipt.json symlink forbidden: {rec_p}"))
  elif rec_p.is_file():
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
    if compare_receipt_path.is_symlink():
      findings.append(("input_error", f"compare receipt symlink forbidden: {compare_receipt_path}"))
      verdict, rc = combine_verdicts([v for v, _m in findings])
      receipt["verdict"] = verdict
      receipt["exit_code"] = rc
      receipt["review_state"] = _compute_review_state(verdict)
      receipt["errors"] = [{"verdict": v, "message": m} for v, m in findings]
    elif not compare_receipt_path.is_file():
      findings.append(("INCOMPLETE", f"compare receipt missing: {compare_receipt_path}"))
      verdict, rc = combine_verdicts([v for v, _m in findings])
      receipt["verdict"] = verdict
      receipt["exit_code"] = rc
      receipt["review_state"] = _compute_review_state(verdict)
      receipt["errors"] = [{"verdict": v, "message": m} for v, m in findings]
    elif verdict == "PASS":
      encoded = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
      if compare_receipt_path.read_bytes() != encoded.encode("utf-8"):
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
