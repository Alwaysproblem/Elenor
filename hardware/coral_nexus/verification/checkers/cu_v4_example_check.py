"""V4-18: Independent reusable checkers for cn_cu_setup_policy/v4 formal examples (Ex1..Ex5).

Never dispatches by kernel name and never trusts report.json as ground truth:
1. `verify_slot_disasm_zero_unknown`: disassembles both linked A/B ELFs through pinned
   `llvm-objdump -d | zvt_disasm.py`, verifying 0 `<unknown>`, 100% `.text` word-by-word coverage,
   and allocator-backed Nexus/CU CSR friendly names on every `0x7c0..0x7ff` CSR instruction.
2. `verify_pure_vector_zero_matrix`: verifies pure-RVV `task_pairs=0` runs have zero VME grants,
   zero L/M/D events, zero `vme_flags`, exact inbound/outbound MFE bytes, exact 1-to-1 paired
   `rvv_falu_uop.jsonl` active elements, and optional genuine dual-Context temporal overlap.
3. `verify_dual_block_matmul_a_sharing`: verifies full-width dual-block v4 matmul with single-move
   and single-L1-read shared A, exact per-chain MACs decoded via `slot_elf[rel_pc - 4]` `SELECT`
   instructions, 2 distinct physical VME instances per owner (4 distinct in `dual`), `valid_lanes`
   full width on every MAC, zero FP/non-FP identity post-op (`rvv_falu_uop` + `w4_payload` + DAG),
   and strict v4-only package provenance (forbidding legacy v1/v2/v3/cs1 substitution).
"""

from __future__ import annotations

import json
import re
import resource
import struct
import subprocess
import sys
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import (
  _build_owner_maps,
  _load_probe_context,
  _parse_int_or_hex,
  _resolve_e2_op,
  _resolve_owner,
  _slot_policies_and_bases,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  W1_TILE_GLOBAL_KINDS,
  iter_v4_probe_stream,
)
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import _FRAME_CPU_BASE
from hardware.coral_nexus.verification.checkers.cu_v4_w4_evidence import W4CompletedTxn, verify_w4_capture
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  _UOP_HEADER_KEYS,
  _UOP_ROW_KEYS,
  _UOP_TRAILER_KEYS,
  FALU_CMP,
  FALU_CVT,
  FALU_FMA,
  FALU_TBL,
  FALU_UOP_SCHEMA,
)
from pipeline_validator.cosim.cu_launch import V4Launch
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.instruction_coverage import decode_form
from pipeline_validator.package.seal import elf_exec_symbols

_SCRIPTS_DIR = REPO_ROOT / "hardware/coral_nexus/scripts"
_OBJDUMP_BIN = (
  REPO_ROOT / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin/llvm-objdump"
)
_RE_OBJ_WORD = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(.*)$")
_SYSTEM_OPCODE = 0x73
_CSR_FUNCT3 = frozenset({1, 2, 3, 5, 6, 7})


def _load_zvt_disasm() -> Any:
  sdir = str(_SCRIPTS_DIR)
  if sdir not in sys.path:
    sys.path.insert(0, sdir)
  import zvt_disasm

  return zvt_disasm


def _extract_elf32_text(elf_bytes: bytes) -> tuple[int, bytes]:
  """Extract `(sh_addr, section_bytes)` for the `.text` section of an ELF32 little-endian image."""
  if len(elf_bytes) < 52 or elf_bytes[:4] != b"\x7fELF" or elf_bytes[4] != 1 or elf_bytes[5] != 1:
    fail("not a valid ELF32 little-endian image")
  e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<IIHHHHHH", elf_bytes, 32)
  if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
    fail("ELF32 image missing section headers")
  str_hdr = e_shoff + e_shstrndx * e_shentsize
  _, _, _, _, str_off, str_size = struct.unpack_from("<IIIIII", elf_bytes, str_hdr)
  strtab = elf_bytes[str_off : str_off + str_size]
  for i in range(e_shnum):
    off = e_shoff + i * e_shentsize
    sh_name, _sh_type, _sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from(
      "<IIIIII", elf_bytes, off
    )
    end = strtab.find(b"\x00", sh_name)
    name = strtab[sh_name:end].decode("ascii", errors="replace")
    if name == ".text":
      return sh_addr, elf_bytes[sh_offset : sh_offset + sh_size]
  fail("ELF32 image missing .text section")


def verify_slot_disasm_zero_unknown(
  release_dir: Path, slots: Sequence[str] = ("A", "B"), *, objdump_bin: Path | None = None
) -> dict[str, Any]:
  """Disassemble linked slot ELFs with pinned `llvm-objdump -d | zvt_disasm.py` and verify coverage.

  Enforces Plan §6.2 item 4:
  - ZERO `<unknown>` occurrences anywhere in the completed disassembly;
  - 100% of `.text` 32-bit machine words appear at exact matching addresses and raw hex words;
  - Every `0x7c0..0x7ff` Nexus/CU CSR instruction displays its allocator-derived friendly name.
  """
  tool = _OBJDUMP_BIN if objdump_bin is None else objdump_bin
  if not tool.is_file():
    raise CaptureError("INCOMPLETE", f"pinned llvm-objdump not found at {tool}")
  zvt = _load_zvt_disasm()
  csr_map: dict[int, str] = zvt.nexus_csr_names()

  results: dict[str, Any] = {}
  for slot in slots:
    elf_path = release_dir / slot / "image.elf"
    if not elf_path.is_file():
      raise CaptureError("INCOMPLETE", f"missing slot ELF: {elf_path}")
    elf_bytes = elf_path.read_bytes()
    text_base, text_bytes = _extract_elf32_text(elf_bytes)
    if len(text_bytes) == 0 or len(text_bytes) % 4 != 0:
      fail(f"slot {slot}: invalid .text length {len(text_bytes)}")

    proc = subprocess.run([str(tool), "-d", str(elf_path)], check=False, capture_output=True, text=True)
    if proc.returncode != 0:
      fail(f"slot {slot}: llvm-objdump failed (rc={proc.returncode}): {proc.stderr.strip()}")
    disasm = zvt.complete(proc.stdout)
    if "<unknown>" in disasm:
      bad_lines = [ln for ln in disasm.splitlines() if "<unknown>" in ln]
      fail(f"slot {slot}: disassembly contains {len(bad_lines)} <unknown> line(s): {bad_lines[:3]}")

    by_addr: dict[int, tuple[int, str]] = {}
    for line in disasm.splitlines():
      m = _RE_OBJ_WORD.match(line)
      if m is not None:
        by_addr[int(m.group(1), 16)] = (int(m.group(2), 16), m.group(3))

    n_words = len(text_bytes) // 4
    nexus_csr_count = 0
    for idx in range(n_words):
      addr = text_base + 4 * idx
      word = struct.unpack_from("<I", text_bytes, 4 * idx)[0]
      obs = by_addr.get(addr)
      if obs is None:
        fail(f"slot {slot}: .text address 0x{addr:x} missing from disassembly")
      obs_word, obs_rest = obs
      if obs_word != word:
        fail(f"slot {slot}: .text word mismatch at 0x{addr:x}: disasm 0x{obs_word:08x} != elf 0x{word:08x}")
      if (word & 0x7F) == _SYSTEM_OPCODE and ((word >> 12) & 0x7) in _CSR_FUNCT3:
        csr_addr = (word >> 20) & 0xFFF
        friendly = csr_map.get(csr_addr)
        if friendly is not None:
          nexus_csr_count += 1
          if friendly not in obs_rest:
            fail(
              f"slot {slot}: address 0x{addr:x} CSR 0x{csr_addr:03x} missing friendly name "
              f"{friendly!r} in disassembly line: {obs_rest!r}"
            )
    results[slot] = {
      "text_base": text_base,
      "text_words": n_words,
      "nexus_csr_insns": nexus_csr_count,
      "unknown_count": 0,
      "disasm_text": disasm,
    }
  return results


def _require_v4_dual_slots(report: Mapping[str, Any]) -> None:
  dsv = report.get("dual_slot_verification")
  if not isinstance(dsv, Mapping) or dsv.get("slots_verified") != ["A", "B"]:
    fail("dual_slot_verification missing or did not verify both slots A and B")
  slots_map = dsv.get("slots", {})
  for slot in ("A", "B"):
    meta = slots_map.get(slot)
    if not isinstance(meta, Mapping):
      fail(f"dual_slot_verification missing slot {slot}")
    if meta.get("policy_schema") != "cn_cu_setup_policy/v4":
      fail(f"slot {slot}: legacy or non-v4 policy_schema {meta.get('policy_schema')!r}")
    if meta.get("progress_version") != "cn_cu_progress_audit/v7":
      fail(f"slot {slot}: non-v7 progress_version {meta.get('progress_version')!r}")
    if meta.get("table_version") != 4:
      fail(f"slot {slot}: non-v4 table_version {meta.get('table_version')!r}")


def _pair_falu_active_elements(
  probe_dir: Path,
  *,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  edges_out: dict[tuple[int, int], set[int]] | None = None,
  per_type_edge_bounds: dict[tuple[tuple[int, int], int], list[int]] | None = None,
  split_edge_by_owner: Mapping[tuple[int, int], int] | None = None,
  split_cvt_out: dict[tuple[int, int], list[int]] | None = None,
  relu_intervals_out: dict[tuple[int, int], list[tuple[int, int]]] | None = None,
  on_return: Callable[[tuple[int, int], int, int, int, int], None] | None = None,
) -> dict[tuple[int, int], dict[int, int]]:
  """Stream `rvv_falu_uop.jsonl` in O(1) memory, pair issue/return 1-to-1, sum active elements."""
  uop_path = probe_dir / "rvv_falu_uop.jsonl"
  if not uop_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing preserved RVV stream: {uop_path}")
  svc_path = probe_dir / "rvv_service.jsonl"
  if not svc_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing preserved RVV stream: {svc_path}")

  with svc_path.open("r", encoding="utf-8") as svc_fh:
    first_svc_line = svc_fh.readline()
  if not first_svc_line:
    raise CaptureError("INCOMPLETE", f"empty rvv_service.jsonl: {svc_path}")
  try:
    svc_hdr = json.loads(first_svc_line)
    if not isinstance(svc_hdr, dict):
      raise CaptureError("INCOMPLETE", f"invalid rvv_service.jsonl header: {svc_path}")
    rs_lanes = int(svc_hdr["rs_lanes"])
  except CaptureError:
    raise
  except (ValueError, KeyError, TypeError) as exc:
    raise CaptureError("INCOMPLETE", f"invalid rvv_service.jsonl header: {exc}") from exc

  issues: dict[tuple[int, int, int, int, int, int], tuple[int, int, int, int, int]] = {}
  elems_by_owner: dict[tuple[int, int], dict[int, int]] = {
    pair: {FALU_FMA: 0, FALU_CMP: 0, FALU_CVT: 0, FALU_TBL: 0} for pair in owners
  }

  record_count = 0
  trailer_seen = False
  prev_edge = 0
  try:
    with uop_path.open("rb") as uop_fh:
      hdr_raw = uop_fh.readline()
      if not hdr_raw:
        raise CaptureError("INCOMPLETE", "empty rvv_falu_uop.jsonl: missing header")
      try:
        header = parse_strict(hdr_raw.decode("utf-8"))
      except (ValueError, PackageError) as exc:
        raise CaptureError("INCOMPLETE", f"malformed rvv_falu_uop header: {exc}") from exc
      if (
        not isinstance(header, dict)
        or set(header) != _UOP_HEADER_KEYS
        or header["schema"] != FALU_UOP_SCHEMA
        or uint(header, "tile", 16) != 0
        or uint(header, "rs_lanes", 5) != rs_lanes
        or uint(header, "vlenb", 8) not in (16, 32, 64)
      ):
        raise CaptureError("INCOMPLETE", "invalid rvv_falu_uop.jsonl header")

      for raw in uop_fh:
        raw = raw.rstrip(b"\r\n")
        if trailer_seen:
          raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl has record after trailer")
        try:
          obj = parse_strict(raw.decode("utf-8"))
        except (ValueError, PackageError) as exc:
          raise CaptureError("INCOMPLETE", f"malformed rvv_falu_uop record: {exc}") from exc
        if not isinstance(obj, dict):
          raise CaptureError("INCOMPLETE", "rvv_falu_uop record is not an object")
        if obj.get("event") == "end":
          if set(obj) != _UOP_TRAILER_KEYS or obj.get("complete") is not True:
            raise CaptureError("INCOMPLETE", "invalid rvv_falu_uop.jsonl trailer")
          if uint(obj, "records", 32) != record_count:
            raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl trailer records count mismatch")
          if uint(obj, "first_edge", 32) != 1 or uint(obj, "last_edge", 32) != last_edge:
            raise CaptureError(
              "INCOMPLETE",
              f"rvv_falu_uop.jsonl edge span [{obj.get('first_edge')}..{obj.get('last_edge')}] "
              f"!= DUT [1..{last_edge}]",
            )
          trailer_seen = True
          continue

        if set(obj) != _UOP_ROW_KEYS:
          raise CaptureError("INCOMPLETE", f"invalid rvv_falu_uop row keys: {sorted(obj)}")
        ev = obj["event"]
        if ev not in ("issue", "return"):
          raise CaptureError("INCOMPLETE", f"unexpected rvv_falu_uop event: {ev!r}")
        edge = uint(obj, "edge", 32)
        if edge < 1 or edge > last_edge or edge < prev_edge:
          raise CaptureError("INCOMPLETE", f"rvv_falu_uop edge {edge} out of order or outside DUT window")
        prev_edge = edge
        unit = uint(obj, "unit", 5)
        if unit >= rs_lanes:
          raise CaptureError("INCOMPLETE", f"rvv_falu_uop unit {unit} >= rs_lanes {rs_lanes}")
        ctx = uint(obj, "ctx_slot", 4)
        gen = uint(obj, "ctx_generation", 16)
        op_seq = uint(obj, "op_seq", 32)
        rob_entry = uint(obj, "rob_entry", 8)
        uop_idx = uint(obj, "uop_idx", 8)
        last_uop = uint(obj, "last_uop", 1)
        utype = uint(obj, "uop_type", 4)
        if utype not in (FALU_FMA, FALU_CMP, FALU_CVT, FALU_TBL):
          raise CaptureError("INCOMPLETE", f"invalid rvv_falu_uop uop_type {utype:#x} at edge {edge}")
        abm = uint(obj, "active_byte_mask", 16)
        sew = uint(obj, "sew", 3)
        if sew > 2:
          raise CaptureError("INCOMPLETE", f"unsupported rvv_falu_uop sew={sew} at edge {edge}")
        record_count += 1

        key = (ctx, gen, op_seq, rob_entry, uop_idx, utype)
        if ev == "issue":
          if key in issues:
            fail(f"rvv_falu_uop: duplicate issue key {key}")
          issues[key] = (edge, unit, last_uop, abm, sew)
        else:
          iss = issues.pop(key, None)
          if iss is None:
            fail(f"rvv_falu_uop: unmatched or duplicate return key {key}")
          iss_edge, iss_unit, iss_last, iss_abm, iss_sew = iss
          if (
            iss_unit != unit
            or iss_last != last_uop
            or iss_abm != abm
            or iss_sew != sew
            or not (iss_edge < edge)
          ):
            fail(f"rvv_falu_uop: issue/return mismatch or non-causal edge for key {key}")
          owner = owners_lo16.get((ctx, gen & 0xFFFF))
          if owner is None:
            fail(f"rvv_falu_uop: unowned record (ctx={ctx}, gen16={gen & 0xFFFF})")
          elem_bytes = 1 << sew
          active_bytes = abm.bit_count()
          if active_bytes % elem_bytes != 0:
            fail(f"rvv_falu_uop: misaligned active_byte_mask 0x{abm:x} for {elem_bytes}B")
          n_elems = active_bytes // elem_bytes
          elems_by_owner[owner][utype] += n_elems
          if edges_out is not None:
            edges_out[owner].add(iss_edge)
            edges_out[owner].add(edge)
          if per_type_edge_bounds is not None:
            bkey = (owner, utype)
            bval = per_type_edge_bounds.get(bkey)
            if bval is None:
              per_type_edge_bounds[bkey] = [iss_edge, edge]
            else:
              if iss_edge < bval[0]:
                bval[0] = iss_edge
              if edge > bval[1]:
                bval[1] = edge
          if split_edge_by_owner is not None and split_cvt_out is not None and utype == FALU_CVT:
            sp = split_edge_by_owner[owner]
            if edge < sp:
              split_cvt_out[owner][0] += n_elems
            elif iss_edge > sp:
              split_cvt_out[owner][1] += n_elems
            else:
              fail(
                f"rvv_falu_uop: CVT uop [{iss_edge}, {edge}] straddles MATRIX_LAST_USE edge {sp} "
                f"for owner {owner}"
              )
          if relu_intervals_out is not None:
            if utype == FALU_CMP:
              relu_intervals_out[owner].append((iss_edge, edge))
            elif (
              utype == FALU_CVT
              and split_edge_by_owner is not None
              and iss_edge > split_edge_by_owner[owner]
            ):
              relu_intervals_out[owner].append((iss_edge, edge))
          if on_return is not None:
            on_return(owner, utype, iss_edge, edge, n_elems)
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read rvv_falu_uop.jsonl: {exc}") from exc

  if not trailer_seen:
    raise CaptureError("INCOMPLETE", "rvv_falu_uop.jsonl missing trailer")
  if issues:
    fail(f"rvv_falu_uop: {len(issues)} issued FALU uops never returned")
  return elems_by_owner


