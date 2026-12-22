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

import re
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
  FALU_CMP,
  FALU_CVT,
  FALU_FMA,
  FALU_TBL,
  _read_falu_uop_stream,
)
from pipeline_validator.cosim.cu_launch import V4Launch
from pipeline_validator.cosim.run import REPO_ROOT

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
) -> dict[tuple[int, int], dict[int, int]]:
  """Stream `rvv_falu_uop.jsonl`, pair issue/return 1-to-1, and sum active elements per owner."""
  uop_path = probe_dir / "rvv_falu_uop.jsonl"
  if not uop_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing preserved RVV stream: {uop_path}")
  svc_path = probe_dir / "rvv_service.jsonl"
  if not svc_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing preserved RVV stream: {svc_path}")
  import json

  svc_hdr = json.loads(svc_path.read_text(encoding="utf-8").splitlines()[0])
  rs_lanes = int(svc_hdr["rs_lanes"])
  _hdr, uop_rows = _read_falu_uop_stream(uop_path, expected_rs_lanes=rs_lanes, expected_last_edge=last_edge)

  issues: dict[tuple[int, int, int, int, int, int], dict[str, Any]] = {}
  matched: set[tuple[int, int, int, int, int, int]] = set()
  elems_by_owner: dict[tuple[int, int], dict[int, int]] = {
    pair: {FALU_FMA: 0, FALU_CMP: 0, FALU_CVT: 0, FALU_TBL: 0} for pair in owners
  }

  for row in uop_rows:
    key = (
      int(row["ctx_slot"]),
      int(row["ctx_generation"]),
      int(row["op_seq"]),
      int(row["rob_entry"]),
      int(row["uop_idx"]),
      int(row["uop_type"]),
    )
    if row["event"] == "issue":
      if key in issues:
        fail(f"rvv_falu_uop: duplicate issue key {key}")
      issues[key] = row
    elif row["event"] == "return":
      iss = issues.get(key)
      if iss is None or key in matched:
        fail(f"rvv_falu_uop: unmatched or duplicate return key {key}")
      if (
        iss["unit"] != row["unit"]
        or iss["last_uop"] != row["last_uop"]
        or iss["active_byte_mask"] != row["active_byte_mask"]
        or iss["sew"] != row["sew"]
        or not (int(iss["edge"]) < int(row["edge"]))
      ):
        fail(f"rvv_falu_uop: issue/return mismatch or non-causal edge for key {key}")
      matched.add(key)
      ctx = int(row["ctx_slot"])
      gen16 = int(row["ctx_generation"]) & 0xFFFF
      owner = owners_lo16.get((ctx, gen16))
      if owner is None:
        fail(f"rvv_falu_uop: unowned record (ctx={ctx}, gen16={gen16})")
      elem_bytes = 1 << int(row["sew"])
      active_bytes = int(row["active_byte_mask"]).bit_count()
      if active_bytes % elem_bytes != 0:
        fail(
          f"rvv_falu_uop: misaligned active_byte_mask 0x{int(row['active_byte_mask']):x} for {elem_bytes}B"
        )
      elems_by_owner[owner][int(row["uop_type"])] += active_bytes // elem_bytes
      if edges_out is not None:
        edges_out[owner].add(int(iss["edge"]))
        edges_out[owner].add(int(row["edge"]))

  if len(matched) != len(issues):
    fail(f"rvv_falu_uop: {len(issues) - len(matched)} issued FALU uops never returned")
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


__all__ = [
  "summarize_dual_vme_overlap",
  "verify_dual_block_matmul_a_sharing",
  "verify_pure_vector_zero_matrix",
  "verify_slot_disasm_zero_unknown",
]
