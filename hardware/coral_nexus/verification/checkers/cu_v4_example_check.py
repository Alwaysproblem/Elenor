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
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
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
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import _FRAME_CPU_BASE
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

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pkind = str(row["path_kind"])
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


__all__ = [
  "measure_capture_stream_sizes",
  "summarize_dual_vme_overlap",
  "verify_dual_block_matmul_a_sharing",
  "verify_ex4_vs_pure_matmul_and_signed_zero",
  "verify_kloop_preload_slices",
  "verify_kloop_serial_control",
  "verify_matmul_relu_fusion",
  "verify_preload_slot_markers",
  "verify_pure_vector_zero_matrix",
  "verify_slot_disasm_zero_unknown",
]