def _verify_dual_w1_co_residency(
  probe_dir: Path,
  probe_req: Mapping[str, Any],
  *,
  passive_run: str,
  instances: int,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
) -> dict[str, Any]:
  """Verify genuine single-run W1 dual-Context co-residency (explicitly NOT claiming parallel compute)."""
  if len(owners) != 2 or {c for c, _ in owners} != {0, 1}:
    fail(f"dual co-residency requires exactly 2 owners (ctx0 and ctx1), got {sorted(owners)}")
  admit_cycle: dict[tuple[int, int], int] = {}
  retire_cycle: dict[tuple[int, int], int] = {}
  peak_reserved_terminals = 0
  for row in iter_v4_probe_stream(
    probe_dir / "w1_budget.jsonl",
    stream="w1_budget",
    request_bounds=probe_req["streams"]["w1_budget"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    ev = str(row.get("event_kind", ""))
    if ev not in ("group_admit", "group_retire"):
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w1_budget.owner")
    hc = row.get("host_cycle")
    if type(hc) is not int:
      fail(f"w1_budget {ev} missing integer host_cycle for owner {pair}")
    if ev == "group_admit":
      admit_cycle[pair] = hc if pair not in admit_cycle else min(admit_cycle[pair], hc)
      peak_reserved_terminals = max(peak_reserved_terminals, int(row.get("reserved_terminals", 0)))
    else:
      retire_cycle[pair] = hc if pair not in retire_cycle else max(retire_cycle[pair], hc)
  if set(admit_cycle) != owners or set(retire_cycle) != owners:
    fail(
      f"dual co-residency: incomplete w1_budget admit/retire lifecycle "
      f"(admit={sorted(admit_cycle)}, retire={sorted(retire_cycle)})"
    )
  p0, p1 = sorted(owners)
  ov_start = max(admit_cycle[p0], admit_cycle[p1])
  ov_end = min(retire_cycle[p0], retire_cycle[p1])
  if ov_start >= ov_end:
    fail(
      f"dual run has ZERO W1 co-residency overlap between {p0}=[{admit_cycle[p0]},{retire_cycle[p0]}] "
      f"and {p1}=[{admit_cycle[p1]},{retire_cycle[p1]}] (sequential/synthesized run)"
    )
  return {
    "kind": "w1_co_residency_only",
    "parallel_compute_claimed": False,
    "host_windows": {
      f"ctx{c}_gen{g}": [admit_cycle[(c, g)], retire_cycle[(c, g)]] for c, g in sorted(owners)
    },
    "overlap_host_window": [ov_start, ov_end],
    "overlap_host_cycles": ov_end - ov_start,
    "peak_reserved_terminals": peak_reserved_terminals,
  }


def _verify_dual_temporal_overlap(
  probe_dir: Path,
  probe_req: Mapping[str, Any],
  *,
  passive_run: str,
  instances: int,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
) -> dict[str, Any]:
  """Verify genuine temporal overlap between both Contexts in a `dual` run (never stitched single runs)."""
  if len(owners) != 2 or {c for c, _ in owners} != {0, 1}:
    fail(f"dual run requires exactly 2 owners (ctx0 and ctx1), got {sorted(owners)}")
  min_edge: dict[tuple[int, int], int] = {}
  max_edge: dict[tuple[int, int], int] = {}
  for row in iter_v4_probe_stream(
    probe_dir / "uce_issue.jsonl",
    stream="uce_issue",
    request_bounds=probe_req["streams"]["uce_issue"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "uce_issue.owner")
    e = int(row["edge"])
    min_edge[pair] = e if pair not in min_edge else min(min_edge[pair], e)
    max_edge[pair] = e if pair not in max_edge else max(max_edge[pair], e)
  if set(min_edge) != owners:
    fail(f"dual overlap: missing uce_issue window for owners {sorted(owners - set(min_edge))}")
  p0, p1 = sorted(owners)
  overlap_start = max(min_edge[p0], min_edge[p1])
  overlap_end = min(max_edge[p0], max_edge[p1])
  if overlap_start >= overlap_end:
    fail(
      f"dual run has ZERO temporal overlap between {p0}=[{min_edge[p0]},{max_edge[p0]}] "
      f"and {p1}=[{min_edge[p1]},{max_edge[p1]}] (possible sequential/synthesized run)"
    )
  return {
    "windows": {f"ctx{c}_gen{g}": [min_edge[(c, g)], max_edge[(c, g)]] for c, g in sorted(owners)},
    "overlap_window": [overlap_start, overlap_end],
    "overlap_edges": overlap_end - overlap_start,
  }


def verify_pure_vector_zero_matrix(
  dest: Path,
  report: Mapping[str, Any],
  *,
  expected_in_bytes: int,
  expected_out_bytes: int,
  expected_fma_elems: int,
  expected_cvt_elems: int,
  require_dual_overlap: bool = False,
) -> dict[str, Any]:
  """Verify pure-RVV `task_pairs == 0` execution: zero matrix grants/L/M/D/vme_flags, exact RVV & MFE."""
  _require_v4_dual_slots(report)
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  owners, owners_lo32, owners_lo16, _slot_by_owner = _build_owner_maps(report)

  # 1. Zero VME grants / L / M / D in streaming_edges + stall_and_am + w1_budget
  es = report["streaming_edges"]
  if (
    es.get("active_owner_edges")
    or int(es.get("l_events", 0)) != 0
    or int(es.get("compute_events", 0)) != 0
    or int(es.get("d_events", 0)) != 0
  ):
    fail(f"pure-vector run observed forbidden matrix activity in edges.jsonl: {es}")

  stall_summary = report["probe_bundle"]["streams"]["stall_and_am"]
  if stall_summary.get("per_owner_instance_lmd"):
    fail(f"pure-vector run observed forbidden L/M/D records in stall_and_am.jsonl: {stall_summary}")
  forbidden_stall_kinds = {"vrf_mac", "preload_mac", "preload_fill", "preload_l_write", "am_drain"}
  seen_stall_kinds = set(stall_summary.get("kinds", {}).keys()) & forbidden_stall_kinds
  if seen_stall_kinds:
    fail(f"pure-vector run observed forbidden stall_and_am kinds: {sorted(seen_stall_kinds)}")

  w1_kinds = report["probe_bundle"]["streams"]["w1_budget"].get("kinds", {})
  for fk in ("tile_phase_open", "tile_phase_release", "tile_matrix_last_use_commit"):
    if int(w1_kinds.get(fk, 0)) != 0:
      fail(f"pure-vector run observed forbidden matrix W1 event {fk}={w1_kinds[fk]}")

  # 2. Zero vme_flags for every owner
  for frow in report["flags"]:
    if int(frow["vme"]) != 0:
      fail(f"pure-vector run observed nonzero vme_flags={frow['vme']} on {frow}")

  # 3. Exact inbound & outbound MFE bytes per owner
  in_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  in_count: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  out_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  out_ack: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ek = str(row["event_kind"])
    direction = str(row["direction"])
    if ek == "submit" and direction == "inbound":
      in_bytes[pair] += int(row["byte_length"])
      in_count[pair] += 1
    elif ek == "submit" and direction == "outbound":
      out_bytes[pair] += int(row["byte_length"])
    elif ek == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      out_ack[pair] += int(row["byte_length"])
  for pair in sorted(owners):
    if in_bytes[pair] != expected_in_bytes or in_count[pair] != 1:
      fail(
        f"owner {pair}: pure-vector inbound MFE ({in_count[pair]} submits, {in_bytes[pair]}B) "
        f"!= expected (1 submit, {expected_in_bytes}B)"
      )
    if out_bytes[pair] != expected_out_bytes or out_ack[pair] != expected_out_bytes:
      fail(
        f"owner {pair}: pure-vector outbound MFE (submit={out_bytes[pair]}B, ack={out_ack[pair]}B) "
        f"!= expected {expected_out_bytes}B"
      )

  # 4. Exact RVV active elements per owner from rvv_falu_uop.jsonl
  falu_elems = _pair_falu_active_elements(
    probe_dir, last_edge=last_edge, owners=owners, owners_lo16=owners_lo16
  )
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != expected_fma_elems or got[FALU_CVT] != expected_cvt_elems:
      fail(
        f"owner {pair}: RVV FALU active elements FMA={got[FALU_FMA]}, CVT={got[FALU_CVT]} "
        f"!= expected FMA={expected_fma_elems}, CVT={expected_cvt_elems}"
      )
    if got[FALU_CMP] != 0 or got[FALU_TBL] != 0:
      fail(f"owner {pair}: unexpected RVV FALU CMP={got[FALU_CMP]} / TBL={got[FALU_TBL]}")

  overlap_info = None
  if require_dual_overlap:
    overlap_info = _verify_dual_w1_co_residency(
      probe_dir,
      probe_req,
      passive_run=passive_run,
      instances=instances,
      last_edge=last_edge,
      owners=owners,
      owners_lo32=owners_lo32,
      owners_lo16=owners_lo16,
    )

  return {
    "zero_matrix_verified": True,
    "inbound_bytes_by_owner": {f"ctx{c}_gen{g}": in_bytes[(c, g)] for c, g in sorted(owners)},
    "outbound_bytes_by_owner": {f"ctx{c}_gen{g}": out_bytes[(c, g)] for c, g in sorted(owners)},
    "rvv_falu_active_elements_by_owner": {
      f"ctx{c}_gen{g}": {"fma": falu_elems[(c, g)][FALU_FMA], "cvt": falu_elems[(c, g)][FALU_CVT]}
      for c, g in sorted(owners)
    },
    "dual_overlap": overlap_info,
  }


def summarize_dual_vme_overlap(
  *,
  owners: set[tuple[int, int]],
  owner_instances: Mapping[tuple[int, int], set[int]],
  inst_compute_edges: Mapping[int, set[int]],
  owner_compute_edges: Mapping[tuple[int, int], set[int]],
  owner_engine_edges: Mapping[tuple[int, int], set[int]],
) -> dict[str, Any]:
  """Separate outer interleaved span overlap from exact same-edge hardware handshake counts."""
  intra_span: dict[str, int] = {}
  intra_same_edge: dict[str, int] = {}
  for pair in sorted(owners):
    insts = sorted(owner_instances[pair])
    if len(insts) != 2:
      fail(f"owner {pair}: expected 2 physical VME instances, saw {insts}")
    ia, ib = insts
    ea, eb = inst_compute_edges[ia], inst_compute_edges[ib]
    if not ea or not eb:
      fail(f"owner {pair}: empty edges.jsonl compute set for instance {ia} or {ib}")
    span_ov = max(0, min(max(ea), max(eb)) - max(min(ea), min(eb)))
    key = f"ctx{pair[0]}_gen{pair[1]}"
    intra_span[key] = span_ov
    intra_same_edge[key] = len(ea & eb)

  out: dict[str, Any] = {
    "vme_compute_windows_by_owner": {
      f"ctx{c}_gen{g}": [min(owner_compute_edges[(c, g)]), max(owner_compute_edges[(c, g)])]
      for c, g in sorted(owners)
      if owner_compute_edges[(c, g)]
    },
    "vme_compute_windows_by_instance": {
      str(inst): [min(es), max(es)] for inst, es in sorted(inst_compute_edges.items()) if es
    },
    "intra_owner_vme_interleaved_span_edges": intra_span,
    "intra_owner_same_edge_vme_mac_beats": intra_same_edge,
  }
  if len(owners) == 2:
    p0, p1 = sorted(owners)
    e0, e1 = owner_compute_edges[p0], owner_compute_edges[p1]
    eng0, eng1 = owner_engine_edges[p0], owner_engine_edges[p1]
    eng_ov_start = max(min(eng0), min(eng1))
    eng_ov_end = min(max(eng0), max(eng1))
    vme_span_ov = max(0, min(max(e0), max(e1)) - max(min(e0), min(e1)))
    if {0, 1, 2, 3}.issubset(inst_compute_edges):
      same_edge_4vme = len(
        inst_compute_edges[0] & inst_compute_edges[1] & inst_compute_edges[2] & inst_compute_edges[3]
      )
    else:
      same_edge_4vme = 0
    out.update(
      {
        "cross_owner_engine_interleaved_span_window": [eng_ov_start, eng_ov_end],
        "cross_owner_engine_interleaved_span_edges": max(0, eng_ov_end - eng_ov_start),
        "cross_owner_same_edge_engine_beats": len(eng0 & eng1),
        "cross_owner_vme_interleaved_span_edges": vme_span_ov,
        "cross_owner_same_edge_vme_mac_beats": len(e0 & e1),
        "same_edge_4vme_mac_beats": same_edge_4vme,
        "cross_owner_parallel_4vme_compute_observed": bool(same_edge_4vme > 0),
      }
    )
  return out


def verify_dual_block_matmul_a_sharing(
  dest: Path,
  launch: V4Launch,
  report: Mapping[str, Any],
  *,
  expected_a_bytes: int,
  expected_b_bytes: int,
  expected_y_bytes: int,
  expected_k: int,
  expected_tn: int = 16,
  expected_tk: int = 2,
  require_dual_overlap: bool = False,
  require_cross_owner_vme_overlap: bool = False,
) -> dict[str, Any]:
  """Verify dual-block v4 matmul: single-move + single-read A sharing, 2 VMEs/owner, no post-op."""
  _require_v4_dual_slots(report)
  normal = dest / "normal"
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  window = read_pair_window(normal, passive)
  owners, owners_lo32, owners_lo16, slot_by_owner = _build_owner_maps(report)
  policies, text_bases, slot_text = _slot_policies_and_bases(launch)

  # 1. Policy-level A sharing & zero identity post-op DAG check for every executed slot
  y_frame_offset_by_slot: dict[str, int] = {}
  for slot in set(slot_by_owner.values()):
    pol = policies[slot]
    chains = pol["chains"]
    cins = pol["chain_inputs"]
    vals = pol["values"]
    outs = pol["outputs"]
    if len(chains) != 2 or len(cins) != 2:
      fail(f"slot {slot}: expected 2 chains for dual-block matmul, got {len(chains)}")
    if int(cins[0]["a"]) != int(cins[1]["a"]):
      fail(
        f"slot {slot}: chains 0 and 1 do not share the same A value node ({cins[0]['a']} != {cins[1]['a']})"
      )
    if int(cins[0]["b"]) == int(cins[1]["b"]):
      fail(f"slot {slot}: chains 0 and 1 unexpectedly share the same B value node")
    for c_idx, ch in enumerate(chains):
      if int(ch["m"]) != 16 or int(ch["n"]) != expected_tn or int(ch["k"]) != expected_k:
        fail(
          f"slot {slot} chain {c_idx}: shape ({ch['m']},{ch['n']},{ch['k']}) "
          f"!= (16,{expected_tn},{expected_k})"
        )
      if int(ch["m_mask"]) != 0xFFFF or int(ch["n_mask"]) != ((1 << expected_tn) - 1):
        fail(f"slot {slot} chain {c_idx}: non-full-width masks ({ch['m_mask']}, {ch['n_mask']})")
    for o_idx, seg in enumerate(outs):
      vnode = vals[int(seg["value_id"])]
      if vnode.get("op") != "narrow_rne" or len(vnode.get("in", ())) != 1:
        fail(f"slot {slot} outputs[{o_idx}]: identity or extra post-op node detected: {vnode}")
      child = vals[int(vnode["in"][0])]
      if child.get("op") != "chain_acc":
        fail(f"slot {slot} outputs[{o_idx}]: expected direct narrow_rne(chain_acc), got child {child}")
    out_moves = [a for a in pol["actions"] if a["kind"] == "move" and a["direction"] == "frame_to_l2"]
    if len(out_moves) != 1:
      fail(f"slot {slot}: expected single outbound Y move, got {len(out_moves)}")
    y_frame_offset_by_slot[slot] = int(out_moves[0]["frame_offset"])

  # 2. MFE inbound A (once), B (once), outbound Y (once + full ACK)
  a_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  b_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  other_in_moves: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
  y_submits: dict[tuple[int, int], list[int]] = defaultdict(list)
  y_acks: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  mfe_engine_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ek = str(row["event_kind"])
    direction = str(row["direction"])
    foff = int(row["frame_offset"])
    blen = int(row["byte_length"])
    if direction in ("inbound", "outbound") and ek in (
      "submit",
      "seg_req",
      "seg_resp",
      "local_close",
      "remote_write_ack",
    ):
      mfe_engine_edges[pair].add(int(row["edge"]))
    if ek == "submit" and direction == "inbound":
      if foff == 0:
        a_moves[pair].append(blen)
      elif foff == expected_a_bytes:
        b_moves[pair].append(blen)
      else:
        other_in_moves[pair].append((foff, blen))
    elif ek == "submit" and direction == "outbound":
      y_submits[pair].append(blen)
    elif ek == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      y_acks[pair] += blen
  for pair in sorted(owners):
    if a_moves[pair] != [expected_a_bytes]:
      fail(f"owner {pair}: A must be moved ONCE ({expected_a_bytes}B), observed {a_moves[pair]}")
    if b_moves[pair] != [expected_b_bytes]:
      fail(f"owner {pair}: B must be moved ONCE ({expected_b_bytes}B), observed {b_moves[pair]}")
    if other_in_moves[pair]:
      fail(f"owner {pair}: unexpected extra inbound moves {other_in_moves[pair]}")
    if y_submits[pair] != [expected_y_bytes] or y_acks[pair] != expected_y_bytes:
      fail(f"owner {pair}: outbound Y submits={y_submits[pair]} ack={y_acks[pair]} != {expected_y_bytes}B")

  # 3. W4 payload: prove A read ONCE from L1 (exact expected_a_bytes), B0/B1 exact reads,
  #    ZERO CPU reads from Y, and exact single-pass stores to Y (catches non-FP identity post-op!)
  a_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b0_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b1_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_write_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  vec_rsp_ok: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b_half = expected_b_bytes // 2

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
    pkind = str(row["path_kind"])
    y_off = y_frame_offset_by_slot[slot_by_owner[pair]]
    if pkind == "vec_rsp":
      if int(row.get("resp_status", 0)) != 0:
        fail(f"owner {pair}: vec_rsp non-zero resp_status={row['resp_status']}")
      vec_rsp_ok[pair] += 1
      continue
    if pkind not in ("vec_req", "scalar_req"):
      continue
    addr = int(row["addr"])
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    ben = int(str(row["byte_enable"]), 16)
    bmask = int(str(row["byte_mask"]), 16)
    nbytes = ben.bit_count() if ben != 0 else bmask.bit_count()
    is_write = ben != 0
    if not is_write:
      if 0 <= foff < expected_a_bytes:
        a_read_bytes[pair] += nbytes
      elif expected_a_bytes <= foff < expected_a_bytes + b_half:
        b0_read_bytes[pair] += nbytes
      elif expected_a_bytes + b_half <= foff < expected_a_bytes + expected_b_bytes:
        b1_read_bytes[pair] += nbytes
      elif y_off <= foff < y_off + expected_y_bytes:
        y_read_bytes[pair] += nbytes
    else:
      if y_off <= foff < y_off + expected_y_bytes:
        y_write_bytes[pair] += nbytes

  for pair in sorted(owners):
    if a_read_bytes[pair] != expected_a_bytes:
      fail(
        f"owner {pair}: Frame A read bytes {a_read_bytes[pair]} != {expected_a_bytes} "
        f"(A must be loaded once and shared across both chains)"
      )
    if b0_read_bytes[pair] != b_half or b1_read_bytes[pair] != b_half:
      fail(
        f"owner {pair}: Frame B0/B1 read bytes ({b0_read_bytes[pair]}, {b1_read_bytes[pair]}) "
        f"!= ({b_half}, {b_half})"
      )
    if y_read_bytes[pair] != 0:
      fail(f"owner {pair}: unexpected CPU read from Y ({y_read_bytes[pair]}B — identity post-op detected)")
    if y_write_bytes[pair] != expected_y_bytes:
      fail(
        f"owner {pair}: Frame Y write bytes {y_write_bytes[pair]} != {expected_y_bytes} (single-pass drain)"
      )
    if vec_rsp_ok[pair] <= 0:
      fail(f"owner {pair}: zero valid vec_rsp bypass responses observed")

  # 4. Exact per-chain MAC attribution via slot_elf[rel_pc - 4] SELECT + edges.jsonl physical instances
  tag_to_chain: dict[tuple[tuple[int, int], int], int] = {}
  for row in iter_v4_probe_stream(
    probe_dir / "uce_issue.jsonl",
    stream="uce_issue",
    request_bounds=probe_req["streams"]["uce_issue"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    if str(row["stage"]) != "e2_accept":
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "uce_issue.owner")
    slot = slot_by_owner[pair]
    rel_pc = _parse_int_or_hex(row["pc"], "uce_issue.pc") - text_bases[slot]
    op_row = _resolve_e2_op(policies[slot], slot_text[slot], rel_pc, instances=instances)
    if op_row is not None and op_row.get("step") == "mac":
      ptag = _parse_int_or_hex(row["parent_tag"], "uce_issue.parent_tag")
      tag_to_chain[(pair, ptag)] = int(op_row["chain"])

  chain_macs: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  chain_tags: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  chain_instances: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  owner_instances: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  owner_compute_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  inst_compute_edges: dict[int, set[int]] = defaultdict(set)
  all_active_instances: set[int] = set()

  for row in iter_pair_rows(passive, window, instances=instances):
    inst = uint(row, "instance", 4)
    comp_list = events(row, "compute")
    if not comp_list:
      continue
    row_owner_obj = row.get("owner")
    row_owner: tuple[int, int] | None = None
    if (
      isinstance(row_owner_obj, dict) and "ctx_slot" in row_owner_obj and "ctx_generation" in row_owner_obj
    ):
      row_owner = _resolve_owner(row_owner_obj, owners, owners_lo32, owners_lo16, "edges.owner")
    for comp in comp_list:
      vlanes = int(comp.get("valid_lanes", 0))
      if vlanes <= 0:
        continue
      want_beat_lanes = expected_tk * expected_tn
      if vlanes != want_beat_lanes:
        fail(
          f"edges.jsonl edge {row['edge']} inst {inst}: compute valid_lanes={vlanes} != "
          f"expected full-width {want_beat_lanes} (tk={expected_tk} * tn={expected_tn}, tail reduction)"
        )
      tag_val = int(comp["tag"])
      matched_owner = row_owner
      if matched_owner is None or (matched_owner, tag_val) not in tag_to_chain:
        cands = [p for p in owners if (p, tag_val) in tag_to_chain]
        if len(cands) != 1:
          fail(f"edges.jsonl edge {row['edge']}: cannot resolve owner for compute tag 0x{tag_val:x}")
        matched_owner = cands[0]
      ch = tag_to_chain[(matched_owner, tag_val)]
      chain_macs[matched_owner][ch] += vlanes
      chain_tags[matched_owner][ch].add(tag_val)
      chain_instances[matched_owner][ch].add(inst)
      owner_instances[matched_owner].add(inst)
      owner_compute_edges[matched_owner].add(int(row["edge"]))
      inst_compute_edges[inst].add(int(row["edge"]))
      all_active_instances.add(inst)

  want_macs_per_chain = 16 * expected_tn * expected_k
  want_parents_per_chain = expected_k // 2
  for pair in sorted(owners):
    for ch in (0, 1):
      if chain_macs[pair][ch] != want_macs_per_chain:
        fail(f"owner {pair} chain {ch}: MACs {chain_macs[pair][ch]} != expected {want_macs_per_chain}")
      if len(chain_tags[pair][ch]) != want_parents_per_chain:
        fail(
          f"owner {pair} chain {ch}: unique TK2 parent count {len(chain_tags[pair][ch])} != "
          f"expected {want_parents_per_chain}"
        )
      if len(chain_instances[pair][ch]) != 1:
        fail(
          f"owner {pair} chain {ch}: expected 1 pinned VME instance, "
          f"saw {sorted(chain_instances[pair][ch])}"
        )
    if len(owner_instances[pair]) != 2:
      fail(f"owner {pair}: expected 2 distinct physical VME instances, saw {sorted(owner_instances[pair])}")
  if len(owners) == 2 and all_active_instances != {0, 1, 2, 3}:
    fail(
      f"dual mode expected 4 distinct physical VME instances {{0,1,2,3}}, "
      f"saw {sorted(all_active_instances)}"
    )

  # 5. RVV FALU uops: zero FMA/CMP/TBL, exact drain CVT elements (2 chains x 16 rows x expected_tn)
  rvv_engine_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  falu_elems = _pair_falu_active_elements(
    probe_dir, last_edge=last_edge, owners=owners, owners_lo16=owners_lo16, edges_out=rvv_engine_edges
  )
  want_cvt = 2 * 16 * expected_tn
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != 0 or got[FALU_CMP] != 0 or got[FALU_TBL] != 0:
      fail(f"owner {pair}: identity or extra FP post-op detected in rvv_falu_uop: {got}")
    if got[FALU_CVT] != want_cvt:
      fail(f"owner {pair}: drain CVT active elements {got[FALU_CVT]} != expected {want_cvt}")

  owner_engine_edges = {
    p: mfe_engine_edges[p] | owner_compute_edges[p] | rvv_engine_edges[p] for p in owners
  }
  vme_summary = summarize_dual_vme_overlap(
    owners=owners,
    owner_instances=owner_instances,
    inst_compute_edges=inst_compute_edges,
    owner_compute_edges=owner_compute_edges,
    owner_engine_edges=owner_engine_edges,
  )
  for pair in sorted(owners):
    key = f"ctx{pair[0]}_gen{pair[1]}"
    if vme_summary["intra_owner_vme_interleaved_span_edges"][key] <= 0:
      fail(f"owner {pair}: intra-owner 2-VME instances did not interleave over a shared span")

  overlap_info = None
  if require_dual_overlap:
    overlap_info = _verify_dual_temporal_overlap(
      probe_dir,
      probe_req,
      passive_run=passive_run,
      instances=instances,
      last_edge=last_edge,
      owners=owners,
      owners_lo32=owners_lo32,
      owners_lo16=owners_lo16,
    )
    if vme_summary["cross_owner_engine_interleaved_span_edges"] <= 0:
      fail(
        f"dual run has ZERO active-engine interleaved span overlap "
        f"(window={vme_summary['cross_owner_engine_interleaved_span_window']})"
      )
    if require_cross_owner_vme_overlap and vme_summary["cross_owner_same_edge_vme_mac_beats"] <= 0:
      fail(
        f"dual run has ZERO cross-owner same-edge VME MAC handshakes "
        f"(windows={vme_summary['vme_compute_windows_by_owner']})"
      )
    overlap_info.update(vme_summary)

  return {
    "a_shared_verified": True,
    "full_width_tn": expected_tn,
    "intra_owner_vme_interleaved_span_edges": vme_summary["intra_owner_vme_interleaved_span_edges"],
    "intra_owner_same_edge_vme_mac_beats": vme_summary["intra_owner_same_edge_vme_mac_beats"],
    "per_owner_chain_macs": {
      f"ctx{c}_gen{g}": {str(ch): chain_macs[(c, g)][ch] for ch in (0, 1)} for c, g in sorted(owners)
    },
    "per_owner_instances": {f"ctx{c}_gen{g}": sorted(owner_instances[(c, g)]) for c, g in sorted(owners)},
    "all_active_instances": sorted(all_active_instances),
    "per_owner_w4_bytes": {
      f"ctx{c}_gen{g}": {
        "a_read": a_read_bytes[(c, g)],
        "b0_read": b0_read_bytes[(c, g)],
        "b1_read": b1_read_bytes[(c, g)],
        "y_read": y_read_bytes[(c, g)],
        "y_write": y_write_bytes[(c, g)],
      }
      for c, g in sorted(owners)
    },
    "per_owner_rvv_cvt_elems": {f"ctx{c}_gen{g}": falu_elems[(c, g)][FALU_CVT] for c, g in sorted(owners)},
    "dual_overlap": overlap_info,
  }


def measure_capture_stream_sizes(passive_dir: Path) -> dict[str, dict[str, int]]:
  """Stream `edges.jsonl` and every `probe/*.jsonl` in O(1) memory, counting lines and bytes."""
  stats: dict[str, dict[str, int]] = {}
  targets: list[tuple[str, Path]] = [("edges.jsonl", passive_dir / "edges.jsonl")]
  probe_dir = passive_dir / "probe"
  if probe_dir.is_dir():
    for p in sorted(probe_dir.glob("*.jsonl")):
      targets.append((f"probe/{p.name}", p))
  for rel, path in targets:
    if not path.is_file():
      continue
    line_count = 0
    with path.open("rb") as fh:
      for _ in fh:
        line_count += 1
    stats[rel] = {"lines": line_count, "bytes": path.stat().st_size}
  return stats


def verify_preload_slot_markers(launch: V4Launch, *, slots: Sequence[str] = ("A", "B")) -> dict[str, Any]:
  """Cross-check BOTH Slot A and Slot B policy preload PC bounds against linked ELF __cn_load_* symbols."""
  slot_info: dict[str, Any] = {}
  text_bases: dict[str, int] = {}
  for slot in slots:
    pkg = launch.program.release.packages[slot]
    plan = getattr(launch, "plan", None)
    if plan is not None and hasattr(plan, "release_paths"):
      elf_bytes = (Path(plan.release_paths[slot]) / slot / "image.elf").read_bytes()
    else:
      raw_elf = getattr(pkg, "elf", None)
      if not isinstance(raw_elf, bytes):
        fail(f"slot {slot}: cannot locate linked ELF bytes for preload marker verification")
      elf_bytes = raw_elf
    text_base, text_bytes = _extract_elf32_text(elf_bytes)
    text_bases[slot] = text_base
    exec_syms, text_len = elf_exec_symbols(elf_bytes)
    if text_len != len(text_bytes) or text_len % 4 != 0:
      fail(f"slot {slot}: ELF .text length mismatch ({text_len} vs {len(text_bytes)})")
    words = [w for (w,) in struct.iter_unpack("<I", text_bytes)]
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    pol = kernel["setup_policy"]
    chains_out: dict[str, Any] = {}
    for c_idx, ch in enumerate(pol["chains"]):
      if ch.get("source") != "preload":
        continue
      c_rec: dict[str, Any] = {}
      for side in ("a", "b"):
        sym_b = f"__cn_load_{side}_begin_{c_idx}"
        sym_e = f"__cn_load_{side}_end_{c_idx}"
        if sym_b not in exec_syms or sym_e not in exec_syms:
          fail(f"slot {slot} chain {c_idx}: missing ELF preload marker symbols {sym_b}/{sym_e}")
        mb, me = int(exec_syms[sym_b]), int(exec_syms[sym_e])
        vle_pcs = [pc for pc in range(mb, me, 4) if decode_form(words[pc // 4]) == "vle16.v"]
        if not vle_pcs:
          fail(f"slot {slot} chain {c_idx} side {side}: no vle16.v inside marker span [{mb}, {me})")
        exp_b, exp_e = min(vle_pcs), max(vle_pcs) + 4
        pol_b = int(ch[f"load_{side}_begin"])
        pol_e = int(ch[f"load_{side}_end"])
        if (pol_b, pol_e) != (exp_b, exp_e):
          fail(
            f"slot {slot} chain {c_idx} side {side}: preload PC bounds [{pol_b}, {pol_e}) "
            f"!= ELF-derived [{exp_b}, {exp_e})"
          )
        c_rec[side] = {
          "relative_bounds": [pol_b, pol_e],
          "absolute_bounds": [text_base + pol_b, text_base + pol_e],
        }
      chains_out[str(c_idx)] = c_rec
    slot_info[slot] = {"text_base": text_base, "chains": chains_out}
  if "A" in text_bases and "B" in text_bases:
    if text_bases["A"] != 0x0 or text_bases["B"] != 0x1000:
      fail(
        f"dual-slot link bases mismatch: Slot A=0x{text_bases['A']:x}, "
        f"Slot B=0x{text_bases['B']:x} (expected 0x0 / 0x1000)"
      )
  return slot_info


def verify_kloop_preload_slices(
  dest: Path,
  launch: V4Launch,
  report: Mapping[str, Any],
  *,
  expected_k: int = 256,
  expected_slice_k: int = 32,
  expected_tn: int = 16,
  expected_tk: int = 2,
  require_dual_overlap: bool = False,
  require_cross_owner_vme_overlap: bool = False,
) -> dict[str, Any]:
  """2-pass O(1)-memory streaming verification of Ex3 PRELOAD K-loop slices and L(j+1)&M(j) overlap."""
  _require_v4_dual_slots(report)
  slot_markers = verify_preload_slot_markers(launch)
  normal = dest / "normal"
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  window = read_pair_window(normal, passive)
  owners, owners_lo32, owners_lo16, slot_by_owner = _build_owner_maps(report)
  policies, _text_bases, _slot_text = _slot_policies_and_bases(launch)

  expected_slices = expected_k // expected_slice_k
  steps_per_slice = expected_slice_k // expected_tk
  expected_a_bytes = expected_k * 32
  expected_b_half_bytes = expected_k * 32
  expected_b_bytes = 2 * expected_b_half_bytes
  expected_y_bytes = 2 * 16 * expected_tn * 2

  # 1. Policy checks: preload source, slice_k, dynamic first_group, shared A, zero identity post-op
  first_group_by_slot: dict[str, tuple[int, int]] = {}
  y_frame_offset_by_slot: dict[str, int] = {}
  for slot in set(slot_by_owner.values()):
    pol = policies[slot]
    chains = pol["chains"]
    cins = pol["chain_inputs"]
    vals = pol["values"]
    outs = pol["outputs"]
    if len(chains) != 2 or len(cins) != 2:
      fail(f"slot {slot}: expected 2 chains for Ex3 K-loop, got {len(chains)}")
    if int(cins[0]["a"]) != int(cins[1]["a"]):
      fail(f"slot {slot}: chains 0 and 1 must share the same A value node")
    if int(cins[0]["b"]) == int(cins[1]["b"]):
      fail(f"slot {slot}: chains 0 and 1 must not share the same B value node")
    fgs: list[int] = []
    for c_idx, ch in enumerate(chains):
      if ch.get("source") != "preload":
        fail(f"slot {slot} chain {c_idx}: expected source='preload', got {ch.get('source')!r}")
      if int(ch["m"]) != 16 or int(ch["n"]) != expected_tn or int(ch["k"]) != expected_k:
        fail(f"slot {slot} chain {c_idx}: shape != (16,{expected_tn},{expected_k})")
      if int(ch["slice_k"]) != expected_slice_k:
        fail(f"slot {slot} chain {c_idx}: slice_k {ch['slice_k']} != {expected_slice_k}")
      fg = int(ch["first_group"])
      if fg not in (0, 1):
        fail(f"slot {slot} chain {c_idx}: invalid first_group {fg}")
      fgs.append(fg)
    first_group_by_slot[slot] = (fgs[0], fgs[1])
    for o_idx, seg in enumerate(outs):
      vnode = vals[int(seg["value_id"])]
      if vnode.get("op") != "narrow_rne" or len(vnode.get("in", ())) != 1:
        fail(f"slot {slot} outputs[{o_idx}]: identity or extra post-op node detected: {vnode}")
      child = vals[int(vnode["in"][0])]
      if child.get("op") != "chain_acc":
        fail(f"slot {slot} outputs[{o_idx}]: expected direct narrow_rne(chain_acc), got {child}")
    out_moves = [a for a in pol["actions"] if a["kind"] == "move" and a["direction"] == "frame_to_l2"]
    if len(out_moves) != 1:
      fail(f"slot {slot}: expected single outbound Y move, got {len(out_moves)}")
    y_frame_offset_by_slot[slot] = int(out_moves[0]["frame_offset"])

  # 2. Exact source_locks producer accounting ("external_move", zero local_frame)
  sl = report["probe_bundle"]["streams"].get("source_locks")
  if not isinstance(sl, dict):
    fail("missing probe_bundle.streams.source_locks summary")
  fill_by_prod = sl.get("preload_fill_by_producer", {})
  lwrite_by_prod = sl.get("preload_l_write_by_producer", {})
  want_fills = 4 * expected_k * len(owners)  # 2 chains x (A + B) x K rows per owner
  want_lwrites = 8 * want_fills  # 8 words per 32B row
  want_closes = 3 * len(owners)  # shared A lock + B0 lock + B1 lock per owner
  if int(fill_by_prod.get("external_move", 0)) != want_fills:
    fail(
      f"source_locks preload_fill_by_producer['external_move']="
      f"{fill_by_prod.get('external_move', 0)} != expected {want_fills}"
    )
  if int(lwrite_by_prod.get("external_move", 0)) != want_lwrites:
    fail(
      f"source_locks preload_l_write_by_producer['external_move']="
      f"{lwrite_by_prod.get('external_move', 0)} != expected {want_lwrites}"
    )
  if int(fill_by_prod.get("local_frame", 0)) != 0 or int(lwrite_by_prod.get("local_frame", 0)) != 0:
    fail(f"source_locks unexpected local_frame activity on external-only Ex3: {fill_by_prod}")
  if int(sl.get("last_reader_closes", 0)) != want_closes:
    fail(f"source_locks last_reader_closes={sl.get('last_reader_closes')} != expected {want_closes}")

  # 3. O(1) streaming MFE inbound A/B once, outbound Y once + full ACK, tracking O(1) min/max edges
  a_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  b_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  other_in_moves: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
  y_submits: dict[tuple[int, int], list[int]] = defaultdict(list)
  y_acks: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  eng_min: dict[tuple[int, int], int] = {}
  eng_max: dict[tuple[int, int], int] = {}

  def _touch_eng(pair: tuple[int, int], edge: int) -> None:
    eng_min[pair] = edge if pair not in eng_min else min(eng_min[pair], edge)
    eng_max[pair] = edge if pair not in eng_max else max(eng_max[pair], edge)

  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ek = str(row["event_kind"])
    direction = str(row["direction"])
    foff = int(row["frame_offset"])
    blen = int(row["byte_length"])
    if direction in ("inbound", "outbound") and ek in (
      "submit",
      "seg_req",
      "seg_resp",
      "local_close",
      "remote_write_ack",
    ):
      _touch_eng(pair, int(row["edge"]))
    if ek == "submit" and direction == "inbound":
      if foff == 0:
        a_moves[pair].append(blen)
      elif foff == expected_a_bytes:
        b_moves[pair].append(blen)
      else:
        other_in_moves[pair].append((foff, blen))
    elif ek == "submit" and direction == "outbound":
      y_submits[pair].append(blen)
    elif ek == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      y_acks[pair] += blen
  for pair in sorted(owners):
    if a_moves[pair] != [expected_a_bytes]:
      fail(f"owner {pair}: A must be moved ONCE ({expected_a_bytes}B), observed {a_moves[pair]}")
    if b_moves[pair] != [expected_b_bytes]:
      fail(f"owner {pair}: B must be moved ONCE ({expected_b_bytes}B), observed {b_moves[pair]}")
    if other_in_moves[pair]:
      fail(f"owner {pair}: unexpected extra inbound moves {other_in_moves[pair]}")
    if y_submits[pair] != [expected_y_bytes] or y_acks[pair] != expected_y_bytes:
      fail(f"owner {pair}: outbound Y submits={y_submits[pair]} ack={y_acks[pair]} != {expected_y_bytes}B")

  # 4. O(1) streaming W4 payload: A read 2x8192B (both chains), B read 16384B, Y read 0, Y write 1024B
  a_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b0_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b1_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_write_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    if str(row["path_kind"]) not in ("vec_req", "scalar_req"):
      continue
    addr = int(row["addr"])
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
    y_off = y_frame_offset_by_slot[slot_by_owner[pair]]
    be = int(str(row["byte_enable"]), 16)
    bm = int(str(row["byte_mask"]), 16)
    is_write = be != 0
    nbytes = be.bit_count() if is_write else bm.bit_count()
    if not is_write:
      if 0 <= foff < expected_a_bytes:
        a_read_bytes[pair] += nbytes
      elif expected_a_bytes <= foff < expected_a_bytes + expected_b_half_bytes:
        b0_read_bytes[pair] += nbytes
      elif expected_a_bytes + expected_b_half_bytes <= foff < expected_a_bytes + expected_b_bytes:
        b1_read_bytes[pair] += nbytes
      elif y_off <= foff < y_off + expected_y_bytes:
        y_read_bytes[pair] += nbytes
    else:
      if y_off <= foff < y_off + expected_y_bytes:
        y_write_bytes[pair] += nbytes
  for pair in sorted(owners):
    if a_read_bytes[pair] != 2 * expected_a_bytes:
      fail(f"owner {pair}: W4 A read bytes {a_read_bytes[pair]} != expected {2 * expected_a_bytes}")
    if b0_read_bytes[pair] != expected_b_half_bytes or b1_read_bytes[pair] != expected_b_half_bytes:
      fail(
        f"owner {pair}: W4 B reads ({b0_read_bytes[pair]}, {b1_read_bytes[pair]}) "
        f"!= ({expected_b_half_bytes}, {expected_b_half_bytes})"
      )
    if y_read_bytes[pair] != 0:
      fail(f"owner {pair}: unexpected CPU read from Y ({y_read_bytes[pair]}B) — non-FP identity post-op")
    if y_write_bytes[pair] != expected_y_bytes:
      fail(f"owner {pair}: W4 Y write bytes {y_write_bytes[pair]} != expected {expected_y_bytes}")

  # 5. Pass 1 over edges.jsonl (O(parents) <= 512 entries): collect consume tag_meta & release edges
  def _resolve_lo16_owner(ctx: int, gen: int, where: str) -> tuple[int, int]:
    pair = owners_lo16.get((ctx, gen & 0xFFFF))
    if pair is None:
      fail(f"{where}: unowned (ctx={ctx}, gen={gen})")
    return pair

  # (owner, tag) -> (owner, inst, chain, slice_index, operand_group, group_generation, step, consume_edge)
  tag_meta: dict[
    tuple[tuple[int, int], int], tuple[tuple[int, int], int, int, int, int, int, int, int]
  ] = {}
  release_edge: dict[tuple[tuple[int, int], int, int, int], int] = {}
  expected_next_consume: dict[tuple[tuple[int, int], int], tuple[int, int]] = {
    (pair, ch): (0, 0) for pair in owners for ch in (0, 1)
  }

  for row in iter_pair_rows(passive, window, instances=instances):
    edge = int(row["edge"])
    inst = uint(row, "instance", 4)
    row_owner_obj = row.get("owner")
    row_owner: tuple[int, int] | None = None
    if (
      isinstance(row_owner_obj, dict) and "ctx_slot" in row_owner_obj and "ctx_generation" in row_owner_obj
    ):
      row_owner = _resolve_owner(row_owner_obj, owners, owners_lo32, owners_lo16, "edges.owner")
    for op in events(row, "operand"):
      stage = op.get("stage")
      if stage not in ("consume", "release"):
        continue
      op_owner = _resolve_lo16_owner(
        uint(op, "ctx_slot", 1), uint(op, "ctx_generation"), f"operand.{stage}"
      )
      if row_owner is None or op_owner != row_owner:
        fail(
          f"edges.jsonl operand.{stage} edge {edge} inst {inst}: "
          f"op_owner {op_owner} != leased row_owner {row_owner}"
        )
      frag = op.get("fragment")
      if not isinstance(frag, dict):
        fail(f"edges.jsonl operand.{stage} edge {edge} inst {inst}: missing fragment metadata")
      ch = uint(op, "block")
      if ch not in (0, 1):
        fail(f"edges.jsonl operand.{stage} edge {edge}: invalid chain {ch}")
      sidx = uint(frag, "slice_index")
      ggen = uint(frag, "group_generation")
      grp = uint(op, "operand_group", 1)
      fg = first_group_by_slot[slot_by_owner[op_owner]][ch]
      exp_grp = (fg + sidx) & 1
      if grp != exp_grp:
        fail(
          f"edges.jsonl operand.{stage} edge {edge}: owner {op_owner} chain {ch} slice {sidx} "
          f"operand_group {grp} != (first_group={fg} + slice) mod 2 == {exp_grp}"
        )
      if stage == "consume":
        tag_v = op.get("tag")
        if type(tag_v) is not int:
          fail(f"edges.jsonl operand.consume edge {edge}: missing integer tag")
        t_key = (op_owner, tag_v)
        if t_key in tag_meta:
          fail(f"edges.jsonl operand.consume edge {edge}: duplicate consume tag 0x{tag_v:x} for {op_owner}")
        step = uint(op, "step")
        want_s, want_step = expected_next_consume[(op_owner, ch)]
        if (sidx, step) != (want_s, want_step):
          fail(
            f"edges.jsonl operand.consume edge {edge}: owner {op_owner} chain {ch} "
            f"non-monotonic slice/K order (slice={sidx}, step={step}) != expected ({want_s}, {want_step})"
          )
        nxt_step = want_step + 1
        expected_next_consume[(op_owner, ch)] = (
          (want_s + 1, 0) if nxt_step == steps_per_slice else (want_s, nxt_step)
        )
        tag_meta[t_key] = (op_owner, inst, ch, sidx, grp, ggen, step, edge)
      else:
        rel_key = (op_owner, inst, ch, sidx)
        if rel_key in release_edge:
          fail(f"edges.jsonl operand.release edge {edge}: duplicate release for {rel_key}")
        release_edge[rel_key] = edge

  for pair in sorted(owners):
    for ch in (0, 1):
      if expected_next_consume[(pair, ch)] != (expected_slices, 0):
        fail(
          f"owner {pair} chain {ch}: incomplete consume sequence ended at "
          f"{expected_next_consume[(pair, ch)]}, expected ({expected_slices}, 0)"
        )

  # 6. Pass 2 over edges.jsonl grouped by edge (strict O(1) memory — zero O(edges) sets!)
  want_beat_lanes = expected_tk * expected_tn
  slice_macs: dict[tuple[tuple[int, int], int, int], int] = defaultdict(int)
  tag_macs: dict[tuple[tuple[int, int], int], int] = defaultdict(int)
  chain_instances: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  owner_instances: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  all_active_instances: set[int] = set()
  pe_block_cursor: dict[tuple[tuple[int, int], int, int], tuple[int, int]] = {}
  last_slice_mac_edge: dict[tuple[tuple[int, int], int, int], int] = {}
  first_drain_edge: dict[tuple[tuple[int, int], int], int] = {}
  max_l_ggen: dict[tuple[tuple[int, int], int, int], int] = {}
  group_active_slice: dict[tuple[tuple[int, int], int, int], tuple[int, int]] = {}
  adjacent_lm_counts: dict[tuple[tuple[int, int], int], int] = {(p, ch): 0 for p in owners for ch in (0, 1)}
  adjacent_lm_samples: dict[tuple[tuple[int, int], int], list[dict[str, int]]] = {
    (p, ch): [] for p in owners for ch in (0, 1)
  }

  # O(1) honest overlap counters (min/max windows + exact same-edge handshake counts)
  inst_min: dict[int, int] = {}
  inst_max: dict[int, int] = {}
  own_min: dict[tuple[int, int], int] = {}
  own_max: dict[tuple[int, int], int] = {}
  intra_same_edge: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  cross_owner_same_edge_vme = 0
  same_edge_4vme = 0

  def _process_edge_batch(edge: int, rows: list[dict[str, Any]]) -> None:
    nonlocal cross_owner_same_edge_vme, same_edge_4vme
    edge_insts_computing: set[int] = set()
    edge_owners_computing: set[tuple[int, int]] = set()
    edge_owner_insts: dict[tuple[int, int], set[int]] = defaultdict(set)

    for row in rows:
      inst = uint(row, "instance", 4)
      row_owner_obj = row.get("owner")
      row_owner: tuple[int, int] | None = None
      if (
        isinstance(row_owner_obj, dict)
        and "ctx_slot" in row_owner_obj
        and "ctx_generation" in row_owner_obj
      ):
        row_owner = _resolve_owner(row_owner_obj, owners, owners_lo32, owners_lo16, "edges.owner")

      # Track D drain first edge per (owner, chain)
      for dr in events(row, "D"):
        if row_owner is None:
          fail(f"edges.jsonl D edge {edge} inst {inst}: unowned drain")
        ch_d = uint(dr, "logical_chain") if dr.get("logical_chain") is not None else uint(dr, "block")
        first_drain_edge.setdefault((row_owner, ch_d), edge)

      # Strict L event validation + live-group release protection (NOTE-1: edge > prev_release_edge)
      l_slices_this_row: list[tuple[tuple[int, int], int, int, int]] = []
      for item in events(row, "L"):
        l_owner = _resolve_lo16_owner(uint(item, "ctx_slot", 1), uint(item, "ctx_generation"), "edges.L")
        if row_owner is None or l_owner != row_owner:
          fail(
            f"edges.jsonl L edge {edge} inst {inst}: cross-context operand group overwrite "
            f"(l_owner={l_owner} != leased row_owner={row_owner})"
          )
        frag = item.get("fragment")
        if not isinstance(frag, dict):
          fail(f"edges.jsonl L edge {edge} inst {inst}: missing fragment metadata")
        ch_l = uint(item, "block")
        if ch_l not in (0, 1):
          fail(f"edges.jsonl L edge {edge} inst {inst}: invalid chain {ch_l}")
        sidx_l = uint(frag, "slice_index")
        ggen_l = uint(frag, "group_generation")
        grp_l = uint(item, "operand_group", 1)
        fg = first_group_by_slot[slot_by_owner[l_owner]][ch_l]
        exp_grp = (fg + sidx_l) & 1
        if grp_l != exp_grp:
          fail(
            f"edges.jsonl L edge {edge} inst {inst}: owner {l_owner} chain {ch_l} slice {sidx_l} "
            f"operand_group {grp_l} != (first_group={fg} + slice) mod 2 == {exp_grp}"
          )
        g_key = (l_owner, inst, grp_l)
        prev_gg = max_l_ggen.get(g_key, 0)
        if ggen_l < prev_gg:
          fail(f"edges.jsonl L edge {edge} inst {inst} group {grp_l}: group_generation regressed")
        max_l_ggen[g_key] = ggen_l
        prev_ch_sl = group_active_slice.get(g_key)
        if prev_ch_sl is not None and prev_ch_sl != (ch_l, sidx_l):
          prev_ch, prev_sl = prev_ch_sl
          prev_rel = release_edge.get((l_owner, inst, prev_ch, prev_sl))
          if prev_rel is None or not (edge > prev_rel):
            fail(
              f"edges.jsonl L edge {edge} inst {inst} group {grp_l}: premature live-group overwrite "
              f"of chain {prev_ch} slice {prev_sl} (release_edge={prev_rel}) by chain {ch_l} slice {sidx_l}"
            )
        group_active_slice[g_key] = (ch_l, sidx_l)
        l_slices_this_row.append((l_owner, ch_l, sidx_l, grp_l))

      # Strict M compute beat validation (100% of beats including strip=0,1,2 via Pass-1 tag_meta)
      m_slices_this_row: list[tuple[tuple[int, int], int, int, int]] = []
      for comp in events(row, "compute"):
        vlanes = int(comp.get("valid_lanes", 0))
        if vlanes <= 0:
          continue
        if vlanes != want_beat_lanes:
          fail(
            f"edges.jsonl compute edge {edge} inst {inst}: valid_lanes={vlanes} "
            f"!= expected full-width {want_beat_lanes}"
          )
        tag_v = comp.get("tag")
        if row_owner is None or type(tag_v) is not int or (row_owner, tag_v) not in tag_meta:
          fail(
            f"edges.jsonl compute edge {edge} inst {inst}: "
            f"tag {(row_owner, tag_v)!r} missing from Pass-1 tag_meta"
          )
        m_owner, m_inst, m_ch, m_sidx, m_grp, _m_ggen, m_step, _c_edge = tag_meta[(row_owner, tag_v)]
        if row_owner != m_owner or inst != m_inst:
          fail(
            f"edges.jsonl compute edge {edge} inst {inst}: owner/inst mismatch "
            f"({row_owner}, {inst}) != tag_meta ({m_owner}, {m_inst})"
          )
        pe_blk = uint(comp, "pe_block", 4)
        cur_key = (m_owner, m_ch, pe_blk)
        prev_cur = pe_block_cursor.get(cur_key)
        if prev_cur is not None and (m_sidx, m_step) < prev_cur:
          fail(
            f"edges.jsonl compute edge {edge} inst {inst}: non-monotonic slice/K order on "
            f"pe_block={pe_blk}: {(m_sidx, m_step)} < {prev_cur}"
          )
        pe_block_cursor[cur_key] = (m_sidx, m_step)
        slice_macs[(m_owner, m_ch, m_sidx)] += vlanes
        tag_macs[(m_owner, tag_v)] += vlanes
        last_slice_mac_edge[(m_owner, m_ch, m_sidx)] = edge
        chain_instances[m_owner][m_ch].add(inst)
        owner_instances[m_owner].add(inst)
        all_active_instances.add(inst)
        inst_min[inst] = edge if inst not in inst_min else min(inst_min[inst], edge)
        inst_max[inst] = edge if inst not in inst_max else max(inst_max[inst], edge)
        own_min[m_owner] = edge if m_owner not in own_min else min(own_min[m_owner], edge)
        own_max[m_owner] = edge if m_owner not in own_max else max(own_max[m_owner], edge)
        _touch_eng(m_owner, edge)
        edge_insts_computing.add(inst)
        edge_owners_computing.add(m_owner)
        edge_owner_insts[m_owner].add(inst)
        m_slices_this_row.append((m_owner, m_ch, m_sidx, m_grp))

      # Exact same-edge, same-(owner, inst, chain) L(j+1) & M(j) handshake check
      if l_slices_this_row and m_slices_this_row:
        hit_chains: set[tuple[tuple[int, int], int]] = set()
        for l_own, l_ch, l_sl, l_grp in l_slices_this_row:
          for m_own, m_ch, m_sl, m_grp in m_slices_this_row:
            if l_own == m_own and l_ch == m_ch and l_sl == m_sl + 1 and l_grp != m_grp:
              ck = (l_own, l_ch)
              if ck not in hit_chains:
                hit_chains.add(ck)
                adjacent_lm_counts[ck] += 1
                if len(adjacent_lm_samples[ck]) < 8:
                  adjacent_lm_samples[ck].append(
                    {"edge": edge, "instance": inst, "m_slice": m_sl, "l_slice": l_sl, "l_group": l_grp}
                  )

    for pair, iset in edge_owner_insts.items():
      if len(iset) >= 2:
        intra_same_edge[pair] += 1
    if len(edge_owners_computing) >= 2:
      cross_owner_same_edge_vme += 1
    if {0, 1, 2, 3}.issubset(edge_insts_computing):
      same_edge_4vme += 1

  cur_edge: int | None = None
  batch: list[dict[str, Any]] = []
  for row in iter_pair_rows(passive, window, instances=instances):
    e = int(row["edge"])
    if cur_edge is None:
      cur_edge = e
    elif e != cur_edge:
      _process_edge_batch(cur_edge, batch)
      batch = []
      cur_edge = e
    batch.append(row)
  if batch and cur_edge is not None:
    _process_edge_batch(cur_edge, batch)

  # 7. Check per-(owner, chain) 8-slice totals, per-parent beat completeness, all releases, and L(j+1)&M(j)
  want_parent_macs = 16 * expected_tn * expected_tk
  for t_key, meta in tag_meta.items():
    got_pm = tag_macs[t_key]
    if got_pm != want_parent_macs:
      fail(
        f"owner {meta[0]} chain {meta[2]} slice {meta[3]} step {meta[6]} tag 0x{t_key[1]:x}: "
        f"parent MACs {got_pm} != expected {want_parent_macs}"
      )
  want_slice_macs = 16 * expected_tn * expected_slice_k
  for pair in sorted(owners):
    for ch in (0, 1):
      if len(chain_instances[pair][ch]) != 1:
        fail(
          f"owner {pair} chain {ch}: expected 1 pinned VME instance, "
          f"saw {sorted(chain_instances[pair][ch])}"
        )
      (ch_inst,) = chain_instances[pair][ch]
      for sl_idx in range(expected_slices):
        got_sm = slice_macs[(pair, ch, sl_idx)]
        if got_sm != want_slice_macs:
          fail(f"owner {pair} chain {ch} slice {sl_idx}: MACs {got_sm} != expected {want_slice_macs}")
        if (pair, ch_inst, ch, sl_idx) not in release_edge:
          fail(f"owner {pair} chain {ch} inst {ch_inst} slice {sl_idx}: missing operand.release event")
      last_m = last_slice_mac_edge.get((pair, ch, expected_slices - 1))
      first_d = first_drain_edge.get((pair, ch))
      if last_m is None or first_d is None or not (last_m < first_d):
        fail(
          f"owner {pair} chain {ch}: final slice {expected_slices - 1} MAC ({last_m}) "
          f"did not complete before D drain ({first_d})"
        )
      if adjacent_lm_counts[(pair, ch)] < 1:
        fail(
          f"owner {pair} chain {ch}: zero adjacent-slice L(j+1) & M(j) common-edge handshakes "
          f"(required >= 1 on every chain)"
        )
    if len(owner_instances[pair]) != 2:
      fail(f"owner {pair}: expected 2 distinct physical VME instances, saw {sorted(owner_instances[pair])}")
  if len(owners) == 2 and all_active_instances != {0, 1, 2, 3}:
    fail(
      f"dual mode expected 4 distinct physical VME instances {{0,1,2,3}}, "
      f"saw {sorted(all_active_instances)}"
    )

  # 8. O(1) streaming RVV FALU check (edges_out=None, zero O(edges) set allocation!)
  falu_elems = _pair_falu_active_elements(
    probe_dir, last_edge=last_edge, owners=owners, owners_lo16=owners_lo16, edges_out=None
  )
  want_cvt = 2 * 16 * expected_tn
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != 0 or got[FALU_CMP] != 0 or got[FALU_TBL] != 0:
      fail(f"owner {pair}: identity or extra FP post-op detected in rvv_falu_uop: {got}")
    if got[FALU_CVT] != want_cvt:
      fail(f"owner {pair}: drain CVT active elements {got[FALU_CVT]} != expected {want_cvt}")

  # 9. O(1) honest overlap summary
  intra_span: dict[str, int] = {}
  for pair in sorted(owners):
    ia, ib = sorted(owner_instances[pair])
    intra_span[f"ctx{pair[0]}_gen{pair[1]}"] = max(
      0, min(inst_max[ia], inst_max[ib]) - max(inst_min[ia], inst_min[ib])
    )
  overlap_info: dict[str, Any] | None = None
  if require_dual_overlap:
    overlap_info = _verify_dual_temporal_overlap(
      probe_dir,
      probe_req,
      passive_run=passive_run,
      instances=instances,
      last_edge=last_edge,
      owners=owners,
      owners_lo32=owners_lo32,
      owners_lo16=owners_lo16,
    )
    p0, p1 = sorted(owners)
    eng_ov_start = max(eng_min[p0], eng_min[p1])
    eng_ov_end = min(eng_max[p0], eng_max[p1])
    if eng_ov_start >= eng_ov_end:
      fail(f"dual run has ZERO active-engine interleaved span overlap ([{eng_ov_start}, {eng_ov_end}])")
    if require_cross_owner_vme_overlap and cross_owner_same_edge_vme <= 0:
      fail("dual run has ZERO cross-owner same-edge VME MAC handshakes")
    vme_span_ov = max(0, min(own_max[p0], own_max[p1]) - max(own_min[p0], own_min[p1]))
    overlap_info.update(
      {
        "vme_compute_windows_by_owner": {
          f"ctx{c}_gen{g}": [own_min[(c, g)], own_max[(c, g)]] for c, g in sorted(owners)
        },
        "vme_compute_windows_by_instance": {
          str(inst): [inst_min[inst], inst_max[inst]] for inst in sorted(inst_min)
        },
        "intra_owner_vme_interleaved_span_edges": intra_span,
        "intra_owner_same_edge_vme_mac_beats": {
          f"ctx{c}_gen{g}": intra_same_edge[(c, g)] for c, g in sorted(owners)
        },
        "cross_owner_engine_interleaved_span_window": [eng_ov_start, eng_ov_end],
        "cross_owner_engine_interleaved_span_edges": eng_ov_end - eng_ov_start,
        "cross_owner_vme_interleaved_span_edges": vme_span_ov,
        "cross_owner_same_edge_vme_mac_beats": cross_owner_same_edge_vme,
        "same_edge_4vme_mac_beats": same_edge_4vme,
        "cross_owner_parallel_4vme_compute_observed": bool(same_edge_4vme > 0),
      }
    )

  return {
    "kloop_preload_verified": True,
    "substitutes_for_triple_lmd": False,
    "slot_markers": slot_markers,
    "per_owner_chain_macs": {
      f"ctx{c}_gen{g}": {
        str(ch): sum(slice_macs[((c, g), ch, sl_i)] for sl_i in range(expected_slices)) for ch in (0, 1)
      }
      for c, g in sorted(owners)
    },
    "adjacent_lm_edges_by_owner_chain": {
      f"ctx{c}_gen{g}_c{ch}": adjacent_lm_counts[((c, g), ch)] for c, g in sorted(owners) for ch in (0, 1)
    },
    "adjacent_lm_samples": {
      f"ctx{c}_gen{g}_c{ch}": adjacent_lm_samples[((c, g), ch)] for c, g in sorted(owners) for ch in (0, 1)
    },
    "all_active_instances": sorted(all_active_instances),
    "intra_owner_vme_interleaved_span_edges": intra_span,
    "intra_owner_same_edge_vme_mac_beats": {
      f"ctx{c}_gen{g}": intra_same_edge[(c, g)] for c, g in sorted(owners)
    },
    "dual_overlap": overlap_info,
    "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    "streams": measure_capture_stream_sizes(passive),
  }


def verify_kloop_serial_control(
  dest: Path,
  launch: V4Launch,
  report: Mapping[str, Any],
  *,
  expected_k: int = 256,
  expected_tn: int = 16,
  expected_tk: int = 2,
) -> dict[str, Any]:
  """Non-vacuous verifier for Ex3 serial non-preload control (`source=='vrf'`, 131,072 MACs, 0 L/M)."""
  _require_v4_dual_slots(report)
  normal = dest / "normal"
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  window = read_pair_window(normal, passive)
  owners, owners_lo32, owners_lo16, slot_by_owner = _build_owner_maps(report)
  policies, _text_bases, _slot_text = _slot_policies_and_bases(launch)

  expected_a_bytes = expected_k * 32
  expected_b_bytes = 2 * expected_k * 32
  expected_y_bytes = 2 * 16 * expected_tn * 2
  want_owner_macs = 2 * 16 * expected_tn * expected_k

  # 1. Policy check: must genuinely use source='vrf' on both chains (non-preload control)
  y_frame_offset_by_slot: dict[str, int] = {}
  for slot in set(slot_by_owner.values()):
    pol = policies[slot]
    chains = pol["chains"]
    if len(chains) != 2:
      fail(f"serial control slot {slot}: expected 2 chains, got {len(chains)}")
    for c_idx, ch in enumerate(chains):
      if ch.get("source") != "vrf":
        fail(f"serial control slot {slot} chain {c_idx}: expected source='vrf', got {ch.get('source')!r}")
      if int(ch["k"]) != expected_k or int(ch["n"]) != expected_tn or int(ch["m"]) != 16:
        fail(f"serial control slot {slot} chain {c_idx}: shape mismatch")
    out_moves = [a for a in pol["actions"] if a["kind"] == "move" and a["direction"] == "frame_to_l2"]
    if len(out_moves) != 1:
      fail(f"serial control slot {slot}: expected single outbound Y move, got {len(out_moves)}")
    y_frame_offset_by_slot[slot] = int(out_moves[0]["frame_offset"])

  # 2. Strict zero preload L events & zero adjacent L/M overlap in edges.jsonl + report
  se = report["streaming_edges"]
  if int(se.get("l_events") or 0) != 0:
    fail(
      f"serial control observed non-zero preload l_events={se.get('l_events')} (preload overlap forbidden)"
    )
  og = se.get("operand_groups") or {}
  if int(og.get("same_chain_lm_edges") or 0) != 0:
    fail(
      f"serial control observed non-zero same_chain_lm_edges={og.get('same_chain_lm_edges')} "
      f"(serial control must have zero L/M overlap)"
    )

  # Stream edges.jsonl directly to reject tampered L events even if report.json was stale
  for row in iter_pair_rows(passive, window, instances=instances):
    if events(row, "L"):
      fail(f"serial control edges.jsonl edge {row['edge']}: forbidden preload L event in serial control")

  # 3. Verify stall_and_am: zero preload_{fill,l_write,mac} and exact 131,072 vrf_mac per owner
  vrf_macs: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  for row in iter_v4_probe_stream(
    probe_dir / "stall_and_am.jsonl",
    stream="stall_and_am",
    request_bounds=probe_req["streams"]["stall_and_am"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    sdk = str(row["source_delivery_kind"])
    if sdk in ("preload_fill", "preload_l_write", "preload_mac"):
      fail(f"serial control stall_and_am edge {row['edge']}: forbidden preload activity {sdk!r}")
    if sdk == "vrf_mac":
      pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "stall_and_am.owner")
      vrf_macs[pair] += int(row["effective_work"])
  for pair in sorted(owners):
    if vrf_macs[pair] != want_owner_macs:
      fail(
        f"serial control owner {pair}: vrf_mac effective work {vrf_macs[pair]} "
        f"!= expected {want_owner_macs}"
      )

  # 4. Exact MFE A/B/Y + zero Y W4 reads + zero FP identity post-op
  a_in: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b_in: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_out: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  y_ack: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ek, direction, foff, blen = (
      str(row["event_kind"]),
      str(row["direction"]),
      int(row["frame_offset"]),
      int(row["byte_length"]),
    )
    if ek == "submit" and direction == "inbound":
      if foff == 0:
        a_in[pair] += blen
      elif foff == expected_a_bytes:
        b_in[pair] += blen
      else:
        fail(f"serial control owner {pair}: unexpected inbound offset {foff}")
    elif ek == "submit" and direction == "outbound":
      y_out[pair] += blen
    elif ek == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      y_ack[pair] += blen
  for pair in sorted(owners):
    if a_in[pair] != expected_a_bytes or b_in[pair] != expected_b_bytes:
      fail(f"serial control owner {pair}: inbound MFE ({a_in[pair]}, {b_in[pair]}) mismatch")
    if y_out[pair] != expected_y_bytes or y_ack[pair] != expected_y_bytes:
      fail(f"serial control owner {pair}: outbound Y MFE ({y_out[pair]}, {y_ack[pair]}) mismatch")

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    if str(row["path_kind"]) not in ("vec_req", "scalar_req"):
      continue
    addr = int(row["addr"])
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
    y_off = y_frame_offset_by_slot[slot_by_owner[pair]]
    if int(str(row["byte_enable"]), 16) == 0 and y_off <= foff < y_off + expected_y_bytes:
      fail(f"serial control owner {pair}: unexpected CPU read from Y (non-FP identity post-op)")

  falu_elems = _pair_falu_active_elements(
    probe_dir, last_edge=last_edge, owners=owners, owners_lo16=owners_lo16, edges_out=None
  )
  want_cvt = 2 * 16 * expected_tn
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != 0 or got[FALU_CMP] != 0 or got[FALU_TBL] != 0 or got[FALU_CVT] != want_cvt:
      fail(f"serial control owner {pair}: unexpected RVV FALU uops {got} (want CVT={want_cvt} only)")

  return {
    "serial_control_verified": True,
    "vrf_macs_by_owner": {f"ctx{c}_gen{g}": vrf_macs[(c, g)] for c, g in sorted(owners)},
    "l_events": 0,
    "same_chain_lm_edges": 0,
  }


def _task_key_tuple(fields: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
  """Normalize a 5-tuple task_key from admissions or boundary.json messages."""
  return (
    _parse_int_or_hex(fields["launch_generation"], "task_key.launch_generation"),
    _parse_int_or_hex(fields["root_launch_generation"], "task_key.root_launch_generation"),
    _parse_int_or_hex(fields["dispatch_ordinal"], "task_key.dispatch_ordinal"),
    _parse_int_or_hex(fields["task_id"], "task_key.task_id"),
    _parse_int_or_hex(fields["context_handle"], "task_key.context_handle"),
  )


def verify_matmul_relu_fusion(
  dest: Path,
  launch: V4Launch,
  report: Mapping[str, Any],
  *,
  inplace: bool = False,
  expected_k: int = 32,
  expected_tn: int = 16,
  expected_tk: int = 2,
  c_frame_offset: int = 4096,
  y_frame_offset: int = 3072,
  zero_frame_offset: int = 5120,
  require_dual_overlap: bool = False,
  require_cross_owner_vme_overlap: bool = False,
  require_at06_same_owner_rvv_matrix_overlap: bool = False,
) -> dict[str, Any]:
  """Verify Ex4 (`cu_n4_matmul_relu`) out-of-place or legal in-place ReLU fusion on live N=4 traces.

  Enforces Plan §4.2, §4.4, §5.1-§5.2, §7.1-§7.2, and all CP1/2 BLOCKER-1..4 / CONCERN-1..3 / NOTE-1..2
  invariants strictly in O(1) memory:
    1. Policy DAG: exact `narrow_rne(fmax(widen_bf16_fp32(narrow_rne(chain_acc)), const_fp32(0)))`,
       single outbound Y MOVE (no C/zero outbound move), `last_use == final_matrix_wait [3, 4]`.
    2. W1 `MATRIX_LAST_USE` conservation: per-owner exact 1 commit/receipt/ack/retire with
       `last_use_locked == 1`, strict `seq` order, and dual-safe `reserved_pairs`/`reserved_terminals`
       conservation.
    3. MFE W6 + `boundary.json` common epilogue: single A/B/Y moves, ZERO outbound L2 traffic for C or
       zero, exact `submit.terminal_id == wait_release.wait_event` matching (NOTE-1), `INPUT_RELEASED`,
       `OUTPUT_READY`, and full `RETIRE_READY < RETIRE < TASK_COMPLETION (DONE, fault=0)` chain.
    4. W4 payload uniform bit-offset decoding `(addr - _FRAME_CPU_BASE) + b` + `(owner, channel, req_id)`
       `req -> rsp` visible-edge correlation (BLOCKER-1 + NOTE-2): exact `zero`, `C`, and `Y` byte
       causality, including strict WAR `w1_vis < r_req <= r_rsp < w2_req <= w2_vis < first_y_submit_edge`
       for legal in-place mode.
    5. Matrix phase (full Ex2 invariants: 16,384 MACs/owner, 16 TK2 parents/chain, 2 VMEs/owner,
       `{0,1,2,3}` in dual) + split `FALU_CVT` (`512` pre-`tile_lu` drain + `512` post-`tile_lu` ReLU)
       + `FALU_CMP == 512` + `max_drain_edge < tile_lu_edge < min_relu_cmp_edge <= max_relu_cmp_edge <
       last_y_vis_edge`.
    6. Dynamically measured `same_owner_rvv_relu_matrix_overlap_edges` (== 0 for serial Ex4), explicit
       `substitutes_for_at06_rvv_matrix_overlap = False`, and failing AT-06 gate when
       `require_at06_same_owner_rvv_matrix_overlap=True`.
  """
  if inplace and c_frame_offset != y_frame_offset:
    fail(f"inplace=True requires c_frame_offset ({c_frame_offset}) == y_frame_offset ({y_frame_offset})")
  if not inplace and c_frame_offset == y_frame_offset:
    fail(f"inplace=False requires disjoint c_frame_offset and y_frame_offset (both {c_frame_offset})")

  _require_v4_dual_slots(report)
  normal = dest / "normal"
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  window = read_pair_window(normal, passive)
  owners, owners_lo32, owners_lo16, slot_by_owner = _build_owner_maps(report)
  policies, text_bases, slot_text = _slot_policies_and_bases(launch)

  expected_a_bytes = 2 * 16 * expected_k
  expected_b_bytes = 2 * 2 * expected_tn * expected_k
  expected_b_half = expected_b_bytes // 2
  expected_y_bytes = 2 * 2 * 16 * expected_tn
  expected_c_bytes = expected_y_bytes
  expected_zero_bytes = 32

  # Map 5-tuple task_key -> owner (ctx_slot, ctx_generation) from admissions
  owner_by_task_key: dict[tuple[int, int, int, int, int], tuple[int, int]] = {}
  for adm in events(window, "admissions"):
    own = adm["owner"]
    pair = (int(own["ctx_slot"]), int(own["ctx_generation"]))
    owner_by_task_key[_task_key_tuple(own["task_key"])] = pair
  if set(owner_by_task_key.values()) != owners:
    fail(f"admissions task_key map mismatch: {sorted(owner_by_task_key.values())} != {sorted(owners)}")

  # 1. Policy DAG & last_use structural verification
  for slot in sorted(set(slot_by_owner.values())):
    pol = policies[slot]
    if pol.get("schema") != "cn_cu_setup_policy/v4":
      fail(f"slot {slot}: expected cn_cu_setup_policy/v4, got {pol.get('schema')!r}")
    if int(pol.get("task_pairs", -1)) != 2:
      fail(f"slot {slot}: Ex4 requires task_pairs=2, got {pol.get('task_pairs')}")
    chains = pol["chains"]
    cins = pol["chain_inputs"]
    vals = pol["values"]
    outs = pol["outputs"]
    if len(chains) != 2 or len(cins) != 2 or len(outs) != 2:
      fail(f"slot {slot}: Ex4 expects 2 chains, 2 chain_inputs, 2 outputs")
    if int(cins[0]["a"]) != int(cins[1]["a"]):
      fail(f"slot {slot}: chains 0 and 1 must share the same A value node")
    if int(cins[0]["b"]) == int(cins[1]["b"]):
      fail(f"slot {slot}: chains 0 and 1 must use distinct B value nodes")
    for c_idx, ch in enumerate(chains):
      if ch.get("source") != "vrf":
        fail(f"slot {slot} chain {c_idx}: expected source='vrf', got {ch.get('source')!r}")
      if int(ch["m"]) != 16 or int(ch["n"]) != expected_tn or int(ch["k"]) != expected_k:
        fail(f"slot {slot} chain {c_idx}: shape != (16,{expected_tn},{expected_k})")
      if int(ch["m_mask"]) != 0xFFFF or int(ch["n_mask"]) != ((1 << expected_tn) - 1):
        fail(f"slot {slot} chain {c_idx}: non-full-width masks")

    # Verify exact Ex4 DAG: narrow_rne(fmax(widen_bf16_fp32(narrow_rne(chain_acc(ch, 0))), const_fp32(0)))
    for o_idx, seg in enumerate(outs):
      n_out = vals[int(seg["value_id"])]
      if n_out.get("op") != "narrow_rne" or len(n_out.get("in", ())) != 1:
        fail(f"slot {slot} outputs[{o_idx}]: expected outer narrow_rne, got {n_out}")
      n_fmax = vals[int(n_out["in"][0])]
      if n_fmax.get("op") != "fmax" or len(n_fmax.get("in", ())) != 2:
        fail(f"slot {slot} outputs[{o_idx}]: expected fmax inside narrow_rne, got {n_fmax}")
      c_a = vals[int(n_fmax["in"][0])]
      c_b = vals[int(n_fmax["in"][1])]
      if c_a.get("op") == "const_fp32" and c_b.get("op") == "widen_bf16_fp32":
        c_const, c_widen = c_a, c_b
      elif c_a.get("op") == "widen_bf16_fp32" and c_b.get("op") == "const_fp32":
        c_widen, c_const = c_a, c_b
      else:
        fail(
          f"slot {slot} outputs[{o_idx}]: elided intermediate narrow_rne or invalid fmax inputs: "
          f"({c_a.get('op')!r}, {c_b.get('op')!r})"
        )
      if int(c_const.get("bits", -1)) != 0:
        fail(f"slot {slot} outputs[{o_idx}]: fmax constant must be +0.0 (0x0), got {c_const.get('bits')!r}")
      if len(c_widen.get("in", ())) != 1:
        fail(f"slot {slot} outputs[{o_idx}]: invalid widen_bf16_fp32 arity")
      n_mid = vals[int(c_widen["in"][0])]
      if n_mid.get("op") != "narrow_rne" or len(n_mid.get("in", ())) != 1:
        fail(f"slot {slot} outputs[{o_idx}]: elided intermediate narrow_rne before widen: got {n_mid}")
      n_acc = vals[int(n_mid["in"][0])]
      if n_acc.get("op") != "chain_acc" or int(n_acc["chain"]) != o_idx or int(n_acc["occurrence"]) != 0:
        fail(f"slot {slot} outputs[{o_idx}]: expected chain_acc(chain={o_idx}, occ=0), got {n_acc}")

    lu_pol = pol.get("last_use")
    if (
      not isinstance(lu_pol, Mapping)
      or lu_pol.get("mode") != "final_matrix_wait"
      or int(lu_pol.get("final_phase", -1)) != 0
      or sorted(int(e) for e in lu_pol.get("wait_events", ())) != [3, 4]
    ):
      fail(f"slot {slot}: invalid Ex4 last_use policy: {lu_pol!r}")

    out_moves = [a for a in pol["actions"] if a["kind"] == "move" and a["direction"] == "frame_to_l2"]
    if len(out_moves) != 1:
      fail(f"slot {slot}: expected single outbound Y move, got {len(out_moves)}")
    if (
      int(out_moves[0]["frame_offset"]) != y_frame_offset
      or int(out_moves[0]["byte_length"]) != expected_y_bytes
    ):
      fail(
        f"slot {slot}: outbound move ({out_moves[0]['frame_offset']}:{out_moves[0]['byte_length']}) "
        f"!= expected Y ({y_frame_offset}:{expected_y_bytes})"
      )

  # 2. W1 budget & MATRIX_LAST_USE verification (BLOCKER-3)
  w1_rows = list(
    iter_v4_probe_stream(
      probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=probe_req["streams"]["w1_budget"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    )
  )
  lu_quota = check_v4_last_use_quota(w1_rows, instances=instances, require_early_overlap=False)
  w1_ev_seqs: dict[tuple[int, int], dict[str, list[int]]] = {
    p: {
      "group_admit": [],
      "tile_matrix_last_use_commit": [],
      "group_last_use_receipt": [],
      "group_last_use_ack": [],
      "group_retire": [],
    }
    for p in owners
  }
  tile_lu_edge: dict[tuple[int, int], int] = {}
  acked_lu = 0
  retired_owners = 0
  final_ack_row: dict[str, Any] | None = None
  final_retire_row: dict[str, Any] | None = None
  for row in w1_rows:
    ek = str(row.get("event_kind", ""))
    if ek not in (
      "group_admit",
      "tile_matrix_last_use_commit",
      "group_last_use_receipt",
      "group_last_use_ack",
      "group_retire",
    ):
      continue
    own_obj = row.get("owner")
    if not isinstance(own_obj, dict):
      fail(f"w1_budget {ek}: missing owner object")
    pair = _resolve_owner(own_obj, owners, owners_lo32, owners_lo16, f"w1_budget.{ek}")
    seq = int(row["seq"])
    w1_ev_seqs[pair][ek].append(seq)
    if ek in ("tile_matrix_last_use_commit", "group_last_use_receipt", "group_last_use_ack"):
      if int(row["last_use_locked"]) != 1:
        fail(f"w1_budget owner {pair} {ek}: expected last_use_locked=1")
    if ek == "tile_matrix_last_use_commit":
      edge_v = row.get("edge")
      if type(edge_v) is not int or edge_v < 1 or edge_v > last_edge:
        fail(f"w1_budget owner {pair}: tile_matrix_last_use_commit missing valid DUT edge ({edge_v!r})")
      tile_lu_edge[pair] = edge_v
    elif ek == "group_last_use_ack":
      acked_lu += 1
      rp = int(row["reserved_pairs"])
      max_allowed_pairs = 2 * (len(owners) - acked_lu)
      if rp > max_allowed_pairs:
        fail(
          f"w1_budget owner {pair}: group_last_use_ack reserved_pairs={rp} > "
          f"expected upper bound {max_allowed_pairs} after {acked_lu}/{len(owners)} acks"
        )
      if acked_lu == len(owners):
        final_ack_row = row
        exp_terms = 4 * (len(owners) - retired_owners)
        if rp != 0 or int(row["reserved_terminals"]) != exp_terms:
          fail(
            f"w1_budget final group_last_use_ack: (pairs={rp}, terms={row['reserved_terminals']}) "
            f"!= expected (0, {exp_terms})"
          )
    elif ek == "group_retire":
      retired_owners += 1
      if retired_owners == len(owners):
        final_retire_row = row
        if int(row["reserved_pairs"]) != 0 or int(row["reserved_terminals"]) != 0:
          fail(
            f"w1_budget final group_retire: non-zero residual "
            f"(pairs={row['reserved_pairs']}, terms={row['reserved_terminals']})"
          )

  if lu_quota["max_reserved_pairs"] != 2 * len(owners):
    fail(f"w1_budget max_reserved_pairs={lu_quota['max_reserved_pairs']} != {2 * len(owners)}")
  if lu_quota["max_reserved_terminals"] != 8 * len(owners):
    fail(f"w1_budget max_reserved_terminals={lu_quota['max_reserved_terminals']} != {8 * len(owners)}")
  for pair in sorted(owners):
    evs = w1_ev_seqs[pair]
    for ek in (
      "group_admit",
      "tile_matrix_last_use_commit",
      "group_last_use_receipt",
      "group_last_use_ack",
      "group_retire",
    ):
      if len(evs[ek]) != 1:
        fail(f"owner {pair}: missing MATRIX_LAST_USE / W1 lifecycle event {ek} (count={len(evs[ek])})")
    s_admit = evs["group_admit"][0]
    s_commit = evs["tile_matrix_last_use_commit"][0]
    s_rcpt = evs["group_last_use_receipt"][0]
    s_ack = evs["group_last_use_ack"][0]
    s_ret = evs["group_retire"][0]
    if not (s_admit < s_commit < s_rcpt < s_ack < s_ret):
      fail(
        f"owner {pair}: non-causal W1 MATRIX_LAST_USE seq order "
        f"admit={s_admit}, commit={s_commit}, rcpt={s_rcpt}, ack={s_ack}, retire={s_ret}"
      )
  if final_ack_row is None or final_retire_row is None:
    fail("w1_budget missing final MATRIX_LAST_USE ack or final group_retire")

  # 3. MFE W6: A once, B once, Y once, ZERO C/zero L2 traffic, exact terminal_id == wait_event (NOTE-1)
  a_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  b_moves: dict[tuple[int, int], list[int]] = defaultdict(list)
  other_in_moves: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
  y_submits: dict[tuple[int, int], list[int]] = defaultdict(list)
  first_y_submit_edge: dict[tuple[int, int], int] = {}
  last_y_ack_edge: dict[tuple[int, int], int] = {}
  y_acks: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  in_a_tid: dict[tuple[int, int], str] = {}
  in_b_tid: dict[tuple[int, int], str] = {}
  y_tid: dict[tuple[int, int], str] = {}
  wait_release_by_tid: dict[tuple[tuple[int, int], str], list[int]] = defaultdict(list)
  mfe_engine_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}

  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ek = str(row["event_kind"])
    direction = str(row["direction"])
    foff = int(row["frame_offset"])
    blen = int(row["byte_length"])
    edge = int(row["edge"])
    if direction in ("inbound", "outbound") and ek in (
      "submit",
      "seg_req",
      "seg_resp",
      "local_close",
      "remote_write_ack",
    ):
      mfe_engine_edges[pair].add(edge)
    if direction == "outbound" and ek in (
      "submit",
      "seg_req",
      "seg_resp",
      "local_close",
      "remote_write_ack",
    ):
      if not (y_frame_offset <= foff and foff + blen <= y_frame_offset + expected_y_bytes):
        fail(
          f"owner {pair}: forbidden outbound L2 traffic outside Y (intermediate C/zero L2 leak): "
          f"event={ek} frame={foff}:{blen} (expected within Y {y_frame_offset}:{expected_y_bytes})"
        )
    if ek == "submit" and direction == "inbound":
      tid = str(row.get("terminal_id", ""))
      if foff == 0 and blen == expected_a_bytes:
        a_moves[pair].append(blen)
        in_a_tid[pair] = tid
      elif foff == expected_a_bytes and blen == expected_b_bytes:
        b_moves[pair].append(blen)
        in_b_tid[pair] = tid
      else:
        other_in_moves[pair].append((foff, blen))
    elif ek == "submit" and direction == "outbound":
      y_submits[pair].append(blen)
      first_y_submit_edge.setdefault(pair, edge)
      y_tid[pair] = str(row.get("terminal_id", ""))
    elif ek == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      y_acks[pair] += blen
      last_y_ack_edge[pair] = max(last_y_ack_edge.get(pair, 0), edge)
    elif ek == "wait_release" and int(row.get("w6_state", 0)) == 1:
      wevt = row.get("wait_event")
      if wevt is not None:
        wait_release_by_tid[(pair, str(wevt))].append(edge)

  in_a_wait_edge: dict[tuple[int, int], int] = {}
  in_b_wait_edge: dict[tuple[int, int], int] = {}
  y_wait_edge: dict[tuple[int, int], int] = {}
  for pair in sorted(owners):
    if a_moves[pair] != [expected_a_bytes]:
      fail(f"owner {pair}: A must be moved ONCE ({expected_a_bytes}B), observed {a_moves[pair]}")
    if b_moves[pair] != [expected_b_bytes]:
      fail(f"owner {pair}: B must be moved ONCE ({expected_b_bytes}B), observed {b_moves[pair]}")
    if other_in_moves[pair]:
      fail(f"owner {pair}: unexpected extra inbound moves {other_in_moves[pair]}")
    if y_submits[pair] != [expected_y_bytes] or y_acks[pair] != expected_y_bytes:
      fail(f"owner {pair}: outbound Y submits={y_submits[pair]} ack={y_acks[pair]} != {expected_y_bytes}B")
    wa = wait_release_by_tid.get((pair, in_a_tid[pair]), [])
    wb = wait_release_by_tid.get((pair, in_b_tid[pair]), [])
    wy = wait_release_by_tid.get((pair, y_tid[pair]), [])
    if len(wa) != 1 or len(wb) != 1 or len(wy) != 1:
      fail(
        f"owner {pair}: expected exact 1 wait_release per MFE submit terminal_id (A={wa}, B={wb}, Y={wy})"
      )
    in_a_wait_edge[pair] = wa[0]
    in_b_wait_edge[pair] = wb[0]
    y_wait_edge[pair] = wy[0]
    if not (first_y_submit_edge[pair] < last_y_ack_edge[pair] < y_wait_edge[pair]):
      fail(
        f"owner {pair}: non-causal outbound Y MFE lifecycle "
        f"submit={first_y_submit_edge[pair]}, ack={last_y_ack_edge[pair]}, wait_release={y_wait_edge[pair]}"
      )

  # 4. W4 payload: uniform bit-offset decoding & (owner, channel, req_id) req->rsp visible-edge causality
  #    (BLOCKER-1 + NOTE-2)
  pending_reqs: dict[tuple[tuple[int, int], str, str], tuple[int, bool, tuple[int, ...]]] = {}
  a_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b0_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b1_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  zero_writes: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_zero_bytes)] for p in owners
  }
  zero_reads: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_zero_bytes)] for p in owners
  }
  c_writes: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_c_bytes)] for p in owners
  }
  c_reads: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_c_bytes)] for p in owners
  }
  y_writes: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_y_bytes)] for p in owners
  }
  y_reads: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(expected_y_bytes)] for p in owners
  }

  bank_writes_by_req: dict[tuple[tuple[int, int], int], list[tuple[int, int, bytes]]] = defaultdict(list)

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pkind = str(row["path_kind"])
    if pkind == "bank_write":
      pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
      breq = int(str(row["req_id"]), 16)
      bw_en = int(str(row["byte_enable"]), 16)
      bw_hex = str(row.get("payload_hex", ""))
      bw_bytes = bytes.fromhex(bw_hex) if bw_hex else b""
      bank_writes_by_req[(pair, breq >> 16)].append((int(row["addr"]), bw_en, bw_bytes))
      continue
    if pkind not in ("vec_req", "vec_rsp", "scalar_req", "scalar_rsp"):
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
    channel = "vec" if pkind.startswith("vec_") else "scalar"
    req_id = str(row["req_id"])
    edge = int(row["edge"])
    rkey = (pair, channel, req_id)

    if pkind in ("vec_req", "scalar_req"):
      if rkey in pending_reqs:
        fail(f"w4_payload owner {pair}: duplicate in-flight {pkind} req_id={req_id} at edge {edge}")
      be = int(str(row["byte_enable"]), 16)
      bm = int(str(row["byte_mask"]), 16)
      is_write = be != 0
      mask = be if is_write else bm
      addr = int(row["addr"])
      if addr >= _FRAME_CPU_BASE:
        foff_base = addr - _FRAME_CPU_BASE
        active_bytes = tuple(foff_base + b for b in range(32) if (mask >> b) & 1)
      else:
        active_bytes = ()
      pending_reqs[rkey] = (edge, is_write, active_bytes)
    else:
      if int(row.get("resp_status", 0)) != 0:
        fail(f"w4_payload owner {pair}: {pkind} non-zero resp_status={row['resp_status']} at edge {edge}")
      latched = pending_reqs.pop(rkey, None)
      if latched is None:
        fail(f"w4_payload owner {pair}: unmatched {pkind} req_id={req_id} at edge {edge}")
      req_edge, is_write, active_bytes = latched
      want_vis = 1 if is_write else 0
      if int(row.get("visible", -1)) != want_vis:
        fail(
          f"w4_payload owner {pair}: {pkind} req_id={req_id} visible={row.get('visible')} "
          f"!= expected {want_vis} (is_write={is_write})"
        )
      if edge < req_edge:
        fail(f"w4_payload owner {pair}: {pkind} req_id={req_id} rsp_edge {edge} < req_edge {req_edge}")
      ev_pair = (req_edge, edge)
      for boff in active_bytes:
        if 0 <= boff < expected_a_bytes:
          if is_write:
            fail(f"owner {pair}: illegal CPU write to immutable input A at Frame offset {boff}")
          a_read_bytes[pair] += 1
        elif expected_a_bytes <= boff < expected_a_bytes + expected_b_half:
          if is_write:
            fail(f"owner {pair}: illegal CPU write to immutable input B0 at Frame offset {boff}")
          b0_read_bytes[pair] += 1
        elif expected_a_bytes + expected_b_half <= boff < expected_a_bytes + expected_b_bytes:
          if is_write:
            fail(f"owner {pair}: illegal CPU write to immutable input B1 at Frame offset {boff}")
          b1_read_bytes[pair] += 1
        elif zero_frame_offset <= boff < zero_frame_offset + expected_zero_bytes:
          idx = boff - zero_frame_offset
          if is_write:
            zero_writes[pair][idx].append(ev_pair)
          else:
            zero_reads[pair][idx].append(ev_pair)
        elif inplace and y_frame_offset <= boff < y_frame_offset + expected_y_bytes:
          idx = boff - y_frame_offset
          if is_write:
            y_writes[pair][idx].append(ev_pair)
          else:
            y_reads[pair][idx].append(ev_pair)
        else:
          if c_frame_offset <= boff < c_frame_offset + expected_c_bytes:
            idx = boff - c_frame_offset
            if is_write:
              c_writes[pair][idx].append(ev_pair)
            else:
              c_reads[pair][idx].append(ev_pair)
          elif y_frame_offset <= boff < y_frame_offset + expected_y_bytes:
            idx = boff - y_frame_offset
            if is_write:
              y_writes[pair][idx].append(ev_pair)
            else:
              y_reads[pair][idx].append(ev_pair)

  if pending_reqs:
    fail(f"w4_payload: {len(pending_reqs)} unclosed pending req(s) at EOF")

  max_c_drain_vis_edge: dict[tuple[int, int], int] = {}
  last_y_vis_edge: dict[tuple[int, int], int] = {}
  for pair in sorted(owners):
    if a_read_bytes[pair] != expected_a_bytes:
      fail(f"owner {pair}: shared A Frame read bytes {a_read_bytes[pair]} != {expected_a_bytes}")
    if b0_read_bytes[pair] != expected_b_half or b1_read_bytes[pair] != expected_b_half:
      fail(
        f"owner {pair}: B0/B1 Frame read bytes ({b0_read_bytes[pair]}, {b1_read_bytes[pair]}) "
        f"!= ({expected_b_half}, {expected_b_half})"
      )
    for b in range(expected_zero_bytes):
      zw = zero_writes[pair][b]
      zr = zero_reads[pair][b]
      if len(zw) != 1 or len(zr) != 1:
        fail(f"owner {pair} zero byte {b}: expected 1 write & 1 read, got ({len(zw)}, {len(zr)})")
      w_req, w_vis = zw[0]
      r_req, r_rsp = zr[0]
      if not (w_req <= w_vis < r_req <= r_rsp):
        fail(f"owner {pair} zero byte {b}: non-causal write/read ({w_req},{w_vis}) vs ({r_req},{r_rsp})")

    if not inplace:
      c_vis_max = 0
      y_vis_max = 0
      for b in range(expected_c_bytes):
        cw = c_writes[pair][b]
        cr = c_reads[pair][b]
        if len(cw) != 1 or len(cr) != 1:
          fail(f"owner {pair} C byte {b}: expected 1 drain write & 1 ReLU read, got ({len(cw)}, {len(cr)})")
        cw_req, cw_vis = cw[0]
        cr_req, cr_rsp = cr[0]
        if not (cw_req <= cw_vis < cr_req <= cr_rsp):
          fail(
            f"owner {pair} C byte {b}: ReLU read preceded drain store visibility "
            f"({cw_req},{cw_vis}) vs ({cr_req},{cr_rsp})"
          )
        c_vis_max = max(c_vis_max, cw_vis)
      for b in range(expected_y_bytes):
        yw = y_writes[pair][b]
        yr = y_reads[pair][b]
        if len(yr) != 0:
          fail(f"owner {pair} Y byte {b}: unexpected CPU read on out-of-place Y ({len(yr)})")
        if len(yw) != 1:
          fail(f"owner {pair} Y byte {b}: expected 1 ReLU write, got {len(yw)}")
        yw_req, yw_vis = yw[0]
        if not (yw_req <= yw_vis):
          fail(f"owner {pair} Y byte {b}: non-causal store ({yw_req}, {yw_vis})")
        y_vis_max = max(y_vis_max, yw_vis)
      max_c_drain_vis_edge[pair] = c_vis_max
      last_y_vis_edge[pair] = y_vis_max
    else:
      c_vis_max = 0
      y_vis_max = 0
      for b in range(expected_y_bytes):
        yw = y_writes[pair][b]
        yr = y_reads[pair][b]
        if len(yw) != 2 or len(yr) != 1:
          fail(f"owner {pair} inplace Y/C byte {b}: expected 2 writes & 1 read, got ({len(yw)}, {len(yr)})")
        (w1_req, w1_vis), (w2_req, w2_vis) = yw[0], yw[1]
        r_req, r_rsp = yr[0]
        if not (w1_req <= w1_vis < r_req <= r_rsp):
          fail(
            f"owner {pair} inplace Y/C byte {b}: ReLU read preceded drain visibility "
            f"({w1_req},{w1_vis}) vs ({r_req},{r_rsp})"
          )
        if not (r_rsp < w2_req <= w2_vis):
          fail(
            f"owner {pair} inplace Y/C byte {b}: inplace overwrite before last C read "
            f"(r_rsp={r_rsp}, w2_req={w2_req}, w2_vis={w2_vis})"
          )
        c_vis_max = max(c_vis_max, w1_vis)
        y_vis_max = max(y_vis_max, w2_vis)
      max_c_drain_vis_edge[pair] = c_vis_max
      last_y_vis_edge[pair] = y_vis_max

    if not (last_y_vis_edge[pair] < first_y_submit_edge[pair]):
      fail(
        f"owner {pair}: Y store visibility after MFE submit "
        f"(last_y_vis_edge={last_y_vis_edge[pair]} >= first_y_submit_edge={first_y_submit_edge[pair]})"
      )

  # 5. Passive boundary.json common epilogue check (BLOCKER-4)
  boundary = json.loads((passive / "boundary.json").read_text(encoding="utf-8"))
  input_rel_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  output_rdy_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  retire_rdy_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  retire_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  completion_recs: dict[tuple[int, int], list[tuple[int, str, int]]] = {p: [] for p in owners}

  for msg in boundary.get("messages", ()):
    mtype = msg.get("type")
    if mtype not in ("PHASE_SIGNAL", "RETIRE_READY", "RETIRE", "TASK_COMPLETION"):
      continue
    fields = msg.get("fields")
    if not isinstance(fields, dict):
      continue
    tk = _task_key_tuple(fields)
    msg_pair = owner_by_task_key.get(tk)
    if msg_pair is None:
      fail(f"boundary.json {mtype}: unrecognized task_key {tk}")
    edge = int(msg["edge"])
    if mtype == "PHASE_SIGNAL":
      sig_dir = str(fields.get("direction", ""))
      if sig_dir == "input_released":
        input_rel_edges[msg_pair].append(edge)
      elif sig_dir == "output_ready":
        output_rdy_edges[msg_pair].append(edge)
      else:
        fail(f"boundary.json PHASE_SIGNAL owner {msg_pair}: unexpected direction {sig_dir!r}")
    elif mtype == "RETIRE_READY":
      retire_rdy_edges[msg_pair].append(edge)
    elif mtype == "RETIRE":
      retire_edges[msg_pair].append(edge)
    elif mtype == "TASK_COMPLETION":
      completion_recs[msg_pair].append(
        (edge, str(fields.get("status", "")), int(fields.get("first_fault_ref", -1)))
      )

  epilogue_summary: dict[str, dict[str, int]] = {}
  for pair in sorted(owners):
    if len(input_rel_edges[pair]) != 1:
      fail(f"owner {pair}: expected 1 INPUT_RELEASED signal, got {input_rel_edges[pair]}")
    if len(output_rdy_edges[pair]) != 1:
      fail(f"owner {pair}: expected 1 OUTPUT_READY signal, got {output_rdy_edges[pair]}")
    if len(retire_rdy_edges[pair]) != 1 or len(retire_edges[pair]) != 1 or len(completion_recs[pair]) != 1:
      fail(
        f"owner {pair}: incomplete retirement sequence "
        f"(RETIRE_READY={retire_rdy_edges[pair]}, RETIRE={retire_edges[pair]}, "
        f"COMPLETION={completion_recs[pair]})"
      )
    e_in_rel = input_rel_edges[pair][0]
    e_out_rdy = output_rdy_edges[pair][0]
    e_ret_rdy = retire_rdy_edges[pair][0]
    e_ret = retire_edges[pair][0]
    e_comp, comp_status, comp_fault = completion_recs[pair][0]
    if comp_status != "DONE" or comp_fault != 0:
      fail(f"owner {pair}: TASK_COMPLETION status={comp_status!r} fault={comp_fault} != ('DONE', 0)")
    if not (max(in_a_wait_edge[pair], in_b_wait_edge[pair]) < e_in_rel < e_out_rdy):
      fail(
        f"owner {pair}: non-causal INPUT_RELEASED edge {e_in_rel} "
        f"(in_waits=({in_a_wait_edge[pair]},{in_b_wait_edge[pair]}), output_ready={e_out_rdy})"
      )
    if not (last_y_ack_edge[pair] < y_wait_edge[pair] < e_out_rdy):
      fail(
        f"owner {pair}: premature OUTPUT_READY edge {e_out_rdy} "
        f"(last_y_ack={last_y_ack_edge[pair]}, y_wait_release={y_wait_edge[pair]})"
      )
    if not (e_out_rdy < e_ret_rdy < e_ret < e_comp):
      fail(
        f"owner {pair}: non-causal retirement chain "
        f"output_ready={e_out_rdy}, retire_ready={e_ret_rdy}, retire={e_ret}, completion={e_comp}"
      )
    epilogue_summary[f"ctx{pair[0]}_gen{pair[1]}"] = {
      "last_y_vis_edge": last_y_vis_edge[pair],
      "first_y_submit_edge": first_y_submit_edge[pair],
      "last_y_ack_edge": last_y_ack_edge[pair],
      "y_wait_release_edge": y_wait_edge[pair],
      "input_released_edge": e_in_rel,
      "output_ready_edge": e_out_rdy,
      "retire_ready_edge": e_ret_rdy,
      "retire_edge": e_ret,
      "task_completion_edge": e_comp,
    }

  # 6. RVV FALU split across tile_lu_edge + dynamic ReLU intervals (BLOCKER-2 + CONCERN-1 + CONCERN-2)
  falu_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  per_type_bounds: dict[tuple[tuple[int, int], int], list[int]] = {}
  split_cvt: dict[tuple[int, int], list[int]] = {p: [0, 0] for p in owners}
  relu_intervals: dict[tuple[int, int], list[tuple[int, int]]] = {p: [] for p in owners}
  falu_elems = _pair_falu_active_elements(
    probe_dir,
    last_edge=last_edge,
    owners=owners,
    owners_lo16=owners_lo16,
    edges_out=falu_edges,
    per_type_edge_bounds=per_type_bounds,
    split_edge_by_owner=tile_lu_edge,
    split_cvt_out=split_cvt,
    relu_intervals_out=relu_intervals,
  )
  want_half_cvt = 2 * 16 * expected_tn  # 512
  want_cmp = 2 * 16 * expected_tn  # 512
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != 0 or got[FALU_TBL] != 0:
      fail(f"owner {pair}: unexpected FMA/TBL uops in Ex4 ReLU: {got}")
    if got[FALU_CMP] != want_cmp:
      fail(f"owner {pair}: ReLU FALU_CMP active elements {got[FALU_CMP]} != expected {want_cmp}")
    if got[FALU_CVT] != 2 * want_half_cvt:
      fail(f"owner {pair}: total FALU_CVT active elements {got[FALU_CVT]} != expected {2 * want_half_cvt}")
    pre_cvt, post_cvt = split_cvt[pair]
    if pre_cvt != want_half_cvt or post_cvt != want_half_cvt:
      fail(
        f"owner {pair}: split FALU_CVT (pre_lu={pre_cvt}, post_lu={post_cvt}) "
        f"!= expected ({want_half_cvt}, {want_half_cvt})"
      )

  # 7. Matrix phase (full Ex2 invariants) + edges.jsonl D tracking + dynamic same-owner RVV/matrix overlap
  tag_to_chain: dict[tuple[tuple[int, int], int], int] = {}
  for row in iter_v4_probe_stream(
    probe_dir / "uce_issue.jsonl",
    stream="uce_issue",
    request_bounds=probe_req["streams"]["uce_issue"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    if str(row["stage"]) != "e2_accept":
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "uce_issue.owner")
    slot = slot_by_owner[pair]
    rel_pc = _parse_int_or_hex(row["pc"], "uce_issue.pc") - text_bases[slot]
    op_row = _resolve_e2_op(policies[slot], slot_text[slot], rel_pc, instances=instances)
    if op_row is not None and op_row.get("step") == "mac":
      ptag = _parse_int_or_hex(row["parent_tag"], "uce_issue.parent_tag")
      tag_to_chain[(pair, ptag)] = int(op_row["chain"])

  chain_macs: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  chain_tags: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  chain_instances: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  owner_instances: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  owner_compute_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  inst_compute_edges: dict[int, set[int]] = defaultdict(set)
  all_active_instances: set[int] = set()
  max_edges_d_edge: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  same_owner_relu_matrix_ov: dict[tuple[int, int], set[int]] = {p: set() for p in owners}

  for row in iter_pair_rows(passive, window, instances=instances):
    inst = uint(row, "instance", 4)
    edge = int(row["edge"])
    row_owner_obj = row.get("owner")
    row_owner: tuple[int, int] | None = None
    if (
      isinstance(row_owner_obj, dict) and "ctx_slot" in row_owner_obj and "ctx_generation" in row_owner_obj
    ):
      row_owner = _resolve_owner(row_owner_obj, owners, owners_lo32, owners_lo16, "edges.owner")
    for _dr in events(row, "D"):
      if row_owner is None:
        fail(f"edges.jsonl D edge {edge} inst {inst}: unowned drain")
      if edge > max_edges_d_edge[row_owner]:
        max_edges_d_edge[row_owner] = edge
    for comp in events(row, "compute"):
      vlanes = int(comp.get("valid_lanes", 0))
      if vlanes <= 0:
        continue
      want_beat_lanes = expected_tk * expected_tn
      if vlanes != want_beat_lanes:
        fail(f"edges.jsonl edge {edge} inst {inst}: compute valid_lanes={vlanes} != {want_beat_lanes}")
      tag_val = int(comp["tag"])
      matched_owner = row_owner
      if matched_owner is None or (matched_owner, tag_val) not in tag_to_chain:
        cands = [p for p in owners if (p, tag_val) in tag_to_chain]
        if len(cands) != 1:
          fail(f"edges.jsonl edge {edge}: cannot resolve owner for compute tag 0x{tag_val:x}")
        matched_owner = cands[0]
      ch = tag_to_chain[(matched_owner, tag_val)]
      chain_macs[matched_owner][ch] += vlanes
      chain_tags[matched_owner][ch].add(tag_val)
      chain_instances[matched_owner][ch].add(inst)
      owner_instances[matched_owner].add(inst)
      owner_compute_edges[matched_owner].add(edge)
      inst_compute_edges[inst].add(edge)
      all_active_instances.add(inst)
      for iv_lo, iv_hi in relu_intervals[matched_owner]:
        if iv_lo <= edge <= iv_hi:
          same_owner_relu_matrix_ov[matched_owner].add(edge)
          break

  want_macs_per_chain = 16 * expected_tn * expected_k
  want_parents_per_chain = expected_k // 2
  max_drain_edge: dict[tuple[int, int], int] = {}
  for pair in sorted(owners):
    for ch in (0, 1):
      if chain_macs[pair][ch] != want_macs_per_chain:
        fail(f"owner {pair} chain {ch}: MACs {chain_macs[pair][ch]} != expected {want_macs_per_chain}")
      if len(chain_tags[pair][ch]) != want_parents_per_chain:
        fail(
          f"owner {pair} chain {ch}: unique TK2 parent count {len(chain_tags[pair][ch])} != "
          f"expected {want_parents_per_chain}"
        )
      if len(chain_instances[pair][ch]) != 1:
        fail(
          f"owner {pair} chain {ch}: expected 1 pinned VME instance, "
          f"saw {sorted(chain_instances[pair][ch])}"
        )
    if len(owner_instances[pair]) != 2:
      fail(f"owner {pair}: expected 2 distinct physical VME instances, saw {sorted(owner_instances[pair])}")
    if max_edges_d_edge[pair] <= 0:
      fail(f"owner {pair}: zero D drain events observed in edges.jsonl")
    max_drain_edge[pair] = max(max_edges_d_edge[pair], max_c_drain_vis_edge[pair])
    cmp_bounds = per_type_bounds.get((pair, FALU_CMP))
    if cmp_bounds is None:
      fail(f"owner {pair}: missing FALU_CMP bounds")
    min_cmp, max_cmp = cmp_bounds
    if not (max_drain_edge[pair] < tile_lu_edge[pair] < min_cmp <= max_cmp < last_y_vis_edge[pair]):
      fail(
        f"owner {pair}: ReLU FALU preceded MATRIX_LAST_USE or matrix drain "
        f"(max_drain={max_drain_edge[pair]}, tile_lu={tile_lu_edge[pair]}, "
        f"cmp=[{min_cmp},{max_cmp}], last_y_vis={last_y_vis_edge[pair]})"
      )
  if len(owners) == 2 and all_active_instances != {0, 1, 2, 3}:
    fail(
      f"dual mode expected 4 distinct physical VME instances {{0,1,2,3}}, "
      f"saw {sorted(all_active_instances)}"
    )

  same_owner_ov_counts = {
    f"ctx{c}_gen{g}": len(same_owner_relu_matrix_ov[(c, g)]) for c, g in sorted(owners)
  }
  total_same_owner_ov = sum(same_owner_ov_counts.values())
  if require_at06_same_owner_rvv_matrix_overlap and total_same_owner_ov == 0:
    fail(
      "serial Ex4 post-op cannot satisfy AT-06 same-owner RVV/matrix overlap "
      f"(measured same_owner_rvv_relu_matrix_overlap_edges={same_owner_ov_counts})"
    )
  if not require_at06_same_owner_rvv_matrix_overlap and total_same_owner_ov != 0:
    fail(
      f"serial Ex4 unexpectedly overlapped same-owner RVV ReLU with matrix compute: {same_owner_ov_counts}"
    )

  # 8. Honest dual-VME overlap summary (never conflating interleaved spans with same-edge beats)
  engine_edges: dict[tuple[int, int], set[int]] = {
    pair: (owner_compute_edges[pair] | falu_edges[pair] | mfe_engine_edges[pair]) for pair in owners
  }
  vme_summary = summarize_dual_vme_overlap(
    owners=owners,
    owner_instances=owner_instances,
    owner_compute_edges=owner_compute_edges,
    inst_compute_edges=inst_compute_edges,
    owner_engine_edges=engine_edges,
  )
  for pair in sorted(owners):
    pkey = f"ctx{pair[0]}_gen{pair[1]}"
    if vme_summary["intra_owner_vme_interleaved_span_edges"][pkey] <= 0:
      fail(f"owner {pair}: intra-owner 2-VME instances did not interleave over a shared span")
  overlap_info: dict[str, Any] | None = None
  if require_dual_overlap:
    if len(owners) != 2:
      fail("require_dual_overlap requires exactly 2 active owners")
    if vme_summary["cross_owner_engine_interleaved_span_edges"] <= 0:
      fail("dual run has ZERO active-engine interleaved span overlap")
    if require_cross_owner_vme_overlap and vme_summary["cross_owner_same_edge_vme_mac_beats"] <= 0:
      fail("dual run has ZERO cross-owner same-edge VME MAC handshakes")
    overlap_info = vme_summary

  return {
    "inplace": inplace,
    "per_owner_chain_macs": {
      f"ctx{c}_gen{g}": {str(ch): chain_macs[(c, g)][ch] for ch in (0, 1)} for c, g in sorted(owners)
    },
    "per_owner_instances": {f"ctx{c}_gen{g}": sorted(owner_instances[(c, g)]) for c, g in sorted(owners)},
    "all_active_instances": sorted(all_active_instances),
    "per_owner_falu_elems": {
      f"ctx{c}_gen{g}": {
        "cvt_pre_lu": split_cvt[(c, g)][0],
        "cvt_post_lu": split_cvt[(c, g)][1],
        "cmp": falu_elems[(c, g)][FALU_CMP],
        "fma": falu_elems[(c, g)][FALU_FMA],
        "tbl": falu_elems[(c, g)][FALU_TBL],
      }
      for c, g in sorted(owners)
    },
    "per_owner_causality": {
      f"ctx{c}_gen{g}": {
        "max_drain_edge": max_drain_edge[(c, g)],
        "tile_lu_edge": tile_lu_edge[(c, g)],
        "min_relu_cmp_edge": per_type_bounds[((c, g), FALU_CMP)][0],
        "max_relu_cmp_edge": per_type_bounds[((c, g), FALU_CMP)][1],
        **epilogue_summary[f"ctx{c}_gen{g}"],
      }
      for c, g in sorted(owners)
    },
    "same_owner_rvv_relu_matrix_overlap_edges": same_owner_ov_counts,
    "substitutes_for_at06_rvv_matrix_overlap": False,
    "dual_overlap": overlap_info,
    "report_verdict": report.get("verdict"),
  }


def verify_ex4_vs_pure_matmul_and_signed_zero(
  y_ex4_logical: bytes,
  y_pure_logical: bytes,
  c_ref_logical: bytes,
  *,
  m: int = 16,
  n: int = 32,
  require_signed_zero: bool = False,
) -> dict[str, Any]:
  """Verify Ex4 ReLU output is distinguishable from pure matmul and honors `fmax(-0.0, +0.0) == +0.0`."""
  want_bytes = 2 * m * n
  if (
    len(y_ex4_logical) != want_bytes
    or len(y_pure_logical) != want_bytes
    or len(c_ref_logical) != want_bytes
  ):
    fail(f"Ex4 pure-matmul comparison length mismatch (expected {want_bytes}B)")
  if y_ex4_logical == y_pure_logical:
    fail("relu_indistinguishable_from_pure_matmul: Ex4 Y is bitwise-identical to pure matmul Y")
  ex4_u16 = struct.unpack(f"<{m * n}H", y_ex4_logical)
  pure_u16 = struct.unpack(f"<{m * n}H", y_pure_logical)
  cref_u16 = struct.unpack(f"<{m * n}H", c_ref_logical)
  if pure_u16 != cref_u16:
    fail("pure matmul control output does not match expected intermediate C")

  neg_clamped_by_half = [0, 0]
  pos_preserved_by_half = [0, 0]
  signed_zero_clamped = 0
  for idx, (c_bits, y_bits) in enumerate(zip(cref_u16, ex4_u16, strict=True)):
    col = idx % n
    half = 0 if col < 16 else 1
    sign = (c_bits >> 15) & 1
    exp = (c_bits >> 7) & 0xFF
    man = c_bits & 0x7F
    is_nan = exp == 0xFF and man != 0
    if is_nan:
      if y_bits != 0x0000:
        fail(f"lane {idx}: fmax(NaN, +0.0) expected +0.0, got 0x{y_bits:04x}")
      continue
    if c_bits == 0x8000:
      if y_bits != 0x0000:
        fail(f"signed_zero_fmax_mismatch at lane {idx}: C=-0.0 (0x8000) produced Y=0x{y_bits:04x} != +0.0")
      signed_zero_clamped += 1
    elif sign == 1:
      if y_bits != 0x0000:
        fail(f"lane {idx}: negative C=0x{c_bits:04x} not clamped to +0.0 (got 0x{y_bits:04x})")
      neg_clamped_by_half[half] += 1
    else:
      if y_bits != c_bits:
        fail(f"lane {idx}: non-negative C=0x{c_bits:04x} altered to Y=0x{y_bits:04x}")
      if c_bits != 0x0000:
        pos_preserved_by_half[half] += 1

  if neg_clamped_by_half[0] < 1 or neg_clamped_by_half[1] < 1:
    fail(
      f"relu_indistinguishable_from_pure_matmul: need >= 1 strictly negative clamped element in each half, "
      f"got {neg_clamped_by_half}"
    )
  if pos_preserved_by_half[0] < 1 or pos_preserved_by_half[1] < 1:
    fail(
      "relu_indistinguishable_from_pure_matmul: need >= 1 strictly positive preserved element "
      f"in each half, got {pos_preserved_by_half}"
    )
  if require_signed_zero and signed_zero_clamped < 1:
    fail("signed_zero_fmax_mismatch: zero -0.0 -> +0.0 witness lanes observed")

  return {
    "distinguishable_from_pure_matmul": True,
    "neg_clamped_by_half": neg_clamped_by_half,
    "pos_preserved_by_half": pos_preserved_by_half,
    "signed_zero_clamped": signed_zero_clamped,
  }


def _resolve_ex5_layout_and_events(
  policy: Mapping[str, Any], frame_env: Mapping[str, Any], frame_offsets: Mapping[str, int] | None
) -> dict[str, Any]:
  """Dynamically resolve Ex5 external/scratch Frame offsets and event IDs from policy + frame_envelope."""
  bindings = list(policy["bindings"])
  b_by_name = {str(b["name"]): idx for idx, b in enumerate(bindings)}
  for req in ("A", "B", "D", "W", "Y"):
    if req not in b_by_name:
      fail(f"Ex5 policy missing required external binding {req!r}")

  actions = list(policy["actions"])
  in_moves_by_name: dict[str, dict[str, Any]] = {}
  out_moves: list[dict[str, Any]] = []
  phase_events: list[int] = []
  chain_events: list[int] = []
  for act in actions:
    kind = act.get("kind")
    if kind == "move":
      bname = str(bindings[int(act["binding"])]["name"])
      if act["direction"] == "l2_to_frame":
        if bname in in_moves_by_name:
          fail(f"Ex5 policy has duplicate inbound MOVE for {bname}")
        in_moves_by_name[bname] = dict(act)
      elif act["direction"] == "frame_to_l2":
        out_moves.append(dict(act))
      else:
        fail(f"Ex5 policy unexpected MOVE direction {act['direction']!r}")
    elif kind == "phase":
      phase_events.append(int(act["event"]))
    elif kind == "chain":
      chain_events.append(int(act["event"]))

  if set(in_moves_by_name) != {"A", "B", "D", "W"}:
    fail(f"Ex5 policy must have inbound MOVEs for A,B,D,W; got {sorted(in_moves_by_name)}")
  if len(out_moves) != 1 or str(bindings[int(out_moves[0]["binding"])]["name"]) != "Y":
    fail(f"Ex5 policy must have exactly 1 outbound MOVE for Y; got {out_moves}")
  if len(phase_events) != 2 or len(chain_events) != 4:
    fail(f"Ex5 policy must have 2 phases and 4 chains; got {len(phase_events)}, {len(chain_events)}")

  offsets: dict[str, int] = {
    "A": int(in_moves_by_name["A"]["frame_offset"]),
    "B": int(in_moves_by_name["B"]["frame_offset"]),
    "D": int(in_moves_by_name["D"]["frame_offset"]),
    "W": int(in_moves_by_name["W"]["frame_offset"]),
    "Y": int(out_moves[0]["frame_offset"]),
  }
  lengths: dict[str, int] = {
    "A": int(in_moves_by_name["A"]["byte_length"]),
    "B": int(in_moves_by_name["B"]["byte_length"]),
    "D": int(in_moves_by_name["D"]["byte_length"]),
    "W": int(in_moves_by_name["W"]["byte_length"]),
    "Y": int(out_moves[0]["byte_length"]),
  }

  # Collect declared scratch regions from frame_envelope (named l1:5..l1:8, never hardcoded offsets).
  scratch_1024: list[int] = []
  scratch_64: list[int] = []
  for r in frame_env.get("regions", ()):
    if str(r.get("kind", "")) != "scratch":
      continue
    sz = int(r["size_bytes"])
    off = int(r["offset"])
    if sz == 1024:
      scratch_1024.append(off)
    elif sz == 64:
      scratch_64.append(off)
    else:
      fail(f"Ex5 unexpected scratch region size {sz} at Frame {off}")
  if len(scratch_1024) != 3 or len(scratch_64) > 1:
    fail(
      f"Ex5 frame_envelope expected 3x1024 B (+ optional 1x64 B) scratch regions, "
      f"got 1024B={scratch_1024}, 64B={scratch_64}"
    )

  if frame_offsets is not None:
    for key in ("C", "T", "TK"):
      if key not in frame_offsets:
        fail(f"frame_offsets override missing required key {key!r}")
      offsets[key] = int(frame_offsets[key])
      lengths[key] = 1024
    if "wide" in frame_offsets:
      offsets["wide"] = int(frame_offsets["wide"])
      lengths["wide"] = 64
  elif scratch_64:
    offsets["wide"] = scratch_64[0]
    lengths["wide"] = 64

  return {
    "offsets": offsets,
    "lengths": lengths,
    "scratch_1024": tuple(scratch_1024),
    "explicit_scratch": frame_offsets is not None,
    "in_move_events": {k: int(v["event"]) for k, v in in_moves_by_name.items()},
    "out_y_event": int(out_moves[0]["event"]),
    "phase_events": tuple(phase_events),
    "chain_events": tuple(chain_events),
    "has_wide": "wide" in offsets,
  }


def _verify_ex5_policy_dag(policy: Mapping[str, Any], *, stage2_preload: bool) -> None:
  """Verify Ex5 2-phase 4-chain policy DAG, shared local TK, intermediate narrow_rne, and last_use."""
  chains = list(policy.get("chains", ()))
  if len(chains) != 4:
    fail(f"Ex5 policy expected 4 chains, got {len(chains)}")
  for idx, (exp_phase, ch) in enumerate(zip((0, 0, 1, 1), chains, strict=True)):
    if int(ch.get("phase", -1)) != exp_phase:
      fail(f"Ex5 chains[{idx}].phase={ch.get('phase')} != expected {exp_phase}")
    exp_src = "preload" if (stage2_preload and idx >= 2) else "vrf"
    if str(ch.get("source")) != exp_src:
      fail(f"Ex5 chains[{idx}].source={ch.get('source')!r} != expected {exp_src!r}")
    if int(ch.get("m", 0)) != 16 or int(ch.get("n", 0)) != 16 or int(ch.get("k", 0)) != 32:
      fail(f"Ex5 chains[{idx}] geometry ({ch.get('m')},{ch.get('n')},{ch.get('k')}) != (16,16,32)")

  chain_inputs = list(policy.get("chain_inputs", ()))
  values = list(policy.get("values", ()))
  outputs = list(policy.get("outputs", ()))
  if len(chain_inputs) != 4 or len(outputs) != 2:
    fail(f"Ex5 policy expected 4 chain_inputs and 2 outputs, got {len(chain_inputs)}, {len(outputs)}")

  if chain_inputs[2].get("a_src") != "local" or chain_inputs[3].get("a_src") != "local":
    fail(f"Ex5 Stage 2 chains must declare local TK input: {chain_inputs[2:]}")
  if chain_inputs[2].get("b_src") != "external" or chain_inputs[3].get("b_src") != "external":
    fail(f"Ex5 Stage 2 chains must declare external W input: {chain_inputs[2:]}")
  tk_vid = int(chain_inputs[2]["a"])
  if int(chain_inputs[3]["a"]) != tk_vid:
    fail(
      f"Ex5 Stage 2 chains must share identical TK value_id: c2.a={tk_vid} != c3.a={chain_inputs[3]['a']}"
    )
  tk_node = values[tk_vid]
  if tk_node.get("op") != "concat" or int(tk_node.get("axis", -1)) != 0 or len(tk_node.get("in", ())) != 2:
    fail(f"Ex5 shared TK node {tk_vid} must be concat(..., axis=0), got {tk_node}")

  for half, tr_vid in enumerate(tk_node["in"]):
    tr_node = values[int(tr_vid)]
    if tr_node.get("op") != "transpose" or len(tr_node.get("in", ())) != 1:
      fail(f"Ex5 TK input {half} must be transpose, got {tr_node}")
    t_narrow = values[int(tr_node["in"][0])]
    if t_narrow.get("op") != "narrow_rne" or len(t_narrow.get("in", ())) != 1:
      fail(f"Ex5 T[{half}] must end with narrow_rne (elided intermediate narrow), got {t_narrow}")
    fadd_node = values[int(t_narrow["in"][0])]
    if fadd_node.get("op") != "fadd" or len(fadd_node.get("in", ())) != 2:
      fail(f"Ex5 T[{half}] must be fadd(widen(C), widen(D)), got {fadd_node}")
    w_nodes = [values[int(x)] for x in fadd_node["in"]]
    if any(w.get("op") != "widen_bf16_fp32" or len(w.get("in", ())) != 1 for w in w_nodes):
      fail(f"Ex5 fadd[{half}] inputs must both be widen_bf16_fp32, got {w_nodes}")
    leaf_ops = [values[int(w["in"][0])] for w in w_nodes]
    c_narrows = [n for n in leaf_ops if n.get("op") == "narrow_rne"]
    d_binds = [n for n in leaf_ops if n.get("op") == "binding_in"]
    if len(c_narrows) != 1 or len(d_binds) != 1:
      fail(f"Ex5 fadd[{half}] must combine narrow_rne(chain_acc({half})) + binding_in(D), got {leaf_ops}")
    c_acc = values[int(c_narrows[0]["in"][0])]
    if c_acc.get("op") != "chain_acc" or int(c_acc.get("chain", -1)) != half:
      fail(f"Ex5 C[{half}] must come from chain_acc(chain={half}), got {c_acc}")

  for half, out_spec in enumerate(outputs):
    y_narrow = values[int(out_spec["value_id"])]
    if y_narrow.get("op") != "narrow_rne" or len(y_narrow.get("in", ())) != 1:
      fail(f"Ex5 output[{half}] must be narrow_rne(chain_acc({2 + half})), got {y_narrow}")
    y_acc = values[int(y_narrow["in"][0])]
    if y_acc.get("op") != "chain_acc" or int(y_acc.get("chain", -1)) != 2 + half:
      fail(f"Ex5 output[{half}] must trace to chain_acc(chain={2 + half}), got {y_acc}")

  lu_pol = policy.get("last_use")
  if (
    not isinstance(lu_pol, Mapping)
    or lu_pol.get("mode") != "final_matrix_wait"
    or int(lu_pol.get("final_phase", -1)) != 1
  ):
    fail(f"Ex5 policy must declare last_use final_matrix_wait on final_phase=1, got {lu_pol}")


def _verify_ex5_falu_three_phase_split(
  probe_dir: Path,
  *,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  rel0_edge: Mapping[tuple[int, int], int],
  open1_edge: Mapping[tuple[int, int], int],
  tile_lu_edge: Mapping[tuple[int, int], int],
) -> tuple[
  dict[tuple[int, int], dict[int, int]],
  dict[tuple[int, int], tuple[int, int, int]],
  dict[tuple[int, int], set[int]],
]:
  """Stream `rvv_falu_uop.jsonl` via `_pair_falu_active_elements` and check Ex5's 3-phase split."""
  cvt_split: dict[tuple[int, int], list[int]] = {p: [0, 0, 0] for p in owners}
  falu_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}

  def _on_ret(owner: tuple[int, int], utype: int, iss_edge: int, edge: int, n_elems: int) -> None:
    r0 = rel0_edge[owner]
    o1 = open1_edge[owner]
    lu = tile_lu_edge[owner]
    if utype == FALU_FMA:
      if not (r0 < iss_edge <= edge < o1):
        fail(
          f"rvv_falu_uop: owner {owner} FALU_FMA [{iss_edge},{edge}] outside "
          f"mid-phase Add window ({r0}, {o1})"
        )
    elif utype == FALU_CVT:
      if edge < r0:
        cvt_split[owner][0] += n_elems
      elif r0 < iss_edge <= edge < o1:
        cvt_split[owner][1] += n_elems
      elif o1 < iss_edge <= edge < lu:
        cvt_split[owner][2] += n_elems
      else:
        fail(
          f"rvv_falu_uop: owner {owner} FALU_CVT [{iss_edge},{edge}] straddles phase boundary "
          f"(rel0={r0}, open1={o1}, tile_lu={lu})"
        )

  elems = _pair_falu_active_elements(
    probe_dir,
    last_edge=last_edge,
    owners=owners,
    owners_lo16=owners_lo16,
    edges_out=falu_edges,
    on_return=_on_ret,
  )
  return elems, {p: (v[0], v[1], v[2]) for p, v in cvt_split.items()}, falu_edges


def verify_ex5_matmul_add_matmul(
  dest: Path,
  launch: V4Launch,
  report: Mapping[str, Any],
  *,
  expected_intermediates_by_ctx: Mapping[int, Mapping[str, bytes]],
  frame_offsets: Mapping[str, int] | None = None,
  stage2_preload: bool = False,
  include_full_tk_table: bool = False,
  require_dual_overlap: bool = False,
  require_cross_owner_vme_overlap: bool = False,
  require_all_four_instances: bool = False,
) -> dict[str, Any]:
  """Verify Ex5 (`cu_n4_matmul_add_matmul`) VRF, Stage 2 PRELOAD, or alt-layout live N=4 runs.

  Implements all Plan §4.2, §5.1-§5.4, §6 (`EX5/TK`), §7.1-§7.2, and CP1/2 BLOCKER-1..4 / CONCERN-1..6
  invariants in O(1) streaming memory without hardcoding Ex5 Frame offsets, action IDs, or registers.
  """
  _require_v4_dual_slots(report)
  normal = dest / "normal"
  passive = dest / "passive"
  probe_dir, probe_req, passive_run, instances, last_edge = _load_probe_context(
    passive,
    last_edge=int(report["probe_bundle"]["last_edge"]),
    instances=int(report["probe_bundle"]["instances"]),
    run_id=str(report["probe_bundle"]["run"]),
  )
  window = read_pair_window(normal, passive)
  owners, owners_lo32, owners_lo16, slot_by_owner = _build_owner_maps(report)
  policies, text_bases, slot_text = _slot_policies_and_bases(launch)

  owner_by_task_key: dict[tuple[int, int, int, int, int], tuple[int, int]] = {}
  for adm in events(window, "admissions"):
    own = adm["owner"]
    pair = (int(own["ctx_slot"]), int(own["ctx_generation"]))
    owner_by_task_key[_task_key_tuple(own["task_key"])] = pair
  if set(owner_by_task_key.values()) != owners:
    fail(f"admissions task_key map mismatch: {sorted(owner_by_task_key.values())} != {sorted(owners)}")

  # 1. Policy DAG & dynamic layout/event resolution per active slot (zero hardcoded Ex5 offsets).
  slot_layouts: dict[str, dict[str, Any]] = {}
  for slot in sorted(set(slot_by_owner.values())):
    pol = policies[slot]
    _verify_ex5_policy_dag(pol, stage2_preload=stage2_preload)
    pkg_kernel = launch.program.release.packages[slot].view["binding_manifest"]["kernels"][0]
    slot_layouts[slot] = _resolve_ex5_layout_and_events(pol, pkg_kernel["frame_envelope"], frame_offsets)

  # 2. MFE W6 stream: 4 inbound MOVEs (A,B,D,W = 6,144 B) + 1 outbound Y (1,024 B), <= 1 in-flight/dir,
  #    exact terminal_id == wait_event matching, 0-index-safe w_move_txn, Stage 1 & Stage 2 chain waits.
  mfe_in_moves: dict[tuple[int, int], list[tuple[int, int, int, int, int]]] = {p: [] for p in owners}
  mfe_out_moves: dict[tuple[int, int], list[tuple[int, int, int, int, int]]] = {p: [] for p in owners}
  submit_tid_info: dict[tuple[tuple[int, int], int], tuple[str, int, int, int]] = {}
  inflight_moves: dict[tuple[tuple[int, int], str], set[int]] = defaultdict(set)
  max_inflight_by_dir: dict[tuple[tuple[int, int], str], int] = defaultdict(int)
  completed_move_txns: set[tuple[tuple[int, int], int]] = set()
  w_move_txn: dict[tuple[int, int], int] = {}
  wait_release_by_event: dict[tuple[int, int], dict[int, int]] = {p: {} for p in owners}
  last_y_ack_edge: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  first_y_submit_edge: dict[tuple[int, int], int] = {}
  mfe_engine_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}

  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    evk = str(row["event_kind"])
    direction = str(row["direction"])
    edge = int(row["edge"])
    mfe_engine_edges[pair].add(edge)
    foff = int(row["frame_offset"])
    blen = int(row["byte_length"])
    tid = _parse_int_or_hex(row["terminal_id"], "mfe_w6.terminal_id")
    txn = _parse_int_or_hex(row["txn_id"], "mfe_w6.txn_id")
    lay = slot_layouts[slot_by_owner[pair]]
    offs = lay["offsets"]
    lens = lay["lengths"]

    if evk == "submit":
      if direction == "inbound":
        mfe_in_moves[pair].append((edge, foff, blen, tid, txn))
        if foff == offs["W"] and blen == lens["W"]:
          w_move_txn[pair] = txn
      elif direction == "outbound":
        if foff != offs["Y"] or blen != lens["Y"]:
          fail(
            f"intermediate_C_T_TK_external_move: owner {pair} outbound MOVE "
            f"[{foff},+{blen}) != Y [{offs['Y']},+{lens['Y']})"
          )
        mfe_out_moves[pair].append((edge, foff, blen, tid, txn))
        if pair not in first_y_submit_edge or edge < first_y_submit_edge[pair]:
          first_y_submit_edge[pair] = edge
      else:
        fail(f"mfe_w6 owner {pair}: unexpected submit direction {direction!r}")
      submit_tid_info[(pair, tid)] = (direction, foff, blen, txn)
      inflight_moves[(pair, direction)].add(tid)
      cur_cnt = len(inflight_moves[(pair, direction)])
      if cur_cnt > max_inflight_by_dir[(pair, direction)]:
        max_inflight_by_dir[(pair, direction)] = cur_cnt
      if cur_cnt > 1:
        fail(
          f"ten_descriptor_mfe_overflow: owner {pair} had {cur_cnt} concurrent in-flight "
          f"{direction} MFE moves at edge {edge} (limit 1)"
        )
    elif evk in ("remote_write_ack", "terminal_store"):
      sinfo = submit_tid_info.get((pair, tid))
      if evk == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
        if edge > last_y_ack_edge[pair]:
          last_y_ack_edge[pair] = edge
      if evk == "terminal_store" and sinfo is not None:
        sdir, _sfoff, _sblen, stxn = sinfo
        inflight_moves[(pair, sdir)].discard(tid)
        completed_move_txns.add((pair, stxn))
    elif evk == "wait_release":
      we_raw = row.get("wait_event")
      if we_raw is None:
        fail(f"mfe_w6 owner {pair}: wait_release missing wait_event at edge {edge}")
      we_id = _parse_int_or_hex(we_raw, "mfe_w6.wait_event")
      if int(row.get("w6_state", 0)) != 1:
        fail(f"mfe_w6 owner {pair}: wait_release w6_state={row.get('w6_state')} != 1 at edge {edge}")
      if we_id != tid:
        fail(f"mfe_w6 owner {pair}: wait_release wait_event 0x{we_id:x} != terminal_id 0x{tid:x}")
      sinfo = submit_tid_info.get((pair, we_id))
      if sinfo is not None:
        inflight_moves[(pair, sinfo[0])].discard(we_id)
        completed_move_txns.add((pair, sinfo[3]))
      local_ev = we_id >> 32
      prev_ev = wait_release_by_event[pair].get(local_ev)
      if prev_ev is None or edge > prev_ev:
        wait_release_by_event[pair][local_ev] = edge

  for pair in sorted(owners):
    lay = slot_layouts[slot_by_owner[pair]]
    offs = lay["offsets"]
    lens = lay["lengths"]
    got_in = {(foff, blen) for _e, foff, blen, _t, _tx in mfe_in_moves[pair]}
    want_in = {(offs[k], lens[k]) for k in ("A", "B", "D", "W")}
    if len(mfe_in_moves[pair]) != 4 or got_in != want_in:
      fail(
        f"ten_descriptor_mfe_overflow: owner {pair} inbound MOVEs {sorted(got_in)} "
        f"(count={len(mfe_in_moves[pair])}) != expected {sorted(want_in)}"
      )
    if len(mfe_out_moves[pair]) != 1:
      fail(
        f"intermediate_C_T_TK_external_move: owner {pair} expected 1 outbound Y MOVE, "
        f"got {len(mfe_out_moves[pair])}"
      )
    if pair not in w_move_txn:
      fail(f"mfe_w6: owner {pair} missing W inbound submit txn_id")
    for k, ev_id in lay["in_move_events"].items():
      if ev_id not in wait_release_by_event[pair]:
        fail(f"mfe_w6: owner {pair} missing wait_release for inbound {k} (event {ev_id})")
    for ch_ev in lay["chain_events"]:
      if ch_ev not in wait_release_by_event[pair]:
        fail(f"mfe_w6: owner {pair} missing wait_release for chain event {ch_ev}")
    if lay["out_y_event"] not in wait_release_by_event[pair]:
      fail(f"mfe_w6: owner {pair} missing wait_release for outbound Y (event {lay['out_y_event']})")

  if len(completed_move_txns) != 5 * len(owners):
    fail(
      f"ten_descriptor_mfe_overflow: expected {5 * len(owners)} distinct completed MFE move txns, "
      f"got {len(completed_move_txns)}"
    )

  # 3. W1 2-phase & per-owner mid-Ex5 retention + global conservation (BLOCKER-4).
  w1_rows: list[dict[str, Any]] = []
  phase_opens: dict[tuple[int, int], list[tuple[int, int]]] = {p: [] for p in owners}
  phase_rels: dict[tuple[int, int], list[tuple[int, int]]] = {p: [] for p in owners}
  lu_commits: dict[tuple[int, int], list[tuple[int, int]]] = {p: [] for p in owners}
  lu_receipts: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  lu_acks: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  retires: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  owner_state: dict[tuple[int, int], str] = dict.fromkeys(owners, "none")
  tile_owner_state: dict[tuple[int, int], str] = dict.fromkeys(owners, "none")
  term_cap = 2 * instances + 8
  peak_reserved_pairs = 0
  peak_reserved_terminals = 0

  for row in iter_v4_probe_stream(
    probe_dir / "w1_budget.jsonl",
    stream="w1_budget",
    request_bounds=probe_req["streams"]["w1_budget"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    w1_rows.append(row)
    evk = str(row["event_kind"])
    if evk in W1_TILE_GLOBAL_KINDS:
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w1_budget.owner")
    seq = int(row["seq"])
    rp = int(row["reserved_pairs"])
    fp = int(row["free_pairs"])
    rt = int(row["reserved_terminals"])
    ft = int(row["free_terminals"])
    if rp + fp != instances or rt + ft != term_cap:
      fail(f"w1_budget conservation violation at seq {seq}: pairs=({rp},{fp}) terms=({rt},{ft})")
    if rp > peak_reserved_pairs:
      peak_reserved_pairs = rp
    if rt > peak_reserved_terminals:
      peak_reserved_terminals = rt
    if evk == "tile_phase_open":
      if int(row["last_use_locked"]) != 0 or tile_owner_state.get(pair) != "active":
        fail(f"early_w1_release_between_phases: owner {pair} tile_phase_open has last_use_locked=1")
      tile_exp_rp = sum(2 for st in tile_owner_state.values() if st == "active")
      tile_exp_rt = sum(
        8 if st == "active" else 4 if st == "after_last_use" else 0 for st in tile_owner_state.values()
      )
      if rp != tile_exp_rp or rt != tile_exp_rt:
        fail(
          f"early_w1_release_between_phases: owner {pair} tile_phase_open at seq {seq} "
          f"(pairs={rp}, terms={rt}) != expected (pairs={tile_exp_rp}, terms={tile_exp_rt})"
        )
      grant_id = _parse_int_or_hex(row["ticket_key"], "w1_budget.ticket_key")
      phase_opens[pair].append((int(row["edge"]), grant_id))
    elif evk == "tile_phase_release":
      if int(row["last_use_locked"]) != 0 or tile_owner_state.get(pair) != "active":
        fail(f"early_w1_release_between_phases: owner {pair} tile_phase_release has last_use_locked=1")
      tile_exp_rp = sum(2 for st in tile_owner_state.values() if st == "active")
      tile_exp_rt = sum(
        8 if st == "active" else 4 if st == "after_last_use" else 0 for st in tile_owner_state.values()
      )
      if rp != tile_exp_rp or rt != tile_exp_rt:
        fail(
          f"early_w1_release_between_phases: owner {pair} tile_phase_release at seq {seq} "
          f"(pairs={rp}, terms={rt}) != expected (pairs={tile_exp_rp}, terms={tile_exp_rt})"
        )
      pmask = _parse_int_or_hex(row["phase_grant_mask"], "w1_budget.phase_grant_mask")
      if pmask.bit_count() != 2:
        fail(f"w1_budget: owner {pair} tile_phase_release mask 0x{pmask:x} does not release 2 instances")
      phase_rels[pair].append((int(row["edge"]), pmask))
    elif evk == "tile_matrix_last_use_commit":
      if int(row["last_use_locked"]) != 1:
        fail(f"w1_budget: owner {pair} tile_matrix_last_use_commit missing last_use_locked=1")
      lu_commits[pair].append((seq, int(row["edge"])))
      owner_state[pair] = "after_last_use"
      tile_owner_state[pair] = "after_last_use"
    elif evk == "tile_retire":
      owner_state[pair] = "retired"
      tile_owner_state[pair] = "retired"
    elif evk == "group_admit":
      tile_owner_state[pair] = "active"
      if all(st == "none" for st in owner_state.values()):
        for ow in owners:
          owner_state[ow] = "active"
      else:
        owner_state[pair] = "active"
    elif evk == "group_last_use_receipt":
      if int(row["last_use_locked"]) != 1:
        fail(f"w1_budget: owner {pair} group_last_use_receipt missing last_use_locked=1")
      lu_receipts[pair].append(seq)
      owner_state[pair] = "after_last_use"
    elif evk == "group_last_use_ack":
      if int(row["last_use_locked"]) != 1:
        fail(f"w1_budget: owner {pair} group_last_use_ack missing last_use_locked=1")
      lu_acks[pair].append(seq)
      owner_state[pair] = "after_last_use"
    elif evk == "group_retire":
      retires[pair].append(seq)
      owner_state[pair] = "retired"

    if evk in (
      "group_admit",
      "tile_matrix_last_use_commit",
      "group_last_use_receipt",
      "group_last_use_ack",
      "tile_retire",
      "group_retire",
    ):
      exp_rp = sum(2 for st in owner_state.values() if st == "active")
      exp_rt = sum(
        8 if st == "active" else 4 if st == "after_last_use" else 0 for st in owner_state.values()
      )
      if rp != exp_rp or rt != exp_rt:
        fail(
          f"w1_budget dual conservation mismatch at seq {seq} ({evk} owner {pair}): "
          f"got (pairs={rp}, terms={rt}) != expected (pairs={exp_rp}, terms={exp_rt})"
        )

  w1_quota = check_v4_last_use_quota(w1_rows, instances=instances, require_early_overlap=False)
  if len(owners) == 2 and (peak_reserved_pairs != 4 or peak_reserved_terminals != 16):
    fail(
      f"Ex5 dual mode failed simultaneous W1 co-residency: peak (pairs={peak_reserved_pairs}, "
      f"terminals={peak_reserved_terminals}) != (4, 16)"
    )

  phase0_gen: dict[tuple[int, int], int] = {}
  phase1_gen: dict[tuple[int, int], int] = {}
  open0_edge: dict[tuple[int, int], int] = {}
  rel0_edge: dict[tuple[int, int], int] = {}
  open1_edge: dict[tuple[int, int], int] = {}
  rel1_edge: dict[tuple[int, int], int] = {}
  tile_lu_edge: dict[tuple[int, int], int] = {}
  s1_wait_edge: dict[tuple[int, int], int] = {}
  s2_wait_edge: dict[tuple[int, int], int] = {}

  for pair in sorted(owners):
    if len(phase_opens[pair]) != 2 or len(phase_rels[pair]) != 2:
      fail(
        f"same_phase_reopen_after_stage1_end: owner {pair} expected 2 phase opens and 2 releases, "
        f"got opens={phase_opens[pair]}, rels={phase_rels[pair]}"
      )
    (o0, g0), (o1, g1) = phase_opens[pair]
    (r0, _m0), (r1, _m1) = phase_rels[pair]
    if not (g0 < g1):
      fail(
        f"same_phase_reopen_after_stage1_end: owner {pair} phase generations not strictly "
        f"increasing ({g0}, {g1})"
      )
    if not (o0 < r0 < o1 < r1):
      fail(f"owner {pair}: non-sequential 2-phase timeline open0={o0}, rel0={r0}, open1={o1}, rel1={r1}")
    phase0_gen[pair] = g0
    phase1_gen[pair] = g1
    open0_edge[pair] = o0
    rel0_edge[pair] = r0
    open1_edge[pair] = o1
    rel1_edge[pair] = r1

    if (
      len(lu_commits[pair]) != 1
      or len(lu_receipts[pair]) != 1
      or len(lu_acks[pair]) != 1
      or len(retires[pair]) != 1
    ):
      fail(
        f"early_w1_release_between_phases: owner {pair} expected exact 1 MATRIX_LAST_USE & retire, "
        f"got commits={lu_commits[pair]}, receipts={lu_receipts[pair]}, "
        f"acks={lu_acks[pair]}, retires={retires[pair]}"
      )
    c_seq, c_edge = lu_commits[pair][0]
    if not (c_seq < lu_receipts[pair][0] < lu_acks[pair][0] < retires[pair][0]):
      fail(f"owner {pair}: non-causal W1 last_use sequence")

    lay = slot_layouts[slot_by_owner[pair]]
    w_c0 = wait_release_by_event[pair][lay["chain_events"][0]]
    w_c1 = wait_release_by_event[pair][lay["chain_events"][1]]
    w_c2 = wait_release_by_event[pair][lay["chain_events"][2]]
    w_c3 = wait_release_by_event[pair][lay["chain_events"][3]]
    s1_wait_edge[pair] = max(w_c0, w_c1)
    s2_wait_edge[pair] = max(w_c2, w_c3)
    if not (r1 < c_edge and s2_wait_edge[pair] < c_edge):
      fail(
        f"premature_w1_release_mid_ex5: owner {pair} tile_matrix_last_use_commit at edge {c_edge} "
        f"preceded Phase 1 release ({r1}) or Stage 2 wait ({s2_wait_edge[pair]})"
      )
    tile_lu_edge[pair] = c_edge

  # 4. Passive boundary.json + services.json: 5 bound descriptors/owner (10 simultaneous in dual,
  #    disjoint L2 backing_ids) + full Plan §5.2 common epilogue.
  boundary = json.loads((passive / "boundary.json").read_text(encoding="utf-8"))
  services = json.loads((passive / "services.json").read_text(encoding="utf-8"))
  bind_counts: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  bind_descs: dict[tuple[int, int], list[dict[str, Any]]] = {p: [] for p in owners}
  input_rel_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  output_rdy_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  retire_rdy_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  retire_edges: dict[tuple[int, int], list[int]] = {p: [] for p in owners}
  completion_recs: dict[tuple[int, int], list[tuple[int, str, int]]] = {p: [] for p in owners}

  for msg in boundary.get("messages", ()):
    mtype = msg.get("type")
    fields = msg.get("fields")
    if not isinstance(fields, dict):
      continue
    if mtype == "TASK_BIND":
      p_ctx = (int(fields["ctx_slot"]), int(fields["ctx_generation"]))
      if p_ctx in bind_counts:
        bind_counts[p_ctx].append(int(fields["desc_count"]))
      continue
    if mtype == "TASK_BIND_DESC":
      p_ctx = (int(fields["ctx_slot"]), int(fields["ctx_generation"]))
      if p_ctx in bind_descs:
        bind_descs[p_ctx].append(fields)
      continue
    if mtype not in ("PHASE_SIGNAL", "RETIRE_READY", "RETIRE", "TASK_COMPLETION"):
      continue
    tk = _task_key_tuple(fields)
    msg_pair = owner_by_task_key.get(tk)
    if msg_pair is None:
      fail(f"boundary.json {mtype}: unrecognized task_key {tk}")
    edge = int(msg["edge"])
    if mtype == "PHASE_SIGNAL":
      sig_dir = str(fields.get("direction", ""))
      if sig_dir == "input_released":
        input_rel_edges[msg_pair].append(edge)
      elif sig_dir == "output_ready":
        output_rdy_edges[msg_pair].append(edge)
      else:
        fail(f"boundary.json PHASE_SIGNAL owner {msg_pair}: unexpected direction {sig_dir!r}")
    elif mtype == "RETIRE_READY":
      retire_rdy_edges[msg_pair].append(edge)
    elif mtype == "RETIRE":
      retire_edges[msg_pair].append(edge)
    elif mtype == "TASK_COMPLETION":
      completion_recs[msg_pair].append(
        (edge, str(fields.get("status", "")), int(fields.get("first_fault_ref", -1)))
      )

  private_l2 = list(services.get("private_l2", ()))
  seen_backings: set[str] = set()
  seen_allocs: set[str] = set()
  l2_per_owner: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  for entry in private_l2:
    ep = (int(entry["ctx_slot"]), int(entry["ctx_generation"]))
    if ep not in l2_per_owner:
      continue
    bid_str = str(entry["backing_id"])
    aid_str = str(entry["allocation_id"])
    if bid_str in seen_backings or aid_str in seen_allocs:
      fail(f"cross_context_tk_or_descriptor_aliasing: duplicate L2 backing/alloc {bid_str!r}/{aid_str!r}")
    seen_backings.add(bid_str)
    seen_allocs.add(aid_str)
    l2_per_owner[ep] += 1

  total_bound_descs = 0
  epilogue_summary: dict[str, dict[str, int]] = {}
  for pair in sorted(owners):
    if bind_counts[pair] != [5] or len(bind_descs[pair]) != 5 or l2_per_owner[pair] != 5:
      fail(
        f"ten_descriptor_mfe_overflow: owner {pair} expected 5 bound descriptors & 5 disjoint L2 "
        f"allocations, got bind_counts={bind_counts[pair]}, descs={len(bind_descs[pair])}, "
        f"l2={l2_per_owner[pair]}"
      )
    desc_ids = {int(d["binding_id"]) for d in bind_descs[pair]}
    if len(desc_ids) != 5:
      fail(f"cross_context_tk_or_descriptor_aliasing: owner {pair} non-distinct binding_ids {desc_ids}")
    total_bound_descs += 5

    if (
      len(input_rel_edges[pair]) != 1
      or len(output_rdy_edges[pair]) != 1
      or len(retire_rdy_edges[pair]) != 1
      or len(retire_edges[pair]) != 1
      or len(completion_recs[pair]) != 1
    ):
      fail(f"owner {pair}: incomplete Plan §5.2 common epilogue in boundary.json")
    lay = slot_layouts[slot_by_owner[pair]]
    max_in_wait = max(wait_release_by_event[pair][ev] for ev in lay["in_move_events"].values())
    y_wait = wait_release_by_event[pair][lay["out_y_event"]]
    e_in_rel = input_rel_edges[pair][0]
    e_out_rdy = output_rdy_edges[pair][0]
    e_ret_rdy = retire_rdy_edges[pair][0]
    e_ret = retire_edges[pair][0]
    e_comp, comp_status, comp_fault = completion_recs[pair][0]
    if comp_status != "DONE" or comp_fault != 0:
      fail(f"owner {pair}: TASK_COMPLETION status={comp_status!r} fault={comp_fault} != ('DONE', 0)")
    if not (max_in_wait < e_in_rel < e_out_rdy):
      fail(
        f"owner {pair}: non-causal INPUT_RELEASED {e_in_rel} "
        f"vs max_in_wait={max_in_wait}, out_rdy={e_out_rdy}"
      )
    if not (last_y_ack_edge[pair] < y_wait < e_out_rdy < e_ret_rdy < e_ret < e_comp):
      fail(
        f"owner {pair}: non-causal epilogue ack={last_y_ack_edge[pair]}, y_wait={y_wait}, "
        f"out_rdy={e_out_rdy}, ret_rdy={e_ret_rdy}, ret={e_ret}, comp={e_comp}"
      )
    epilogue_summary[f"ctx{pair[0]}_gen{pair[1]}"] = {
      "input_released_edge": e_in_rel,
      "first_y_submit_edge": first_y_submit_edge[pair],
      "last_y_ack_edge": last_y_ack_edge[pair],
      "y_wait_release_edge": y_wait,
      "output_ready_edge": e_out_rdy,
      "retire_ready_edge": e_ret_rdy,
      "retire_edge": e_ret,
      "task_completion_edge": e_comp,
    }

  # 5. 4-chain matrix verification + earliest `compute` edge join per (owner, chain, kord).
  tag_to_chain_ord: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
  chain_kpair_counter: dict[tuple[tuple[int, int], int], int] = Counter()
  for row in iter_v4_probe_stream(
    probe_dir / "uce_issue.jsonl",
    stream="uce_issue",
    request_bounds=probe_req["streams"]["uce_issue"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    if str(row["stage"]) != "e2_accept":
      continue
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "uce_issue.owner")
    slot = slot_by_owner[pair]
    rel_pc = _parse_int_or_hex(row["pc"], "uce_issue.pc") - text_bases[slot]
    op_row = _resolve_e2_op(policies[slot], slot_text[slot], rel_pc, instances=instances)
    if op_row is not None and op_row.get("step") == "mac":
      ch_idx = int(op_row["chain"])
      ptag = _parse_int_or_hex(row["parent_tag"], "uce_issue.parent_tag")
      kord = chain_kpair_counter[(pair, ch_idx)]
      chain_kpair_counter[(pair, ch_idx)] += 1
      tag_to_chain_ord[(pair, ptag)] = (ch_idx, kord)

  chain_macs: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  chain_tags: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  chain_phase_gens: dict[tuple[int, int], dict[int, set[int]]] = {p: defaultdict(set) for p in owners}
  stage_instances: dict[tuple[int, int], dict[int, set[int]]] = {p: {0: set(), 1: set()} for p in owners}
  stage_inst_compute_edges: dict[tuple[tuple[int, int], int, int], set[int]] = defaultdict(set)
  owner_compute_edges: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  inst_compute_edges: dict[int, set[int]] = {i: set() for i in range(instances)}
  all_active_instances: set[int] = set()
  stage2_compute_first: dict[tuple[tuple[int, int], int, int], int] = {}
  stage2_edges_pe_a: dict[tuple[tuple[int, int], int, int, int, int], tuple[int, ...]] = {}
  stage2_edges_pe_b: dict[tuple[tuple[int, int], int, int, int, int], tuple[int, ...]] = {}
  stage2_stall_pe_a: dict[tuple[tuple[int, int], int, int, int, int], tuple[int, ...]] = {}
  stage2_stall_pe_b: dict[tuple[tuple[int, int], int, int, int, int], tuple[int, ...]] = {}
  seen_mac_coords: set[tuple[tuple[int, int], int, int, int, int, int]] = set()

  for row in iter_pair_rows(passive, window, instances=instances):
    inst = uint(row, "instance", 4)
    edge = int(row["edge"])
    pg_raw = row.get("phase_generation")
    pg = -1 if pg_raw is None else int(pg_raw)
    row_owner_obj = row.get("owner")
    row_owner: tuple[int, int] | None = None
    if (
      isinstance(row_owner_obj, dict) and "ctx_slot" in row_owner_obj and "ctx_generation" in row_owner_obj
    ):
      row_owner = _resolve_owner(row_owner_obj, owners, owners_lo32, owners_lo16, "edges.owner")
    for comp in events(row, "compute"):
      vlanes = int(comp.get("valid_lanes", 0))
      if vlanes <= 0:
        continue
      if vlanes != 32:
        fail(f"edges.jsonl edge {edge} inst {inst}: compute valid_lanes={vlanes} != 32")
      tag_val = int(comp["tag"])
      matched_owner = row_owner
      if matched_owner is None or (matched_owner, tag_val) not in tag_to_chain_ord:
        cands = [p for p in owners if (p, tag_val) in tag_to_chain_ord]
        if len(cands) != 1:
          fail(f"edges.jsonl edge {edge}: cannot resolve owner for compute tag 0x{tag_val:x}")
        matched_owner = cands[0]
      ch_idx, kord = tag_to_chain_ord[(matched_owner, tag_val)]
      coord_key = (
        matched_owner,
        ch_idx,
        tag_val,
        int(comp.get("pe_block", 0)),
        int(comp.get("strip", 0)),
        int(comp.get("mt_index", 0)),
      )
      if coord_key in seen_mac_coords:
        fail(f"edges.jsonl compute: duplicate MAC coord {coord_key}")
      seen_mac_coords.add(coord_key)
      chain_macs[matched_owner][ch_idx] += vlanes
      chain_tags[matched_owner][ch_idx].add(tag_val)
      chain_phase_gens[matched_owner][ch_idx].add(pg)
      stage_id = 0 if ch_idx < 2 else 1
      stage_instances[matched_owner][stage_id].add(inst)
      stage_inst_compute_edges[(matched_owner, stage_id, inst)].add(edge)
      owner_compute_edges[matched_owner].add(edge)
      inst_compute_edges[inst].add(edge)
      all_active_instances.add(inst)
      if ch_idx in (2, 3):
        ck = (matched_owner, ch_idx, kord)
        prev = stage2_compute_first.get(ck)
        if prev is None or edge < prev:
          stage2_compute_first[ck] = edge
        if "a" in comp and isinstance(comp["a"], list):
          stage2_edges_pe_a[
            (matched_owner, ch_idx, kord, int(comp.get("pe_block", 0)), int(comp.get("strip", 0)))
          ] = tuple(int(x) for x in comp["a"])
        if "b" in comp and isinstance(comp["b"], list):
          stage2_edges_pe_b[
            (matched_owner, ch_idx, kord, int(comp.get("pe_block", 0)), int(comp.get("strip", 0)))
          ] = tuple(int(x) for x in comp["b"])

  for pair in sorted(owners):
    for ch_idx in range(4):
      if chain_macs[pair][ch_idx] != 8192:
        fail(
          f"dropped_fanout_consumer: owner {pair} chain {ch_idx} effective MACs "
          f"{chain_macs[pair][ch_idx]} != 8192"
        )
      if len(chain_tags[pair][ch_idx]) != 16:
        fail(
          f"owner {pair} chain {ch_idx}: expected 16 TK2 parent tags, got {len(chain_tags[pair][ch_idx])}"
        )
      want_pg = phase0_gen[pair] if ch_idx < 2 else phase1_gen[pair]
      if chain_phase_gens[pair][ch_idx] != {want_pg}:
        fail(
          f"same_phase_reopen_after_stage1_end: owner {pair} chain {ch_idx} phase_generations "
          f"{sorted(chain_phase_gens[pair][ch_idx])} != expected [{want_pg}]"
        )
    if len(stage_instances[pair][0]) != 2 or len(stage_instances[pair][1]) != 2:
      fail(
        f"owner {pair}: expected 2 distinct physical VME instances per phase, "
        f"got stage0={sorted(stage_instances[pair][0])}, stage1={sorted(stage_instances[pair][1])}"
      )
    if sum(chain_macs[pair].values()) != 32768:
      fail(f"owner {pair}: total MACs {sum(chain_macs[pair].values())} != 32768")

  if require_all_four_instances and len(owners) == 2 and all_active_instances != {0, 1, 2, 3}:
    fail(f"Ex5 dual expected all 4 physical VME instances {{0,1,2,3}}, got {sorted(all_active_instances)}")

  # Stage 2 PRELOAD provenance & R04/R18 PE A/B + preload_l_write verification from stall_and_am.jsonl.
  preload_fills_by_owner: dict[tuple[int, int], Counter[str]] = {p: Counter() for p in owners}
  preload_l_pending: dict[
    tuple[tuple[int, int], int, int, str, int, str], deque[tuple[int, list[int]]]
  ] = {}
  preload_l_words: dict[tuple[tuple[int, int], int, str, int, str], tuple[int, ...]] = {}
  for row in iter_v4_probe_stream(
    probe_dir / "stall_and_am.jsonl",
    stream="stall_and_am",
    request_bounds=probe_req["streams"]["stall_and_am"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    sdk = str(row.get("source_delivery_kind", ""))
    if sdk == "preload_fill":
      if stage2_preload:
        pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "stall_and_am.owner")
        pk = str(row.get("producer_kind", ""))
        preload_fills_by_owner[pair][pk] += 1
        slock_f = int(row["source_lock_id"])
        pside_f = str(row["preload_side"])
        lkey = (pair, int(row["instance"]), int(row["chain"]), pk, slock_f, pside_f)
        preload_l_pending.setdefault(lkey, deque()).append((int(row["edge"]), []))
      continue
    if sdk == "preload_l_write":
      if stage2_preload:
        pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "stall_and_am.owner")
        pk = str(row.get("producer_kind", ""))
        slock_w = int(row["source_lock_id"])
        pside_w = str(row["preload_side"])
        lkey = (pair, int(row["instance"]), int(row["chain"]), pk, slock_w, pside_w)
        q_l = preload_l_pending.get(lkey)
        if not q_l:
          fail(f"R04 orphan stall_and_am preload_l_write at edge {row['edge']} for {lkey}")
        fill_edge, words_acc = q_l[0]
        words_acc.append(_parse_int_or_hex(row["drain_word"], "stall_and_am.drain_word"))
        if len(words_acc) == 8:
          q_l.popleft()
          if not q_l:
            del preload_l_pending[lkey]
          l_done_key = (pair, fill_edge, pk, slock_w, pside_w)
          if l_done_key in preload_l_words:
            fail(f"R04 duplicate stall_and_am preload_l_write sequence for {l_done_key}")
          preload_l_words[l_done_key] = tuple(words_acc)
      continue
    if sdk in ("vrf_mac", "preload_mac") and row.get("parent_tag") is not None:
      pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "stall_and_am.owner")
      ptag_s = _parse_int_or_hex(row["parent_tag"], "stall_and_am.parent_tag")
      co_s = tag_to_chain_ord.get((pair, ptag_s))
      if co_s is None:
        fail(
          f"stall_and_am.{sdk} edge {row['edge']}: parent_tag 0x{ptag_s:x} for owner {pair} "
          f"not found in uce_issue e2_accept MAC tags"
        )
      ch_s, kord_s = co_s
      if row.get("chain") != ch_s:
        fail(
          f"stall_and_am.{sdk} edge {row['edge']}: chain {row.get('chain')!r} != expected {ch_s} "
          f"for parent_tag 0x{ptag_s:x}"
        )
      if (
        ch_s in (2, 3)
        and isinstance(row.get("pe_a"), list)
        and row.get("pe_block") is not None
        and row.get("pe_strip") is not None
      ):
        pk_s = (pair, ch_s, kord_s, int(row["pe_block"]), int(row["pe_strip"]))
        stage2_stall_pe_a[pk_s] = tuple(int(x) for x in row["pe_a"])
        if isinstance(row.get("pe_b"), list) and len(row["pe_b"]) >= 8:
          stage2_stall_pe_b[pk_s] = tuple(int(x) for x in row["pe_b"][:8])
  if stage2_preload:
    if preload_l_pending:
      fail(f"R04 incomplete stall_and_am preload_l_write sequences: {len(preload_l_pending)}")
    for pair in sorted(owners):
      if (
        preload_fills_by_owner[pair]["local_frame"] != 64
        or preload_fills_by_owner[pair]["external_move"] != 64
      ):
        fail(
          f"local_tk_and_external_w_producer_confused: owner {pair} stall_and_am preload_fill "
          f"counts {dict(preload_fills_by_owner[pair])} != {{'local_frame': 64, 'external_move': 64}}"
        )

  # 6. RVV FALU 3-phase split: FMA == 512 in (rel0, open1), CVT == 512+512+512, CMP == 0, TBL == 0.
  falu_elems, cvt_split, falu_edges = _verify_ex5_falu_three_phase_split(
    probe_dir,
    last_edge=last_edge,
    owners=owners,
    owners_lo16=owners_lo16,
    rel0_edge=rel0_edge,
    open1_edge=open1_edge,
    tile_lu_edge=tile_lu_edge,
  )
  for pair in sorted(owners):
    got = falu_elems[pair]
    if got[FALU_FMA] != 512:
      fail(f"skipped_vfadd: owner {pair} FALU_FMA active elements {got[FALU_FMA]} != 512")
    if got[FALU_CMP] != 0 or got[FALU_TBL] != 0:
      fail(f"owner {pair}: unexpected CMP/TBL uops in Ex5: {got}")
    if got[FALU_CVT] != 1536 or cvt_split[pair] != (512, 512, 512):
      fail(f"owner {pair}: FALU_CVT total/split {got[FALU_CVT]}/{cvt_split[pair]} != 1536/(512,512,512)")

  # 6b. Classify the 3 declared 1,024 B scratch regions (C, T, TK) per slot from observed
  #     phase-separated access roles when caller did not supply explicit `frame_offsets`.
  if frame_offsets is None:
    slot_c_cands: dict[str, set[int]] = defaultdict(set)
    slot_t_vec_w: dict[str, set[int]] = defaultdict(set)
    slot_t_scl_r: dict[str, set[int]] = defaultdict(set)
    slot_tk_scl_w: dict[str, set[int]] = defaultdict(set)
    for row in iter_v4_probe_stream(
      probe_dir / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=probe_req["streams"]["w4_payload"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      pkind = str(row["path_kind"])
      if pkind not in ("vec_req", "scalar_req"):
        continue
      pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "w4_payload.owner")
      addr = int(row["addr"])
      if addr < _FRAME_CPU_BASE:
        continue
      foff = addr - _FRAME_CPU_BASE
      slot = slot_by_owner[pair]
      s1024 = slot_layouts[slot]["scratch_1024"]
      reg_off = next((o for o in s1024 if o <= foff < o + 1024), None)
      if reg_off is None:
        continue
      edge = int(row["edge"])
      be = int(str(row["byte_enable"]), 16)
      bm = int(str(row["byte_mask"]), 16)
      is_w = be != 0
      r0 = rel0_edge[pair]
      o1 = open1_edge[pair]
      if pkind == "vec_req" and is_w and edge < r0:
        slot_c_cands[slot].add(reg_off)
      elif pkind == "vec_req" and is_w and r0 < edge < o1:
        slot_t_vec_w[slot].add(reg_off)
      elif pkind == "scalar_req" and (not is_w) and bm.bit_count() == 2 and r0 < edge < o1:
        slot_t_scl_r[slot].add(reg_off)
      elif pkind == "scalar_req" and is_w and be.bit_count() == 2 and r0 < edge < o1:
        slot_tk_scl_w[slot].add(reg_off)

    for slot, lay in slot_layouts.items():
      c_set = slot_c_cands[slot]
      t_set = slot_t_vec_w[slot] & slot_t_scl_r[slot]
      tk_set = slot_tk_scl_w[slot]
      if len(c_set) != 1 or len(t_set) != 1 or len(tk_set) != 1:
        fail(
          f"slot {slot}: cannot uniquely classify scratch roles from frame_envelope {lay['scratch_1024']}: "
          f"C={sorted(c_set)}, T={sorted(t_set)}, TK={sorted(tk_set)}"
        )
      c_off, t_off, tk_off = next(iter(c_set)), next(iter(t_set)), next(iter(tk_set))
      if {c_off, t_off, tk_off} != set(lay["scratch_1024"]):
        fail(
          f"slot {slot}: classified scratch roles {{C={c_off}, T={t_off}, TK={tk_off}}} "
          f"do not match declared 1024B scratch regions {lay['scratch_1024']}"
        )
      if stage2_preload:
        p_views = policies[slot]["views"]
        lf_offs = {
          int(p_views[int(ch["a_view"])]["offset"]) + int(ch.get("a_offset", 0))
          for ch in policies[slot]["chains"][2:4]
        }
        if lf_offs != {tk_off}:
          fail(
            f"slot {slot}: Stage 2 PRELOAD local A view offsets {sorted(lf_offs)} "
            f"!= classified TK offset {tk_off}"
          )
      lay["offsets"]["C"] = c_off
      lay["offsets"]["T"] = t_off
      lay["offsets"]["TK"] = tk_off
      lay["lengths"]["C"] = 1024
      lay["lengths"]["T"] = 1024
      lay["lengths"]["TK"] = 1024

  # 7. Full 512-element end-to-end W4 physical + cross-path ordering verification (shared R04/R24 engine).
  # Per-element records [owner][512]: elem_idx = 256*b + 16*m + n (C/D/T/Y) or 16*k + m (TK).
  c_writes: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  c_reads: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  d_reads: dict[tuple[int, int], list[list[tuple[int, int, int, str]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  t_writes: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  t_reads: dict[tuple[int, int], list[list[tuple[int, int, int, str]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  tk_writes: dict[tuple[int, int], list[list[tuple[int, int, int, str]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  tk_reads: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  w_reads: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(1024)] for p in owners
  }
  y_writes: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  y_reads: dict[tuple[int, int], list[list[tuple[int, int]]]] = {
    p: [[] for _ in range(512)] for p in owners
  }
  # wide 64B = 16 FP32 words: [owner][16] -> list of (req_edge, vis_or_rsp_edge, u32_val)
  wide_writes: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(16)] for p in owners
  }
  wide_reads: dict[tuple[int, int], list[list[tuple[int, int, int]]]] = {
    p: [[] for _ in range(16)] for p in owners
  }
  a_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b0_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  b1_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  w0_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  w1_read_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  # Stage 2 PRELOAD lock & producer tracking per owner
  tk_preload_rows: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  tk_preload_locks: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  tk_preload_closes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  w0_preload_rows: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  w1_preload_rows: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  w_preload_locks: dict[tuple[int, int], set[int]] = {p: set() for p in owners}
  w_preload_closes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)

  def _require_read_prod(txn: W4CompletedTxn, byte_offs: Sequence[int], want_prod: str, label: str) -> None:
    for bo in byte_offs:
      sh = txn.read_producers.get(bo)
      if sh is None or sh.producer_insn != want_prod:
        got = None if sh is None else sh.producer_insn
        fail(
          f"R04 {label} read provenance mismatch owner ({txn.owner[1]},{txn.owner[2]}) "
          f"op_seq=0x{txn.op_seq:x} cpu_addr=0x{txn.cpu_addr + bo:x} edge={txn.rsp_edge}: "
          f"producer={got!r} != expected {want_prod!r}"
        )

  def _on_ex5_txn(txn: W4CompletedTxn) -> None:
    pair = (txn.owner[1], txn.owner[2])
    if pair not in owners:
      fail(f"w4_payload unexpected owner {pair} outside admitted {sorted(owners)}")
    foff_base = txn.cpu_addr - _FRAME_CPU_BASE
    lay = slot_layouts[slot_by_owner[pair]]
    offs = lay["offsets"]
    has_wide = bool(lay["has_wide"])
    req_edge = txn.req_edge
    rsp_edge = txn.rsp_edge
    vis_edge = txn.store_vis_edge if txn.is_write else rsp_edge
    assert vis_edge is not None
    payload_bytes = txn.payload_bytes
    mask = txn.mask

    if txn.channel == "scalar":
      bc = len(payload_bytes)
      for inp_name, inp_len in (("A", 1024), ("B", 2048), ("D", 1024), ("W", 2048)):
        ioff = offs[inp_name]
        if foff_base < ioff + inp_len and ioff < foff_base + bc:
          if txn.is_write:
            fail(f"owner {pair}: illegal scalar write to immutable input {inp_name} at Frame {foff_base}")
      if bc == 2:
        u16_val = int.from_bytes(payload_bytes, "little")
        if not txn.is_write and offs["D"] <= foff_base < offs["D"] + 1024:
          _require_read_prod(txn, (0, 1), "mfe", "D_lhu")
          d_reads[pair][(foff_base - offs["D"]) // 2].append((req_edge, rsp_edge, u16_val, "scalar"))
        elif not txn.is_write and offs["T"] <= foff_base < offs["T"] + 1024:
          _require_read_prod(txn, (0, 1), "vse16", "T_lhu")
          t_reads[pair][(foff_base - offs["T"]) // 2].append((req_edge, rsp_edge, u16_val, "scalar"))
        elif txn.is_write and offs["TK"] <= foff_base < offs["TK"] + 1024:
          tk_writes[pair][(foff_base - offs["TK"]) // 2].append((req_edge, vis_edge, u16_val, "scalar"))
        elif txn.is_write and (
          offs["C"] <= foff_base < offs["C"] + 1024 or offs["Y"] <= foff_base < offs["Y"] + 1024
        ):
          fail(f"w4_payload owner {pair}: unexpected scalar 2B write at Frame {foff_base}")
      elif bc == 4 and has_wide and offs["wide"] <= foff_base < offs["wide"] + 64:
        u32_val = int.from_bytes(payload_bytes, "little")
        w_idx = (foff_base - offs["wide"]) // 4
        if txn.is_write:
          wide_writes[pair][w_idx].append((req_edge, vis_edge, u32_val))
        else:
          fail(f"w4_payload owner {pair}: unexpected scalar read from wide at Frame {foff_base}")
      return

    # Vector channel (`vec_req`/`vec_rsp`, 32B-aligned addr + bitmask `mask`).
    active_b = [b for b in range(32) if (mask >> b) & 1]
    for b in active_b:
      boff = foff_base + b
      if offs["A"] <= boff < offs["A"] + 1024:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input A at Frame {boff}")
        _require_read_prod(txn, (b,), "mfe", "A_vec")
        a_read_bytes[pair] += 1
      elif offs["B"] <= boff < offs["B"] + 1024:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input B0 at Frame {boff}")
        _require_read_prod(txn, (b,), "mfe", "B0_vec")
        b0_read_bytes[pair] += 1
      elif offs["B"] + 1024 <= boff < offs["B"] + 2048:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input B1 at Frame {boff}")
        _require_read_prod(txn, (b,), "mfe", "B1_vec")
        b1_read_bytes[pair] += 1
      elif offs["D"] <= boff < offs["D"] + 1024:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input D at Frame {boff}")
      elif offs["W"] <= boff < offs["W"] + 1024:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input W0 at Frame {boff}")
        _require_read_prod(txn, (b,), "mfe", "W0_vec")
        w0_read_bytes[pair] += 1
      elif offs["W"] + 1024 <= boff < offs["W"] + 2048:
        if txn.is_write:
          fail(f"owner {pair}: illegal vec write to immutable input W1 at Frame {boff}")
        _require_read_prod(txn, (b,), "mfe", "W1_vec")
        w1_read_bytes[pair] += 1

    # Stage 2 PRELOAD provenance + 8-word `preload_l_write` consumer parity on full 32B `vec_rsp`.
    if stage2_preload and not txn.is_write and mask == 0xFFFFFFFF:
      rsp_row = txn.rsp_row
      if offs["TK"] <= foff_base < offs["TK"] + 1024:
        pk_row = str(rsp_row.get("producer_kind", ""))
        pside = rsp_row.get("preload_side")
        mtxn_str = str(rsp_row.get("move_txn", ""))
        slock = rsp_row.get("source_lock_id")
        if pk_row != "local_frame" or pside != "A" or mtxn_str != "0x0" or type(slock) is not int:
          fail(
            f"local_tk_and_external_w_producer_confused: owner {pair} TK preload row at edge {rsp_edge} "
            f"got producer_kind={pk_row!r}, side={pside!r}, move_txn={mtxn_str!r}, lock={slock!r}"
          )
        l_words = preload_l_words.pop((pair, rsp_edge, pk_row, slock, str(pside)), None)
        if l_words is None:
          fail(f"R04 missing stall_and_am preload_l_write for TK vec_rsp owner {pair} edge {rsp_edge}")
        if struct.unpack("<8I", payload_bytes) != l_words:
          fail(
            f"R04 TK preload_l_write mismatch owner {pair} edge {rsp_edge} addr=0x{txn.cpu_addr:x}: "
            f"vec_rsp {struct.unpack('<8I', payload_bytes)} != preload_l_write {l_words}"
          )
        tk_preload_rows[pair] += 1
        tk_preload_locks[pair].add(slock)
        if int(rsp_row.get("last_reader_close", 0)) == 1:
          if tk_preload_rows[pair] != 64:
            fail(
              f"local_tk_and_external_w_producer_confused: owner {pair} TK last_reader_close "
              f"fired early at row {tk_preload_rows[pair]}/64"
            )
          tk_preload_closes[pair] += 1
      elif offs["W"] <= foff_base < offs["W"] + 2048:
        pk_row = str(rsp_row.get("producer_kind", ""))
        pside = rsp_row.get("preload_side")
        mtxn_raw = rsp_row.get("move_txn")
        slock = rsp_row.get("source_lock_id")
        mtxn_val = _parse_int_or_hex(mtxn_raw, "w4_payload.move_txn") if mtxn_raw is not None else -1
        if (
          pk_row != "external_move"
          or pside != "B"
          or mtxn_val != w_move_txn[pair]
          or type(slock) is not int
        ):
          fail(
            f"local_tk_and_external_w_producer_confused: owner {pair} W preload row at edge {rsp_edge} "
            f"got producer_kind={pk_row!r}, side={pside!r}, move_txn={mtxn_raw!r} "
            f"(expected 0x{w_move_txn[pair]:x}), lock={slock!r}"
          )
        l_words = preload_l_words.pop((pair, rsp_edge, pk_row, slock, str(pside)), None)
        if l_words is None:
          fail(f"R04 missing stall_and_am preload_l_write for W vec_rsp owner {pair} edge {rsp_edge}")
        if struct.unpack("<8I", payload_bytes) != l_words:
          fail(
            f"R04 W preload_l_write mismatch owner {pair} edge {rsp_edge} addr=0x{txn.cpu_addr:x}: "
            f"vec_rsp {struct.unpack('<8I', payload_bytes)} != preload_l_write {l_words}"
          )
        if foff_base < offs["W"] + 1024:
          w0_preload_rows[pair] += 1
        else:
          w1_preload_rows[pair] += 1
        w_preload_locks[pair].add(slock)
        if int(rsp_row.get("last_reader_close", 0)) == 1:
          w_preload_closes[pair] += 1

    # Decode 4B FP32 reads on `wide` (vle32.v) when present.
    if has_wide and not txn.is_write and offs["wide"] <= foff_base < offs["wide"] + 64:
      for b in range(0, 32, 4):
        if ((mask >> b) & 0xF) != 0xF:
          continue
        boff = foff_base + b
        if offs["wide"] <= boff < offs["wide"] + 64:
          _require_read_prod(txn, (b, b + 1, b + 2, b + 3), "sw", "wide_vle32")
          u32_val = int.from_bytes(payload_bytes[b : b + 4], "little")
          wide_reads[pair][(boff - offs["wide"]) // 4].append((req_edge, rsp_edge, u32_val))
      return

    # Decode 2B BF16 halfwords for C, D (alt-layout), T, TK, W, Y.
    for b in range(0, 32, 2):
      if ((mask >> b) & 0x3) != 0x3:
        continue
      boff = foff_base + b
      u16_val = int.from_bytes(payload_bytes[b : b + 2], "little")
      if offs["C"] <= boff < offs["C"] + 1024:
        idx = (boff - offs["C"]) // 2
        if txn.is_write:
          c_writes[pair][idx].append((req_edge, vis_edge, u16_val))
        else:
          _require_read_prod(txn, (b, b + 1), "vse16", "C_vle16")
          c_reads[pair][idx].append((req_edge, rsp_edge, u16_val))
      elif (not txn.is_write) and offs["D"] <= boff < offs["D"] + 1024:
        _require_read_prod(txn, (b, b + 1), "mfe", "D_vle16")
        d_reads[pair][(boff - offs["D"]) // 2].append((req_edge, rsp_edge, u16_val, "vec"))
      elif offs["T"] <= boff < offs["T"] + 1024:
        idx = (boff - offs["T"]) // 2
        if txn.is_write:
          t_writes[pair][idx].append((req_edge, vis_edge, u16_val))
        else:
          _require_read_prod(txn, (b, b + 1), "vse16", "T_vle16")
          t_reads[pair][idx].append((req_edge, rsp_edge, u16_val, "vec"))
      elif offs["TK"] <= boff < offs["TK"] + 1024:
        idx = (boff - offs["TK"]) // 2
        if txn.is_write:
          tk_writes[pair][idx].append((req_edge, vis_edge, u16_val, "vec"))
        else:
          _require_read_prod(txn, (b, b + 1), "sh", "TK_vle16")
          tk_reads[pair][idx].append((req_edge, rsp_edge, u16_val))
      elif (not txn.is_write) and offs["W"] <= boff < offs["W"] + 2048:
        idx = (boff - offs["W"]) // 2
        w_reads[pair][idx].append((req_edge, rsp_edge, u16_val))
      elif offs["Y"] <= boff < offs["Y"] + 1024:
        idx = (boff - offs["Y"]) // 2
        if txn.is_write:
          y_writes[pair][idx].append((req_edge, vis_edge, u16_val))
        else:
          y_reads[pair][idx].append((req_edge, rsp_edge))

  verify_w4_capture(
    passive,
    instances=instances,
    last_edge=last_edge,
    run_id=passive_run,
    probe_req=probe_req,
    window=window,
    boundary=boundary,
    require_uce_issue=True,
    on_txn=_on_ex5_txn,
  )
  if stage2_preload and preload_l_words:
    fail(f"R04 {len(preload_l_words)} unmatched stall_and_am preload_l_write row(s) without W4 vec_rsp")

  # Verify ALL 512 elements per owner across C -> D(+wide) -> T -> TK -> Stage 2 compute -> Y!
  bookmark_coords = ((0, 0), (15, 31), (0, 15), (0, 16), (3, 19))
  bookmarks_out: dict[str, dict[str, dict[str, Any]]] = {}
  full_tables_out: dict[str, list[dict[str, Any]]] = {}

  for pair in sorted(owners):
    ctx_id = pair[0]
    lay = slot_layouts[slot_by_owner[pair]]
    has_wide = bool(lay["has_wide"])
    exp = expected_intermediates_by_ctx.get(ctx_id)
    if exp is None:
      fail(f"missing expected_intermediates_by_ctx entry for ctx {ctx_id}")
    exp_c = struct.unpack("<512H", exp["C"])
    exp_d = struct.unpack("<512H", exp["D"])
    exp_t = struct.unpack("<512H", exp["T"])
    exp_y = struct.unpack("<512H", exp["Y"])
    w_raw = (
      launch.inputs.get(f"ctx{ctx_id}_W")
      or (launch.inputs.get("W") if (ctx_id == 0 or len(owners) == 1) else None)
      or exp.get("W")
    )
    if not isinstance(w_raw, (bytes, bytearray)) or len(w_raw) != 2048:
      fail(f"R04 missing 2048B W input for owner {pair} PE B verification")
    exp_w = struct.unpack("<1024H", w_raw)
    for ch_w in (2, 3):
      blk_off = (ch_w - 2) * 512
      for kp_w in range(16):
        for pb_w in range(4):
          n_loc = (pb_w % 2) * 8
          exp_pb = tuple(
            exp_w[blk_off + (2 * kp_w) * 16 + n_loc + j]
            | (exp_w[blk_off + (2 * kp_w + 1) * 16 + n_loc + j] << 16)
            for j in range(8)
          )
          for st_w in range(4):
            pk_w = (pair, ch_w, kp_w, pb_w, st_w)
            sb_words = stage2_stall_pe_b.get(pk_w)
            if sb_words is None:
              fail(
                f"R04 missing stall_and_am pe_b for owner {pair} "
                f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}"
              )
            if sb_words != exp_pb:
              fail(
                f"R04 stall_and_am pe_b mismatch for owner {pair} "
                f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}: "
                f"got {sb_words} != expected {exp_pb}"
              )
            if stage2_preload or stage2_edges_pe_b:
              eb_words = stage2_edges_pe_b.get(pk_w)
              if eb_words is None:
                fail(
                  f"R04 missing edges.compute.b for owner {pair} "
                  f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}"
                )
              if eb_words[:8] != exp_pb:
                fail(
                  f"R04 edges.compute.b mismatch for owner {pair} "
                  f"chain={ch_w} kpair={kp_w} pe_block={pb_w} strip={st_w}: "
                  f"got {eb_words[:8]} != expected {exp_pb}"
                )

    if a_read_bytes[pair] != 1024 or b0_read_bytes[pair] != 1024 or b1_read_bytes[pair] != 1024:
      fail(
        f"owner {pair}: Stage 1 read bytes (A={a_read_bytes[pair]}, B0={b0_read_bytes[pair]}, "
        f"B1={b1_read_bytes[pair]}) != (1024, 1024, 1024)"
      )
    if w0_read_bytes[pair] != 1024 or w1_read_bytes[pair] != 1024:
      fail(
        f"owner {pair}: Stage 2 W read bytes ({w0_read_bytes[pair]}, {w1_read_bytes[pair]}) != (1024, 1024)"
      )
    for w_elem_idx in range(1024):
      wr_list = w_reads[pair][w_elem_idx]
      if len(wr_list) != 1 or wr_list[0][2] != exp_w[w_elem_idx]:
        fail(
          f"R04 W read mismatch owner {pair} elem={w_elem_idx}: "
          f"got {wr_list} != expected 0x{exp_w[w_elem_idx]:04x}"
        )

    if stage2_preload:
      if (
        tk_preload_rows[pair] != 64
        or len(tk_preload_locks[pair]) != 1
        or tk_preload_closes[pair] != 1
        or w0_preload_rows[pair] != 32
        or w1_preload_rows[pair] != 32
        or len(w_preload_locks[pair]) != 2
        or w_preload_closes[pair] != 2
        or (tk_preload_locks[pair] & w_preload_locks[pair])
      ):
        fail(
          f"local_tk_and_external_w_producer_confused: owner {pair} preload summary mismatch "
          f"(tk_rows={tk_preload_rows[pair]}, tk_locks={sorted(tk_preload_locks[pair])}, "
          f"tk_closes={tk_preload_closes[pair]}, w_rows=({w0_preload_rows[pair]},{w1_preload_rows[pair]}), "
          f"w_locks={sorted(w_preload_locks[pair])}, w_closes={w_preload_closes[pair]})"
        )

    w_c0 = wait_release_by_event[pair][lay["chain_events"][0]]
    w_c1 = wait_release_by_event[pair][lay["chain_events"][1]]
    in_d_wait = wait_release_by_event[pair][lay["in_move_events"]["D"]]
    want_tk_reads = 2 if stage2_preload else 1
    want_d_chan = "scalar" if has_wide else "vec"

    # Verify wide sw -> vle32.v RAW and vle32.v -> next sw WAR across all 32 iters x 16 FP32 words.
    wide_rsp_by_elem: dict[int, int] = {}
    if has_wide:
      for w_idx in range(16):
        ww = wide_writes[pair][w_idx]
        wr = wide_reads[pair][w_idx]
        if len(ww) != 32 or len(wr) != 32:
          fail(
            f"owner {pair} wide word {w_idx}: expected 32 sw writes & 32 vle32 reads, "
            f"got ({len(ww)}, {len(wr)})"
          )
        for it in range(32):
          sw_req, sw_vis, sw_u32 = ww[it]
          vr_req, vr_rsp, vr_u32 = wr[it]
          if not (sw_req <= sw_vis < vr_req <= vr_rsp):
            fail(
              f"sw_vle32_stale_read: owner {pair} wide word {w_idx} iter {it} "
              f"sw=({sw_req},{sw_vis}) vs vle32=({vr_req},{vr_rsp})"
            )
          if it + 1 < 32 and not (vr_rsp < ww[it + 1][0]):
            fail(
              f"sw_vle32_war_violation: owner {pair} wide word {w_idx} iter {it} "
              f"vle32_rsp={vr_rsp} >= next_sw_req={ww[it + 1][0]}"
            )
          # Map (iter, w_idx) back to physical D/C/T element index `elem_phys = 16*it + w_idx`.
          elem_phys = 16 * it + w_idx
          b_blk = elem_phys // 256
          rem = elem_phys % 256
          m_r, n_c = rem // 16, rem % 16
          k_log = 16 * b_blk + n_c
          want_fp32 = exp_d[m_r * 32 + k_log] << 16
          if sw_u32 != want_fp32 or vr_u32 != want_fp32:
            fail(
              f"D_wide mismatch at (m={m_r}, k={k_log}): sw=0x{sw_u32:08x}, vle32=0x{vr_u32:08x} "
              f"!= expected 0x{want_fp32:08x}"
            )
          wide_rsp_by_elem[elem_phys] = vr_rsp

    owner_bmarks: dict[str, dict[str, Any]] = {}
    owner_table: list[dict[str, Any]] = []
    for m_r in range(16):
      for k_c in range(32):
        b_blk = k_c >> 4
        n_c = k_c & 15
        elem_phys = 256 * b_blk + 16 * m_r + n_c
        tk_idx = 16 * k_c + m_r
        log_idx = 32 * m_r + k_c

        cw = c_writes[pair][elem_phys]
        cr = c_reads[pair][elem_phys]
        if len(cw) != 1 or len(cr) != 1:
          fail(f"owner {pair} C(m={m_r},k={k_c}): expected 1 write & 1 read, got ({len(cw)},{len(cr)})")
        cw_req, cw_vis, cw_val = cw[0]
        cr_req, cr_rsp, cr_val = cr[0]
        if cw_val != exp_c[log_idx] or cr_val != exp_c[log_idx]:
          fail(
            f"C mismatch at (m={m_r}, k={k_c}): write=0x{cw_val:04x}, read=0x{cr_val:04x} "
            f"!= expected 0x{exp_c[log_idx]:04x}"
          )
        blk_wait = w_c0 if b_blk == 0 else w_c1
        if not (cw_req <= cw_vis < blk_wait and s1_wait_edge[pair] < cr_req <= cr_rsp):
          fail(
            f"stage2_read_before_stage1_wait: owner {pair} C(m={m_r},k={k_c}) "
            f"cw_vis={cw_vis}, blk_wait={blk_wait}, s1_wait={s1_wait_edge[pair]}, cr_req={cr_req}"
          )

        dr = d_reads[pair][elem_phys]
        if len(dr) != 1 or dr[0][3] != want_d_chan:
          fail(f"owner {pair} D(m={m_r},k={k_c}): expected 1 {want_d_chan} read, got {dr}")
        dr_req, dr_rsp, dr_val, _dch = dr[0]
        if dr_val != exp_d[log_idx]:
          fail(f"D mismatch at (m={m_r}, k={k_c}): read=0x{dr_val:04x} != expected 0x{exp_d[log_idx]:04x}")
        if not (in_d_wait < dr_req <= dr_rsp):
          fail(f"owner {pair} D(m={m_r},k={k_c}): read {dr_req} preceded inbound D wait {in_d_wait}")

        tw = t_writes[pair][elem_phys]
        tr = t_reads[pair][elem_phys]
        if len(tw) != 1 or len(tr) != 1 or tr[0][3] != "scalar":
          fail(f"owner {pair} T(m={m_r},k={k_c}): expected 1 vec write & 1 scalar lhu, got ({tw},{tr})")
        tw_req, tw_vis, tw_val = tw[0]
        tr_req, tr_rsp, tr_val, _tch = tr[0]
        if tw_val != exp_t[log_idx] or tr_val != exp_t[log_idx]:
          fail(
            f"skipped_vfadd_or_T_mismatch at (m={m_r}, k={k_c}): write=0x{tw_val:04x}, read=0x{tr_val:04x} "
            f"!= expected 0x{exp_t[log_idx]:04x}"
          )
        d_src_rsp = wide_rsp_by_elem[elem_phys] if has_wide else dr_rsp
        if not (max(cr_rsp, d_src_rsp) < tw_req <= tw_vis < tr_req <= tr_rsp):
          fail(
            f"vse16_lhu_causality_violation: owner {pair} T(m={m_r},k={k_c}) "
            f"src_rsp={max(cr_rsp, d_src_rsp)}, tw=({tw_req},{tw_vis}), lhu=({tr_req},{tr_rsp})"
          )

        tkw = tk_writes[pair][tk_idx]
        tkr = tk_reads[pair][tk_idx]
        if len(tkw) != 1 or tkw[0][3] != "scalar":
          fail(
            f"half_line_missing_marks_ready: owner {pair} TK(m={m_r},k={k_c}) "
            f"expected 1 scalar sh write, got {tkw}"
          )
        tkw_req, tkw_vis, tkw_val, _tkch = tkw[0]
        if tkw_val != exp_t[log_idx]:
          fail(
            f"wrong_tk_sh_transpose_offset at (m={m_r}, k={k_c}): TK sh write=0x{tkw_val:04x} "
            f"!= expected T[m,k]=0x{exp_t[log_idx]:04x}"
          )
        if len(tkr) != want_tk_reads:
          fail(
            f"owner {pair} TK(m={m_r},k={k_c}): expected {want_tk_reads} Stage 2 vec read(s), "
            f"got {len(tkr)}"
          )
        kpair = k_c >> 1
        k_half = k_c & 1
        pe_blk_l = 2 * (m_r >> 3)
        pe_strip = (m_r >> 1) & 3
        row_in_strip = m_r & 1
        c2_cf = stage2_compute_first[(pair, 2, kpair)]
        c3_cf = stage2_compute_first[(pair, 3, kpair)]
        for ch_s2 in (2, 3):
          for pblk in (pe_blk_l, pe_blk_l + 1):
            pk_key = (pair, ch_s2, kpair, pblk, pe_strip)
            pe_words = stage2_stall_pe_a.get(pk_key)
            if pe_words is None or row_in_strip >= len(pe_words):
              fail(
                f"R04 missing stall_and_am pe_a for owner {pair} (m={m_r},k={k_c}) "
                f"chain={ch_s2} kpair={kpair} pe_block={pblk} strip={pe_strip}"
              )
            got_u16 = (pe_words[row_in_strip] >> (16 * k_half)) & 0xFFFF
            if got_u16 != exp_t[log_idx]:
              fail(
                f"R04 stall_and_am pe_a mismatch for owner {pair} (m={m_r},k={k_c}) "
                f"chain={ch_s2} pe_block={pblk} strip={pe_strip}: "
                f"got 0x{got_u16:04x} != expected 0x{exp_t[log_idx]:04x}"
              )
            if stage2_preload or stage2_edges_pe_a:
              ed_words = stage2_edges_pe_a.get(pk_key)
              if ed_words is None or row_in_strip >= len(ed_words):
                fail(
                  f"R04 missing edges.compute.a for owner {pair} (m={m_r},k={k_c}) "
                  f"chain={ch_s2} kpair={kpair} pe_block={pblk} strip={pe_strip}"
                )
              got_ed_u16 = (ed_words[row_in_strip] >> (16 * k_half)) & 0xFFFF
              if got_ed_u16 != exp_t[log_idx]:
                fail(
                  f"R04 edges.compute.a mismatch for owner {pair} (m={m_r},k={k_c}) "
                  f"chain={ch_s2} pe_block={pblk} strip={pe_strip}: "
                  f"got 0x{got_ed_u16:04x} != expected 0x{exp_t[log_idx]:04x}"
                )
        for tkr_idx, (tkr_req, tkr_rsp, tkr_val) in enumerate(tkr):
          if tkr_val != exp_t[log_idx]:
            fail(
              f"wrong_tk_sh_transpose_offset at (m={m_r}, k={k_c}): "
              f"TK Stage 2 read[{tkr_idx}]=0x{tkr_val:04x} != expected 0x{exp_t[log_idx]:04x}"
            )
          if not (tr_rsp < tkw_req <= tkw_vis < tkr_req <= tkr_rsp):
            fail(
              f"stage2_read_before_stage1_wait: owner {pair} TK(m={m_r},k={k_c}) "
              f"lhu_rsp={tr_rsp}, sh=({tkw_req},{tkw_vis}), tk_read=({tkr_req},{tkr_rsp})"
            )
          if not stage2_preload:
            if not (tkr_rsp < min(c2_cf, c3_cf)):
              fail(
                f"owner {pair} TK(m={m_r},k={k_c}): shared TK read_rsp={tkr_rsp} >= "
                f"min(c2_compute={c2_cf}, c3_compute={c3_cf})"
              )
          else:
            target_cf = c2_cf if tkr_idx == 0 else c3_cf
            if not (tkr_rsp < target_cf):
              fail(
                f"owner {pair} TK(m={m_r},k={k_c}): preload read[{tkr_idx}] rsp={tkr_rsp} >= "
                f"chain_{2 + tkr_idx}_compute={target_cf}"
              )

        yw = y_writes[pair][elem_phys]
        yr = y_reads[pair][elem_phys]
        if len(yr) != 0 or len(yw) != 1:
          fail(
            f"owner {pair} Y(m={m_r},n={k_c}): expected 1 write & 0 CPU reads, got ({len(yw)},{len(yr)})"
          )
        yw_req, yw_vis, yw_val = yw[0]
        if yw_val != exp_y[log_idx]:
          fail(f"Y mismatch at (m={m_r}, n={k_c}): write=0x{yw_val:04x} != expected 0x{exp_y[log_idx]:04x}")
        if not (yw_req <= yw_vis < first_y_submit_edge[pair]):
          fail(
            f"owner {pair} Y(m={m_r},n={k_c}): y_vis={yw_vis} >= first_y_submit={first_y_submit_edge[pair]}"
          )

        if include_full_tk_table or (m_r, k_c) in bookmark_coords:
          rec = {
            "m": m_r,
            "k": k_c,
            "c_hex": f"0x{cw_val:04x}",
            "d_hex": f"0x{dr_val:04x}",
            "t_hex": f"0x{tw_val:04x}",
            "tk_hex": f"0x{tkw_val:04x}",
            "c_vis_edge": cw_vis,
            "t_vis_edge": tw_vis,
            "lhu_rsp_edge": tr_rsp,
            "sh_vis_edge": tkw_vis,
            "tk_read_rsp_edges": [r[1] for r in tkr],
            "c2_compute_first_edge": c2_cf,
            "c3_compute_first_edge": c3_cf,
          }
          if (m_r, k_c) in bookmark_coords:
            owner_bmarks[f"({m_r},{k_c})"] = rec
          if include_full_tk_table:
            owner_table.append(rec)

    okey = f"ctx{pair[0]}_gen{pair[1]}"
    bookmarks_out[okey] = owner_bmarks
    if include_full_tk_table:
      full_tables_out[okey] = owner_table

  # 8. Honest per-(owner, phase) & dual overlap summary (never claiming FOUR_MAC or triple-LMD).
  engine_edges: dict[tuple[int, int], set[int]] = {
    pair: (owner_compute_edges[pair] | falu_edges[pair] | mfe_engine_edges[pair]) for pair in owners
  }
  intra_phase_span: dict[str, dict[str, int]] = {}
  intra_phase_same_edge: dict[str, dict[str, int]] = {}
  for pair in sorted(owners):
    pkey = f"ctx{pair[0]}_gen{pair[1]}"
    intra_phase_span[pkey] = {}
    intra_phase_same_edge[pkey] = {}
    for stage_id, sname in ((0, "stage1"), (1, "stage2")):
      ia, ib = sorted(stage_instances[pair][stage_id])
      ea = stage_inst_compute_edges[(pair, stage_id, ia)]
      eb = stage_inst_compute_edges[(pair, stage_id, ib)]
      if not ea or not eb:
        fail(f"owner {pair} {sname}: empty compute edge set on instance {ia} or {ib}")
      span_ov = max(0, min(max(ea), max(eb)) - max(min(ea), min(eb)))
      if not (stage2_preload and stage_id == 1) and span_ov <= 0:
        fail(f"owner {pair} {sname}: 2-VME instances ({ia},{ib}) did not interleave over a shared span")
      intra_phase_span[pkey][sname] = span_ov
      intra_phase_same_edge[pkey][sname] = len(ea & eb)

  overlap_info: dict[str, Any] | None = None
  if len(owners) == 2:
    p0, p1 = sorted(owners)
    e0, e1 = owner_compute_edges[p0], owner_compute_edges[p1]
    eng0, eng1 = engine_edges[p0], engine_edges[p1]
    eng_ov_start = max(min(eng0), min(eng1))
    eng_ov_end = min(max(eng0), max(eng1))
    vme_span_ov = max(0, min(max(e0), max(e1)) - max(min(e0), min(e1)))
    same_edge_4vme = (
      len(inst_compute_edges[0] & inst_compute_edges[1] & inst_compute_edges[2] & inst_compute_edges[3])
      if {0, 1, 2, 3}.issubset(inst_compute_edges)
      else 0
    )
    overlap_info = {
      "intra_phase_vme_interleaved_span_edges": intra_phase_span,
      "intra_phase_same_edge_vme_mac_beats": intra_phase_same_edge,
      "all_active_instances": sorted(all_active_instances),
      "peak_reserved_pairs": peak_reserved_pairs,
      "peak_reserved_terminals": peak_reserved_terminals,
      "cross_owner_engine_interleaved_span_window": [eng_ov_start, eng_ov_end],
      "cross_owner_engine_interleaved_span_edges": max(0, eng_ov_end - eng_ov_start),
      "cross_owner_same_edge_engine_beats": len(eng0 & eng1),
      "cross_owner_vme_interleaved_span_edges": vme_span_ov,
      "cross_owner_same_edge_vme_mac_beats": len(e0 & e1),
      "same_edge_4vme_mac_beats": same_edge_4vme,
      "cross_owner_parallel_4vme_compute_observed": bool(same_edge_4vme > 0),
    }
    if require_dual_overlap and overlap_info["cross_owner_engine_interleaved_span_edges"] <= 0:
      fail("Ex5 dual run has ZERO cross-owner engine interleaved span overlap")
    if require_cross_owner_vme_overlap and overlap_info["cross_owner_same_edge_vme_mac_beats"] <= 0:
      fail("Ex5 dual run has ZERO cross-owner same-edge VME MAC handshakes")

  return {
    "owners": sorted(owners),
    "stage2_preload": stage2_preload,
    "total_bound_descriptors": total_bound_descs,
    "completed_move_txns": len(completed_move_txns),
    "max_inflight_moves_by_dir": {
      f"ctx{p[0]}_gen{p[1]}_{d}": cnt for (p, d), cnt in sorted(max_inflight_by_dir.items())
    },
    "per_owner_phase_gens": {
      f"ctx{c}_gen{g}": [phase0_gen[(c, g)], phase1_gen[(c, g)]] for c, g in sorted(owners)
    },
    "per_owner_stage_instances": {
      f"ctx{c}_gen{g}": {
        "stage1": sorted(stage_instances[(c, g)][0]),
        "stage2": sorted(stage_instances[(c, g)][1]),
      }
      for c, g in sorted(owners)
    },
    "all_active_instances": sorted(all_active_instances),
    "per_owner_total_macs": {f"ctx{c}_gen{g}": sum(chain_macs[(c, g)].values()) for c, g in sorted(owners)},
    "per_owner_falu_elems": {
      f"ctx{c}_gen{g}": {
        "fma": falu_elems[(c, g)][FALU_FMA],
        "cvt_split": list(cvt_split[(c, g)]),
        "cmp": falu_elems[(c, g)][FALU_CMP],
        "tbl": falu_elems[(c, g)][FALU_TBL],
      }
      for c, g in sorted(owners)
    },
    "per_owner_epilogue": epilogue_summary,
    "w1_quota": w1_quota,
    "ex5_tk_bookmarks": bookmarks_out,
    **({"ex5_tk_table": full_tables_out} if include_full_tk_table else {}),
    "dual_overlap": overlap_info,
    "substitutes_for_four_mac": False,
    "substitutes_for_triple_lmd": False,
    "report_verdict": report.get("verdict"),
  }


__all__ = [
  "measure_capture_stream_sizes",
  "summarize_dual_vme_overlap",
  "verify_dual_block_matmul_a_sharing",
  "verify_ex4_vs_pure_matmul_and_signed_zero",
  "verify_ex5_matmul_add_matmul",
  "verify_kloop_preload_slices",
  "verify_kloop_serial_control",
  "verify_matmul_relu_fusion",
  "verify_preload_slot_markers",
  "verify_pure_vector_zero_matrix",
  "verify_slot_disasm_zero_unknown",
]
