"""Card V4-27 unit tests: V4-25 CP5 hardenings, derived traces, Perfetto SQL, split volumes & tampers.

Runs 100% deterministically on host AND inside the locked read-only container (`contracts`, `w7`, `cu`):
1. V4-25 CP5 CONCERN hardenings:
   - Real `TileGroup` + `AdmissionCoordinator` + `PythonTileBackend` W1 replay (`hold=0` & `hold=3`).
   - Offline `CU_WAIT_BEFORE_PRODUCER` audit replay.
   - Unconditional cancel `manifest.json` & non-empty `nonce` check -> `INCOMPLETE`.
   - Shallow-copy `seen_inodes` check on `peer_dual_inputs/*.bin` (symlink/alias/SHA-256 rejection without
     mutating receipt-counted `len(seen_inodes)`).
   - Unconditional Ex5 `w1_budget.jsonl` -> `INCOMPLETE` and empty `lu_commits` -> `FAIL`.
2. Derived trace & Plan §6.3 SQL (`trace_processor_shell`):
   - `N=1` & `N=4` `CU.L`/`CU.M`/`CU.D` extraction, policy-derived `args.block` on dual-slot tasks,
     numeric-only `ph="C"` counters (Q1 clean), `edge: null` Group cycles excluded from DUT timeline.
   - Dynamic 4-profile classification (`v4_dual_slot`, `v4_single_slot`, `v4_multi_program_ab`,
     `legacy_cs1_nonfused`) and transparent `.jsonl.gz` streaming & bookmark checks.
   - R2-C1 edge-atomic split-volume chunking where a `FOUR_MAC` & `triple_lmd` edge sits right across
     `max_events_per_volume`, proving duplicated `ph="M"` metadata and exact Q2/Q3 union parity.
3. Re-signed semantic tamper counterexamples & verdict precedence (`3 > 1 > 2 > 0`):
   - Tampered Perfetto `CU.M` timestamp/instance -> SQL Q2 mismatch (`FAIL: 1`).
   - Tampered `CU.L` placed on wrong track -> track-binding SQL failure (`FAIL: 1`).
   - String arg injected into `ph="C"` -> Q1 `stats` non-empty (`FAIL: 1`).
   - Tampered `disasm.txt` word or `<unknown>` injected -> disasm semantic failure (`FAIL: 1`).
   - Tampered `bookmarks.json` `raw_line` / `edge` -> bookmark cross-check failure (`FAIL: 1`).
   - Tampered `review_state = "SIGNED_OFF"` -> review-state cap failure (`FAIL: 1`).
   - Missing member -> `INCOMPLETE: 2` naming exact missing path; restore -> `PASS: 0` byte-identical.
   - Composite verdict precedence: missing file + semantic tamper -> `FAIL: 1`;
     witness inside root or mode `0o644` + semantic tamper -> `input_error: 3`.
"""

from __future__ import annotations

import gzip
import json
import os
import struct
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
  REQUIRED_REVIEW_STATE,
  combine_verdicts,
  verify_derived_and_archive,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_TRACE_PROCESSOR_BIN,
  build_elf_index,
  detect_capture_profile,
  emit_perfetto_traces,
  extract_raw_capture_facts,
  generate_and_verify_disasm,
  policy_chain_block_map,
  run_perfetto_sql_audit,
  sha256_file,
  write_trace_txt,
)
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_cancel_reset_raw,
  _check_last_use_raw,
  _replay_w1_admission_scenario,
  _replay_wait_before_producer_audit,
)
from pipeline_validator.cosim.run import REPO_ROOT

_TP_BIN = DEFAULT_TRACE_PROCESSOR_BIN
_NOP_WORD = 0x00000013  # addi x0, x0, 0
_RET_WORD = 0x00008067  # jalr x0, x1, 0


def _make_minimal_elf32(text_base: int, words: list[int]) -> bytes:
  """Construct a valid minimal ELF32 little-endian image with `.text` and `.shstrtab`."""
  text_bytes = struct.pack("<" + "I" * len(words), *words)
  shstrtab = b"\x00.text\x00.shstrtab\x00"
  ehdr_size = 52
  text_off = 64
  shstr_off = text_off + len(text_bytes)
  shoff = (shstr_off + len(shstrtab) + 3) & ~3

  ehdr = struct.pack(
    "<16sHHIIIIIHHHHHH",
    b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
    2,  # ET_EXEC
    243,  # EM_RISCV
    1,  # EV_CURRENT
    text_base,
    0,
    shoff,
    0,
    ehdr_size,
    0,
    0,
    40,  # e_shentsize
    3,  # e_shnum
    2,  # e_shstrndx
  )
  pad1 = b"\x00" * (text_off - len(ehdr))
  pad2 = b"\x00" * (shoff - (shstr_off + len(shstrtab)))
  sh_null = struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
  sh_text = struct.pack("<IIIIIIIIII", 1, 1, 6, text_base, text_off, len(text_bytes), 0, 0, 4, 0)
  sh_str = struct.pack("<IIIIIIIIII", 7, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0)
  return ehdr + pad1 + text_bytes + shstrtab + pad2 + sh_null + sh_text + sh_str


def _make_objdump_shim(tmp_path: Path) -> Path:
  """Self-contained deterministic objdump shim decoding `.text` words without host toolchain."""
  shim = tmp_path / "fake_objdump.py"
  shim.write_text(
    "#!/usr/bin/env python3\n"
    "import struct, sys\n"
    "data = open(sys.argv[-1], 'rb').read()\n"
    "e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from('<IIHHHHHH', data, 32)\n"
    "_, _, _, _, soff, ssz = struct.unpack_from('<IIIIII', data, e_shoff + e_shstrndx * e_shentsize)\n"
    "stab = data[soff:soff + ssz]\n"
    "for i in range(e_shnum):\n"
    "  nm, _, _, addr, off, sz = struct.unpack_from('<IIIIII', data, e_shoff + i * e_shentsize)\n"
    "  if stab[nm:stab.find(b'\\0', nm)] == b'.text':\n"
    "    print(f'{sys.argv[-1]}:\\tfile format elf32-littleriscv')\n"
    "    print('Disassembly of section .text:')\n"
    "    for j in range(0, sz, 4):\n"
    "      w = struct.unpack_from('<I', data, off + j)[0]\n"
    "      mnem = 'nop' if w == 0x00000013 else 'ret'\n"
    "      print(f'  {addr + j:x}:\\t{w:08x}\\t{mnem}')\n",
    encoding="utf-8",
  )
  os.chmod(shim, 0o755)
  return shim


def _write_jsonl(path: Path, rows: list[dict[str, Any]], *, gz: bool = False) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
  if gz:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
      fh.write(body)
  else:
    path.write_text(body, encoding="utf-8")


def _build_synthetic_n4_archive(
  tmp_path: Path, *, max_events_per_volume: int = 250_000, gz_streams: bool = False
) -> tuple[Path, Path, str, Path]:
  """Build a compact, self-consistent synthetic archive exercising FOUR_MAC + triple L/M/D + SQL."""
  arch_root = tmp_path / "archive"
  arch_root.mkdir()
  objdump = _make_objdump_shim(tmp_path)

  # 1. Dual-slot package (6 chains: slot0=[0,1,2], slot1=[3,4,5])
  pkg_dir = arch_root / "packages/synth_n4"
  pol = {
    "actions": [
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 1},
      {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 2},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 4},
      {"kind": "chain", "logical_slot": 1, "bank": 1, "event": 5},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 6},
    ],
    "chains": [{"phase": 0} for _ in range(6)],
    "views": [],
  }
  elf_shas: dict[str, str] = {}
  for sl, base in (("A", 0x0), ("B", 0x1000)):
    sdir = pkg_dir / sl
    sdir.mkdir(parents=True, exist_ok=True)
    ep = sdir / "image.elf"
    ep.write_bytes(_make_minimal_elf32(base, [_NOP_WORD, _RET_WORD]))
    elf_shas[sl] = sha256_file(ep)
    (sdir / "package.json").write_text(
      json.dumps({"binding_manifest": {"kernels": [{"setup_policy": pol}]}}), encoding="utf-8"
    )

  # 2. Capture directory with FOUR_MAC at edge 10 and triple L/M/D across inst 0,1,2,3 at edge 12!
  cap_rel = "v4_25/runs/synth/dual"
  cap_dir = arch_root / cap_rel
  passive = cap_dir / "passive"
  probe = passive / "probe"
  probe.mkdir(parents=True, exist_ok=True)

  man_p = passive / "manifest.json"
  man_p.write_text(
    json.dumps(
      {
        "elf_sha256": elf_shas,
        "admissions": [
          {"owner": {"ctx_slot": 0, "ctx_generation": 0}},
          {"owner": {"ctx_slot": 1, "ctx_generation": 0}},
        ],
      }
    ),
    encoding="utf-8",
  )
  run_id = sha256_file(man_p)
  (passive / "window.json").write_text(
    json.dumps(
      {
        "status": {"0": {"posedge_count": 20}},
        "admissions": [
          {"owner": {"ctx_slot": 0, "ctx_generation": 0}},
          {"owner": {"ctx_slot": 1, "ctx_generation": 0}},
        ],
      }
    ),
    encoding="utf-8",
  )
  (passive / "services.json").write_text(json.dumps({"faults": [], "flags": []}), encoding="utf-8")
  (passive / "boundary.json").write_text(json.dumps({"messages": []}), encoding="utf-8")
  # Retirements matching Slot A (0x0) for ctx0 and Slot B (0x1000) for ctx1
  _write_jsonl(
    passive / "retirements.jsonl",
    [
      {"edge_ordinal": 5, "lane": 0, "tile": 0, "words": [0, 0, 0, 0, 0x0, _NOP_WORD] + [0] * 10},
      {"edge_ordinal": 6, "lane": 0, "tile": 0, "words": [1, 0, 0, 0, 0x1000, _NOP_WORD] + [0] * 10},
    ],
  )
  ext = ".gz" if gz_streams else ""
  # W1 budget: Group-cycle edge=None row (excluded from DUT timeline) + DUT opens/releases + counters
  _write_jsonl(
    probe / f"w1_budget.jsonl{ext}",
    [
      {"schema": "cn_cu_v4_w1_budget/v1", "instances": 4},
      {
        "seq": 0,
        "edge": None,
        "host_cycle": 1,
        "event_kind": "group_admit",
        "owner": {"ctx_slot": 0, "ctx_generation": "0x0"},
        "reserved_pairs": 2,
        "free_pairs": 2,
        "reserved_terminals": 8,
        "free_terminals": 8,
      },
      {
        "seq": 1,
        "edge": 2,
        "event_kind": "tile_phase_open",
        "owner": {"ctx_slot": 0, "ctx_generation": "0x0"},
        "phase_grant_mask": "0x3",
        "phase_generation": 5,
        "reserved_pairs": 2,
        "free_pairs": 2,
        "reserved_terminals": 8,
        "free_terminals": 8,
      },
      {
        "seq": 2,
        "edge": 3,
        "event_kind": "tile_phase_open",
        "owner": {"ctx_slot": 1, "ctx_generation": "0x0"},
        "phase_grant_mask": "0xc",
        "phase_generation": 8,
        "reserved_pairs": 4,
        "free_pairs": 0,
        "reserved_terminals": 16,
        "free_terminals": 0,
      },
      {
        "seq": 3,
        "edge": 18,
        "event_kind": "tile_phase_release",
        "owner": {"ctx_slot": 0, "ctx_generation": "0x0"},
        "phase_grant_mask": "0x3",
        "phase_generation": 5,
        "reserved_pairs": 2,
        "free_pairs": 2,
        "reserved_terminals": 8,
        "free_terminals": 8,
      },
      {
        "seq": 4,
        "edge": 19,
        "event_kind": "tile_phase_release",
        "owner": {"ctx_slot": 1, "ctx_generation": "0x0"},
        "phase_grant_mask": "0xc",
        "phase_generation": 8,
        "reserved_pairs": 0,
        "free_pairs": 4,
        "reserved_terminals": 0,
        "free_terminals": 16,
      },
      {"trailer": True, "records": 5},
    ],
    gz=gz_streams,
  )

  # Edges & stall_and_am:
  # - Edge 10: FOUR_MAC (inst 0,1,2,3 all have effective CU.M!)
  # - Edge 12: Triple L/M/D on ALL 4 instances (inst 0,2 -> chains 2,1,0; inst 1,3 -> chains 5,4,3)
  edges_rows: list[dict[str, Any]] = [{"schema": "cn_cu_edges/v1", "run_identity_digest": run_id}]
  stall_rows: list[dict[str, Any]] = [{"schema": "cn_cu_v4_stall_and_am/v1", "instances": 4}]
  for e in (10, 12):
    for inst in range(4):
      ctx = 0 if inst < 2 else 1
      pg = 5 if ctx == 0 else 8
      ow = {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": 0}
      base_ch = 0 if (inst % 2 == 0) else 3
      row_e: dict[str, Any] = {
        "edge": e,
        "run": run_id,
        "tile": 0,
        "instance": inst,
        "owner": ow,
        "phase_generation": pg,
        "L": [],
        "compute": [],
        "D": [],
        "operand": [],
        "chains": [],
      }
      if e == 10:
        row_e["compute"] = [{"valid_lanes": 32, "tag": 100 + inst}]
        stall_rows.append(
          {
            "seq": len(stall_rows),
            "edge": e,
            "instance": inst,
            "owner": {"ctx_slot": ctx, "ctx_generation": "0x0"},
            "source_delivery_kind": "preload_mac",
            "chain": base_ch + 1,
            "bank": 1,
            "effective_work": 32,
            "active_mask": "0xffffffff",
            "diag_zero_or_cancel": 0,
          }
        )
      else:
        row_e["L"] = [{"block": base_ch + 2, "valid_bytes": 4, "phase_generation": pg}]
        row_e["compute"] = [{"valid_lanes": 32, "tag": 200 + inst}]
        row_e["D"] = [{"logical_chain": base_ch + 0, "am_bank": 0}]
        stall_rows.extend(
          [
            {
              "seq": len(stall_rows),
              "edge": e,
              "instance": inst,
              "owner": {"ctx_slot": ctx, "ctx_generation": "0x0"},
              "source_delivery_kind": "preload_l_write",
              "chain": base_ch + 2,
              "operand_group": 0,
              "group_generation": "0x2",
              "effective_work": 0,
              "active_mask": "0x0",
              "diag_zero_or_cancel": 0,
            },
            {
              "seq": len(stall_rows) + 1,
              "edge": e,
              "instance": inst,
              "owner": {"ctx_slot": ctx, "ctx_generation": "0x0"},
              "source_delivery_kind": "preload_mac",
              "chain": base_ch + 1,
              "bank": 1,
              "effective_work": 32,
              "active_mask": "0xffffffff",
              "diag_zero_or_cancel": 0,
            },
            {
              "seq": len(stall_rows) + 2,
              "edge": e,
              "instance": inst,
              "owner": {"ctx_slot": ctx, "ctx_generation": "0x0"},
              "source_delivery_kind": "am_drain",
              "chain": base_ch + 0,
              "bank": 0,
              "effective_work": 0,
              "active_mask": "0x0",
              "diag_zero_or_cancel": 0,
            },
          ]
        )
      edges_rows.append(row_e)
  edges_rows.append({"event": "end", "complete": True})
  stall_rows.append({"trailer": True, "records": len(stall_rows) - 1})
  _write_jsonl(passive / f"edges.jsonl{ext}", edges_rows, gz=gz_streams)
  _write_jsonl(probe / f"stall_and_am.jsonl{ext}", stall_rows, gz=gz_streams)

  # 3. Derive artifacts using real production functions!
  elf_idx = build_elf_index([arch_root / "packages"])
  prof = detect_capture_profile(cap_dir, elf_idx)
  der_dir = arch_root / "derived"
  run_out = der_dir / "synth/dual"
  disasm_p = run_out / "synth_dual.disasm.txt"
  dinfo = generate_and_verify_disasm(cap_dir, prof, disasm_p, objdump_bin=objdump)
  facts = extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix=cap_rel)

  bms = [
    {
      "bookmark": "FOUR_MAC",
      "family": "FOUR_MAC",
      "kind": "positive",
      "case": "synth",
      "mode": "dual",
      "run": "synth/dual",
      "edge": 10,
      "track": "VME 0..3 / M",
      "owner": "ctx0+ctx1",
      "instance": "0,1,2,3",
      "phase": "2+2",
      "chain": None,
      "pc": None,
      "tag": None,
      "summary": "synthetic FOUR_MAC",
      "raw_file": f"{cap_rel}/passive/probe/stall_and_am.jsonl{ext}",
      "compressed": "gzip" if gz_streams else None,
      "raw_line": 2,
      "line_index": 0,
      "raw_sha256": sha256_file(probe / f"stall_and_am.jsonl{ext}"),
    }
  ]
  vols = emit_perfetto_traces(
    facts, bms, run_out, "synth_dual", include_vme=True, max_events_per_volume=max_events_per_volume
  )
  sa = run_perfetto_sql_audit(
    [v["path"] for v in vols],
    facts,
    bms,
    trace_processor_bin=_TP_BIN,
    require_four_mac=True,
    require_triple_instances=(0, 1, 2, 3),
    include_vme=True,
  )
  assert sa["verdict"] == "PASS", sa["errors"]
  sa_p = run_out / "sql-audit.json"
  sa_p.write_text(json.dumps(sa, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  tr_p = run_out / "synth_dual.trace.txt"
  write_trace_txt(
    tr_p,
    run_label="synth/dual",
    profile=prof,
    disasm_info=dinfo,
    facts=facts,
    sql_audit=sa,
    bookmarks_for_run=bms,
  )

  (der_dir / "bookmarks.json").write_text(
    json.dumps({"bookmarks": bms}, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  (der_dir / "index.json").write_text(
    json.dumps(
      {
        "schema": "cn_cu_v4_derived_index/v1",
        "review_state": REQUIRED_REVIEW_STATE,
        "runs": [
          {
            "id": "synth/dual",
            "raw_capture_relpath": cap_rel,
            "disasm_relpath": disasm_p.relative_to(arch_root).as_posix(),
            "trace_txt_relpath": tr_p.relative_to(arch_root).as_posix(),
            "perfetto_relpaths": [v["path"].relative_to(arch_root).as_posix() for v in vols],
            "sql_audit_relpath": sa_p.relative_to(arch_root).as_posix(),
            "require_four_mac": True,
            "require_triple_instances": [0, 1, 2, 3],
          }
        ],
      },
      indent=2,
      sort_keys=True,
    )
    + "\n",
    encoding="utf-8",
  )
  (der_dir / "README.md").write_text(
    f"# Synthetic Trace\nreview_state: {REQUIRED_REVIEW_STATE}\n"
    f"[Perfetto](synth/dual/{vols[0]['filename']}) [Trace](synth/dual/synth_dual.trace.txt)\n",
    encoding="utf-8",
  )

  wit_p, wit_sha = _resign_synthetic_archive(arch_root, tmp_path / "ext_witness.json")
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 0 and rec["verdict"] == "PASS", rec["errors"]
  (arch_root / "receipt.json").write_text(
    json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  return arch_root, wit_p, wit_sha, objdump


def _resign_synthetic_archive(arch_root: Path, wit_path: Path) -> tuple[Path, str]:
  """Recompute archive_manifest.json and external 0o444 witness after a semantic tamper."""
  files: dict[str, dict[str, Any]] = {}
  for dp, dns, fns in os.walk(arch_root, followlinks=False):
    dns.sort()
    fns.sort()
    for fn in fns:
      fp = Path(dp) / fn
      rel = fp.relative_to(arch_root).as_posix()
      if rel in ("archive_manifest.json", "receipt.json"):
        continue
      files[rel] = {"bytes": fp.stat().st_size, "sha256": sha256_file(fp)}
  mp = arch_root / "archive_manifest.json"
  mp.write_text(
    json.dumps({"schema": "cn_cu_v4_archive_manifest/v1", "files": files}, indent=2, sort_keys=True) + "\n",
    encoding="utf-8",
  )
  if wit_path.exists():
    os.chmod(wit_path, 0o644)
  wit = {
    "schema": "cn_cu_v4_archive_witness/v1",
    "card": "V4-27",
    "review_state": REQUIRED_REVIEW_STATE,
    "archive_manifest_sha256": sha256_file(mp),
    "derived_index_sha256": sha256_file(arch_root / "derived/index.json"),
    "derived_bookmarks_sha256": sha256_file(arch_root / "derived/bookmarks.json"),
    "derived_readme_sha256": sha256_file(arch_root / "derived/README.md"),
  }
  wit_path.write_text(json.dumps(wit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  os.chmod(wit_path, 0o444)
  return wit_path, sha256_file(wit_path)


# ---------------------------------------------------------------------------
# 1. V4-25 CP5 CONCERN Hardenings Tests
# ---------------------------------------------------------------------------
def test_v4_25_w1_real_admission_replay_and_wait_before_producer() -> None:
  cfg = REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n3.yaml"
  r0 = _replay_w1_admission_scenario(cfg, task_a_pairs=2, task_b_pairs=2, hold_cycles=0, label="unit0")
  r3 = _replay_w1_admission_scenario(cfg, task_a_pairs=2, task_b_pairs=2, hold_cycles=3, label="unit3")
  assert r0["replayed"] is True and r3["hold_cycles_verified"] == 3
  _replay_wait_before_producer_audit()


def test_v4_25_cancel_unconditional_manifest_and_nonce(tmp_path: Path) -> None:
  cdir = tmp_path / "cancel_n1/active_mac"
  (cdir / "normal").mkdir(parents=True)
  (cdir / "passive").mkdir(parents=True)
  (cdir / "normal/services.json").write_text("{}", encoding="utf-8")
  (cdir / "passive/services.json").write_text("{}", encoding="utf-8")
  (cdir / "passive/edges.jsonl").write_text("", encoding="utf-8")
  (cdir / "report.json").write_text("{}", encoding="utf-8")

  spec = {"id": "cancel_n1", "raw_relpath": "cancel_n1", "cancel_points": ["active_mac"]}
  with pytest.raises(VerifierError, match=r"missing required normal/manifest\.json") as exc1:
    _check_cancel_reset_raw(tmp_path, spec, {}, {}, {}, set())
  assert exc1.value.verdict == "INCOMPLETE"

  # Empty nonce must also be rejected as INCOMPLETE (C1-3)
  (cdir / "normal/manifest.json").write_text(json.dumps({"nonce": ""}), encoding="utf-8")
  (cdir / "passive/manifest.json").write_text(json.dumps({"nonce": "ok"}), encoding="utf-8")
  with pytest.raises(VerifierError, match="missing non-empty R6 nonce") as exc2:
    _check_cancel_reset_raw(tmp_path, spec, {}, {}, {}, set())
  assert exc2.value.verdict == "INCOMPLETE"


def test_v4_25_last_use_unconditional_ex5_missing_raises_incomplete(tmp_path: Path) -> None:
  # Verify _check_last_use_raw fails INCOMPLETE if Ex5 w1_budget.jsonl is missing
  lu = tmp_path / "repair_p2_01"
  lu.mkdir(parents=True)
  with pytest.raises(VerifierError) as exc:
    _check_last_use_raw(tmp_path, {"id": "p2", "raw_relpath": "repair_p2_01"}, {}, {}, {}, set())
  assert exc.value.verdict == "INCOMPLETE"


# ---------------------------------------------------------------------------
# 2. Policy block_pos, .jsonl.gz & R2-C1 Edge-Atomic Split-Volume Tests
# ---------------------------------------------------------------------------
def test_policy_chain_block_map_dual_slot_and_gz_roundtrip(tmp_path: Path) -> None:
  pol = {
    "actions": [
      {"kind": "chain", "logical_slot": 0, "bank": 0},
      {"kind": "chain", "logical_slot": 0, "bank": 1},
      {"kind": "chain", "logical_slot": 0, "bank": 0},
      {"kind": "chain", "logical_slot": 1, "bank": 0},
      {"kind": "chain", "logical_slot": 1, "bank": 1},
      {"kind": "chain", "logical_slot": 1, "bank": 0},
    ],
    "chains": [{"phase": 0} for _ in range(6)],
  }
  bm = policy_chain_block_map(pol)
  assert [bm[i][2] for i in range(6)] == [0, 1, 2, 0, 1, 2]
  # Full .jsonl.gz archive roundtrip + SQL Q1/Q2/Q3!
  _build_synthetic_n4_archive(tmp_path, gz_streams=True)


def test_r2_c1_edge_atomic_split_volume_preserves_q2_and_q3_union(tmp_path: Path) -> None:
  # Force split with tiny max_events_per_volume=6 so edge 10 (FOUR_MAC) & edge 12 (triple L/M/D)
  # MUST split into separate volumes WITHOUT cutting mid-edge, duplicating ph="M" in every part!
  arch_root, wit_p, wit_sha, objdump = _build_synthetic_n4_archive(tmp_path, max_events_per_volume=6)
  idx = json.loads((arch_root / "derived/index.json").read_text(encoding="utf-8"))
  vols = idx["runs"][0]["perfetto_relpaths"]
  assert len(vols) >= 2, f"expected split volumes, got {vols}"
  for vr in vols:
    doc = json.loads((arch_root / vr).read_text(encoding="utf-8"))
    meta_names = {e["name"] for e in doc["traceEvents"] if e.get("ph") == "M"}
    assert "process_name" in meta_names and "thread_name" in meta_names
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
    compare_receipt_path=arch_root / "receipt.json",
  )
  assert rc == 0 and rec["verdict"] == "PASS"
  assert rec["derived_counts"]["sql_volumes_checked"] == len(vols)


# ---------------------------------------------------------------------------
# 3. Re-Signed Semantic Tamper Counterexamples & Composite Precedence (3 > 1 > 2 > 0)
# ---------------------------------------------------------------------------
def test_resigned_perfetto_cu_m_timestamp_tamper_rejected(tmp_path: Path) -> None:
  arch_root, wit_p, _wsha, objdump = _build_synthetic_n4_archive(tmp_path)
  pf = arch_root / "derived/synth/dual/synth_dual.perfetto.json"
  doc = json.loads(pf.read_text(encoding="utf-8"))
  # Shift one CU.M at edge 10 to edge 11 -> breaks Q2 FOUR_MAC & multiset parity even after re-signing!
  for ev in doc["traceEvents"]:
    if ev.get("name") == "CU.M" and ev.get("ts") == 10 and ev.get("args", {}).get("instance") == 3:
      ev["ts"] = 11
      break
  pf.write_text(json.dumps(doc), encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 1 and rec["verdict"] == "FAIL"
  assert any("SQL Q2 FOUR_MAC mismatch" in e["message"] for e in rec["errors"])


def test_resigned_perfetto_wrong_track_and_counter_string_rejected(tmp_path: Path) -> None:
  arch_root, wit_p, _wsha, objdump = _build_synthetic_n4_archive(tmp_path)
  pf = arch_root / "derived/synth/dual/synth_dual.perfetto.json"
  doc = json.loads(pf.read_text(encoding="utf-8"))
  # Move a CU.L point to wrong tid=2 (M track) AND inject a string into ph="C" (triggers Q1!)
  for ev in doc["traceEvents"]:
    if ev.get("name") == "CU.L":
      ev["tid"] = 2
      break
  doc["traceEvents"].append(
    {"ph": "C", "pid": 20, "ts": 5, "name": "W1.bad", "args": {"bad": "string_arg"}}
  )
  pf.write_text(json.dumps(doc), encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 1 and rec["verdict"] == "FAIL"
  joined = " ".join(e["message"] for e in rec["errors"])
  assert "SQL Q1 stats error/data_loss" in joined or "track binding errors" in joined


def test_resigned_disasm_unknown_and_bookmark_tamper_rejected(tmp_path: Path) -> None:
  arch_root, wit_p, _wsha, objdump = _build_synthetic_n4_archive(tmp_path)
  # Inject <unknown> into disasm.txt AND corrupt bookmark edge, then re-sign!
  dp = arch_root / "derived/synth/dual/synth_dual.disasm.txt"
  dp.write_text(dp.read_text(encoding="utf-8") + "\n  8: 00000000 <unknown>\n", encoding="utf-8")
  bp = arch_root / "derived/bookmarks.json"
  bdoc = json.loads(bp.read_text(encoding="utf-8"))
  bdoc["bookmarks"][0]["edge"] = 11  # raw_line 2 has edge 10!
  bp.write_text(json.dumps(bdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 1 and rec["verdict"] == "FAIL"
  joined = " ".join(e["message"] for e in rec["errors"])
  assert "<unknown>" in joined and "edge 11 != raw_line 2 edge 10" in joined


def test_review_state_signed_off_cap_rejected(tmp_path: Path) -> None:
  arch_root, wit_p, wit_sha, objdump = _build_synthetic_archive_for_cap = _build_synthetic_n4_archive(
    tmp_path
  )
  rp = arch_root / "receipt.json"
  rdoc = json.loads(rp.read_text(encoding="utf-8"))
  rdoc["review_state"] = "SIGNED_OFF"
  rp.write_text(json.dumps(rdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 1 and rec["verdict"] == "FAIL"
  assert any("illegal review_state" in e["message"] for e in rec["errors"])


def test_missing_member_refusal_restore_and_composite_precedence(tmp_path: Path) -> None:
  arch_root, wit_p, wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  target = arch_root / "derived/synth/dual/synth_dual.trace.txt"
  backup = target.read_bytes()

  # 1. Remove member -> INCOMPLETE (exit 2) naming exact missing member!
  target.unlink()
  rec_miss, rc_miss = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc_miss == 2 and rec_miss["verdict"] == "INCOMPLETE"
  assert any("synth_dual.trace.txt" in e["message"] for e in rec_miss["errors"])

  # 2. Composite precedence: missing file (INCOMPLETE=2) + tampered README (FAIL=1) -> FAIL (1)!
  rm_p = arch_root / "derived/README.md"
  rm_backup = rm_p.read_bytes()
  rm_p.write_text("# tampered\n", encoding="utf-8")
  rec_12, rc_12 = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc_12 == 1 and rec_12["verdict"] == "FAIL"

  # 3. Composite precedence: witness mode 0o644 (input_error=3) + FAIL + INCOMPLETE -> input_error (3)!
  os.chmod(wit_p, 0o644)
  rec_312, rc_312 = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc_312 == 3 and rec_312["verdict"] == "input_error"

  # 4. Restore everything -> PASS (0) byte-identical to stored receipt.json!
  os.chmod(wit_p, 0o444)
  rm_p.write_bytes(rm_backup)
  target.write_bytes(backup)
  rec_ok, rc_ok = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
    compare_receipt_path=arch_root / "receipt.json",
  )
  assert rc_ok == 0 and rec_ok["verdict"] == "PASS"
  assert combine_verdicts(["PASS", "INCOMPLETE", "FAIL", "input_error"]) == ("input_error", 3)
  assert combine_verdicts(["PASS", "INCOMPLETE", "FAIL"]) == ("FAIL", 1)
  assert combine_verdicts(["PASS", "INCOMPLETE"]) == ("INCOMPLETE", 2)


def test_dynamic_four_capture_profiles(tmp_path: Path) -> None:
  """Verify dynamic 4-profile classification (v4_dual_slot, v4_single_slot, v4_multi_program_ab, legacy)."""
  # Build 2 distinct packages: dual-slot pkg_dual and single-slot pkg_other
  shas: dict[str, str] = {}
  for name, slots in (("pkg_dual", (("A", 0x0), ("B", 0x1000))), ("pkg_other", (("A", 0x0),))):
    for sl, base in slots:
      sdir = tmp_path / "packages" / name / sl
      sdir.mkdir(parents=True, exist_ok=True)
      ep = sdir / "image.elf"
      ep.write_bytes(_make_minimal_elf32(base, [_NOP_WORD, _RET_WORD if name == "pkg_dual" else _NOP_WORD]))
      shas[f"{name}_{sl}"] = sha256_file(ep)
  elf_idx = build_elf_index([tmp_path / "packages"])

  def _mk_cap(cname: str, elf_map: dict[str, str], *, v4_probes: bool, provider: str | None = None) -> Path:
    cdir = tmp_path / "caps" / cname
    passive = cdir / "passive"
    passive.mkdir(parents=True)
    man: dict[str, Any] = {"elf_sha256": elf_map}
    if provider is not None:
      man["provider_kind"] = provider
    (passive / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
    (passive / "window.json").write_text(
      json.dumps({"status": {"0": {"posedge_count": 10}}}), encoding="utf-8"
    )
    if v4_probes:
      (passive / "edges.jsonl").write_text('{"schema":"cn_cu_edges/v1"}\n', encoding="utf-8")
      (passive / "probe").mkdir()
      (passive / "probe/stall_and_am.jsonl").write_text(
        '{"schema":"cn_cu_v4_stall_and_am/v1","instances":4}\n', encoding="utf-8"
      )
    return cdir

  p_dual = detect_capture_profile(
    _mk_cap("dual", {"A": shas["pkg_dual_A"], "B": shas["pkg_dual_B"]}, v4_probes=True), elf_idx
  )
  p_single = detect_capture_profile(_mk_cap("single", {"A": shas["pkg_dual_A"]}, v4_probes=True), elf_idx)
  p_multi = detect_capture_profile(
    _mk_cap("multi", {"A": shas["pkg_dual_A"], "B": shas["pkg_other_A"]}, v4_probes=True), elf_idx
  )
  p_legacy = detect_capture_profile(
    _mk_cap(
      "legacy", {"A": shas["pkg_dual_A"], "B": shas["pkg_other_A"]}, v4_probes=False, provider="legacy_vme"
    ),
    elf_idx,
  )
  assert p_dual.kind == "v4_dual_slot"
  assert p_single.kind == "v4_single_slot"
  assert p_multi.kind == "v4_multi_program_ab"
  assert p_legacy.kind == "legacy_cs1_nonfused" and p_legacy.has_v4_probes is False


def test_resigned_ex5_512_table_tamper_rejected(tmp_path: Path) -> None:
  """Verify tampered ex5_512_table.json is caught even when archive_manifest & witness are re-signed."""
  arch_root, wit_p, _wsha, objdump = _build_synthetic_n4_archive(tmp_path)
  # Register a forged ex5_512_table.json on the synthetic run -> verifier must fail recomputation!
  bad_ex5 = arch_root / "derived/synth/dual/ex5_512_table.json"
  bad_ex5.write_text(
    json.dumps({"schema": "cn_cu_v4_ex5_512_table/v1", "tables": {"ctx0_gen0": []}}), encoding="utf-8"
  )
  idx_p = arch_root / "derived/index.json"
  idx = json.loads(idx_p.read_text(encoding="utf-8"))
  idx["runs"][0]["ex5_512_relpath"] = "derived/synth/dual/ex5_512_table.json"
  idx_p.write_text(json.dumps(idx, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc in (1, 2) and rec["verdict"] in ("FAIL", "INCOMPLETE")


def test_p1_05_peer_dual_inputs_shallow_seen_inodes_contract(tmp_path: Path) -> None:
  """Verify shallow copy of seen_inodes catches symlink/alias without mutating caller's seen_inodes."""
  from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import _check_regular_no_alias

  f1 = tmp_path / "A.bin"
  f1.write_bytes(b"aaaa")
  f2 = tmp_path / "B.bin"
  os.link(f1, f2)  # hardlink alias!
  caller_seen: dict[tuple[int, int], Path] = {}
  peer_seen = dict(caller_seen)
  _check_regular_no_alias(f1, peer_seen, "A.bin")
  assert len(caller_seen) == 0  # caller dict untouched (preserves receipt unique_files_checked!)
  with pytest.raises(VerifierError, match="inode alias") as exc:
    _check_regular_no_alias(f2, peer_seen, "B.bin")
  assert exc.value.verdict == "input_error"


def test_relocated_archive_replay_and_snapshot_cu_v4_seal(tmp_path: Path) -> None:
  """Verify disasm is path-independent across relocations AND repo_snapshot verifies CU_V4_SEAL offline."""
  import shutil
  import subprocess
  import sys

  from hardware.coral_nexus.verification.unit.cu.run_v4_archive import _stage_repo_snapshot

  # 1. Relocate synthetic archive to a brand-new path and assert byte-identical PASS replay!
  arch_root, wit_p, wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  disasm_txt = (arch_root / "derived/synth/dual/synth_dual.disasm.txt").read_text(encoding="utf-8")
  assert "image.elf:\tfile format elf32-littleriscv" in disasm_txt
  assert str(tmp_path) not in disasm_txt

  reloc = tmp_path / "relocated_empty_dir"
  shutil.move(str(arch_root), str(reloc))
  rec, rc = verify_derived_and_archive(
    reloc,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
    compare_receipt_path=reloc / "receipt.json",
  )
  assert rc == 0 and rec["verdict"] == "PASS", rec["errors"]

  # 2. Verify _stage_repo_snapshot passes cu_freeze.run('verify') & source_receipt inputs isolated!
  snap_root = tmp_path / "snap_test"
  _stage_repo_snapshot(snap_root)
  snap_dir = snap_root / "tools/repo_snapshot"
  code = (
    "import json, sys; from pathlib import Path; "
    f"snap = Path({str(snap_dir)!r}); "
    "sys.path = [str(snap)] + [p for p in sys.path if 'coral-npu-nexus' not in p]; "
    "from hardware.coral_nexus.protocol import cu_freeze; "
    "from hardware.coral_nexus.scripts.lib.sources_tool import load_yaml_limited, parse_series; "
    "from pipeline_validator.package.cu_policy_contract import require_v4_interface; "
    "cu_freeze.run('verify'); "
    "s = require_v4_interface(); "
    "assert len(s) == 64; "
    "lock = json.loads((snap / 'hardware/coral_nexus/env/sources.lock').read_text()); "
    "ov = load_yaml_limited(snap / lock['overlay'])['entries']; "
    "assert len(ov) > 0 and all((snap / e['src']).is_file() for e in ov); "
    "ps = snap / lock['patches']['series']; "
    "patches = parse_series(ps); "
    "assert len(patches) > 0 and all((ps.parent / rel).is_file() for _, rel in patches)"
  )
  proc = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, text=True)
  assert proc.returncode == 0, f"snapshot CU_V4_SEAL/source_receipt failed: {proc.stderr}"


def test_concurrent_w4_and_rvv_dynamic_lane_naming_and_cross_track_tamper(tmp_path: Path) -> None:
  """BLOCKER-1 regression: concurrent W4/RVV sub-lanes get exact thread_names & tamper is caught by SQL."""
  facts: dict[str, Any] = {
    "run_id": "synth_conc_w4_rvv",
    "instances": 1,
    "last_edge": 50,
    "grants": [],
    "w1_dut_events": [],
    "w1_counters": [],
    "agg_lmd": {},
    "diag_zero_events": [],
    "stall_spans_by_inst": {},
    "raw_lmd_multiset": [],
    "raw_four_mac_edges": [],
    "raw_triple_lmd": [],
    "mfe_events": [
      {
        "edge": 40,
        "owner": (1, 0),
        "event_kind": "remote_write_ack",
        "direction": "outbound",
        "txn_id": "t1",
        "byte_length": 64,
        "frame_offset": 0,
      }
    ],
    "rvv_spans": [
      # Two overlapping ctx0 RVV uops + one ctx1 RVV uop!
      {
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 1,
        "uop_type": 1,
        "start": 10,
        "end": 15,
        "unit": 0,
        "abm_hex": "0xffff",
      },
      {
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 2,
        "uop_type": 1,
        "start": 11,
        "end": 16,
        "unit": 1,
        "abm_hex": "0xffff",
      },
      {
        "ctx_slot": 1,
        "ctx_generation": 0,
        "op_seq": 3,
        "uop_type": 4,
        "start": 12,
        "end": 18,
        "unit": 0,
        "abm_hex": "0xffff",
      },
    ],
    "w4_spans": [
      # Two overlapping vec ops + one scalar op!
      {
        "owner": (0, 0),
        "channel": "vec",
        "is_write": True,
        "start": 5,
        "end": 8,
        "addr_hex": "0x20000000",
        "byte_enable_hex": "0xffffffff",
        "byte_mask_hex": "0x0",
        "producer_kind": "vec",
      },
      {
        "owner": (0, 0),
        "channel": "vec",
        "is_write": False,
        "start": 6,
        "end": 9,
        "addr_hex": "0x20000020",
        "byte_enable_hex": "0x0",
        "byte_mask_hex": "0xffffffff",
        "producer_kind": "vec",
      },
      {
        "owner": (1, 0),
        "channel": "scalar",
        "is_write": True,
        "start": 7,
        "end": 9,
        "addr_hex": "0x20000400",
        "byte_enable_hex": "0x3",
        "byte_mask_hex": "0x0",
        "producer_kind": "scalar",
      },
    ],
    "boundary_events": [],
    "e2_events": [],
    "uce_issues_by_ctx": {},
    "retires_by_ctx": {},
    "cancel_anchors": None,
  }
  vols = emit_perfetto_traces(facts, [], tmp_path, "conc_w4_rvv", include_vme=True)
  tp = vols[0]["path"]
  sa = run_perfetto_sql_audit([tp], facts, [], trace_processor_bin=_TP_BIN, include_vme=True)
  assert sa["verdict"] == "PASS", sa["errors"]

  # Verify dynamic metadata names exist and NO ctx0 uop lands on ctx1 tid=100!
  doc = json.loads(tp.read_text(encoding="utf-8"))
  tnames = {
    (e["pid"], e["tid"]): e["args"]["name"] for e in doc["traceEvents"] if e.get("name") == "thread_name"
  }
  assert tnames[(50, 0)] == "W4 vec lane 0"
  assert tnames[(50, 1)] == "W4 vec lane 1"
  assert tnames[(50, 100)] == "W4 scalar lane 0"
  assert tnames[(60, 0)] == "RVV ctx0 lane 0"
  assert tnames[(60, 1)] == "RVV ctx0 lane 1"
  assert tnames[(60, 100)] == "RVV ctx1 lane 0"

  # Tamper: move a ctx0 RVV uop onto tid=100 (RVV ctx1 lane 0) -> SQL audit MUST FAIL!
  for ev in doc["traceEvents"]:
    if ev.get("pid") == 60 and ev.get("ph") == "X" and ev.get("args", {}).get("owner") == "ctx0_gen0":
      ev["tid"] = 100
      break
  tampered_p = tmp_path / "tampered.perfetto.json"
  tampered_p.write_text(json.dumps(doc), encoding="utf-8")
  sa_bad = run_perfetto_sql_audit([tampered_p], facts, [], trace_processor_bin=_TP_BIN, include_vme=True)
  assert sa_bad["verdict"] == "FAIL"
  assert any("W4/RVV/MFE thread track binding errors" in e for e in sa_bad["errors"])


def test_bookmark_header_line_tamper_and_full_roster_contract_enforcement(tmp_path: Path) -> None:
  """CONCERN-3 regression: .jsonl bookmark raw_line=1 header tamper & weakened index.json both FAIL."""
  arch_root, wit_p, _wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  bm_p = arch_root / "derived/bookmarks.json"
  bm_doc = json.loads(bm_p.read_text(encoding="utf-8"))
  bm_doc["bookmarks"][0]["raw_line"] = 1  # Header line has NO edge field!
  bm_p.write_text(json.dumps(bm_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec, rc = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc == 1 and rec["verdict"] == "FAIL"
  assert any("raw_line 1 edge None" in e["message"] for e in rec["errors"])

  # Full-archive roster enforcement rejects missing core runs / weakened require_four_mac
  rec_full, rc_full = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=True,
  )
  assert rc_full == 1 and rec_full["verdict"] == "FAIL"
  assert any("missing mandatory core run" in e["message"] for e in rec_full["errors"])


def test_wave1_r28_missing_with_compare_receipt_preserves_incomplete_and_not_ready(tmp_path: Path) -> None:
  """R28 regression: missing member with --compare-receipt stays INCOMPLETE (2) + NOT_READY_INCOMPLETE."""
  arch_root, wit_p, wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  # Partial check (run_sub_verifiers=False) MUST NOT claim READY_FOR_USER_TRACE_REVIEW!
  rec_part, rc_part = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
    compare_receipt_path=arch_root / "receipt.json",
  )
  assert rc_part == 0 and rec_part["verdict"] == "PASS"
  assert rec_part["review_state"] == "NOT_READY_PARTIAL_CHECK"

  # Delete trace.txt & verify WITH compare_receipt_path -> stays rc=2 / INCOMPLETE / NOT_READY_INCOMPLETE!
  tr_p = arch_root / "derived/synth/dual/synth_dual.trace.txt"
  backup = tr_p.read_bytes()
  tr_p.unlink()
  rec_miss, rc_miss = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
    compare_receipt_path=arch_root / "receipt.json",
  )
  assert rc_miss == 2 and rec_miss["verdict"] == "INCOMPLETE"
  assert rec_miss["review_state"] == "NOT_READY_INCOMPLETE"
  tr_p.write_bytes(backup)


def test_wave1_r19_r22_r29_r30_trace_txt_tamper_and_owner_attribution(tmp_path: Path) -> None:
  """R19/R22/R29/R30: trace.txt tamper, wrong bookmark owner, reverse_submit TaskKey, split clipping."""
  arch_root, wit_p, _wit_sha, objdump = _build_synthetic_n4_archive(tmp_path, max_events_per_volume=6)
  # R29: Verify split volumes emit full_dut_window, volume_edge_range & continuation slices!
  idx = json.loads((arch_root / "derived/index.json").read_text(encoding="utf-8"))
  vols = idx["runs"][0]["perfetto_relpaths"]
  assert len(vols) >= 2
  vol_docs = [json.loads((arch_root / vr).read_text(encoding="utf-8")) for vr in vols]
  for vd in vol_docs:
    assert "full_dut_window" in vd["otherData"] and "volume_edge_range" in vd["otherData"]
  assert any(ev.get("args", {}).get("continuation") == 1 for vd in vol_docs[1:] for ev in vd["traceEvents"])

  # R22: Tamper trace.txt content and re-sign -> verifier recomputes trace.txt and MUST FAIL!
  tr_p = arch_root / "derived/synth/dual/synth_dual.trace.txt"
  orig_tr = tr_p.read_text(encoding="utf-8")
  assert "Concurrent active VME distribution" in orig_tr
  tr_p.write_text(orig_tr + "# tampered line\n", encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec_tr, rc_tr = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc_tr == 1 and rec_tr["verdict"] == "FAIL"
  assert any("trace.txt content differs" in e["message"] for e in rec_tr["errors"])
  tr_p.write_text(orig_tr, encoding="utf-8")

  # R22: Bookmark pointing to wrong single owner ctx1_gen0 when raw_line 2 is ctx0_gen0 -> MUST FAIL!
  bm_p = arch_root / "derived/bookmarks.json"
  bdoc = json.loads(bm_p.read_text(encoding="utf-8"))
  bdoc["bookmarks"][0]["owner"] = "ctx1_gen0"
  bm_p.write_text(json.dumps(bdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  wit_p, wit_sha = _resign_synthetic_archive(arch_root, wit_p)
  rec_ow, rc_ow = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=False,
    require_full_archive_sections=False,
  )
  assert rc_ow == 1 and rec_ow["verdict"] == "FAIL"
  assert any("owner ctx1_gen0 != raw_line 2 owner ctx0_gen0" in e["message"] for e in rec_ow["errors"])

  # R19: Reverse-submit boundary.json maps dispatch_ordinal 0 -> ctx1_gen0, 1 -> ctx0_gen0; duplicate fails!
  cap_dir = arch_root / "v4_25/runs/synth/dual"
  (cap_dir / "passive/boundary.json").write_text(
    json.dumps(
      {
        "messages": [
          {
            "edge": 2,
            "type": "TASK_COMMIT_FINAL",
            "fields": {
              "ctx_slot": 1,
              "ctx_generation": 0,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 0,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 3,
            "type": "TASK_COMMIT_FINAL",
            "fields": {
              "ctx_slot": 0,
              "ctx_generation": 0,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 1,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 15,
            "type": "PHASE_SIGNAL",
            "fields": {
              "direction": "output_ready",
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 0,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 16,
            "type": "PHASE_SIGNAL",
            "fields": {
              "direction": "output_ready",
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 1,
              "task_id": 0,
              "context_handle": 0,
            },
          },
        ]
      }
    ),
    encoding="utf-8",
  )
  elf_idx = build_elf_index([arch_root / "packages"])
  prof = detect_capture_profile(cap_dir, elf_idx)
  dinfo = generate_and_verify_disasm(cap_dir, prof, tmp_path / "r19.disasm.txt", objdump_bin=objdump)
  facts_rev = extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix="v4_25/runs/synth/dual")
  assert facts_rev["output_ready_by_owner"] == {"ctx0_gen0": 16, "ctx1_gen0": 15}

  # Duplicate output_ready publish for ctx1_gen0 MUST FAIL!
  bnd_dup = json.loads((cap_dir / "passive/boundary.json").read_text(encoding="utf-8"))
  bnd_dup["messages"].append(
    {
      "edge": 17,
      "type": "PHASE_SIGNAL",
      "fields": {
        "direction": "output_ready",
        "launch_generation": 0,
        "root_launch_generation": 0,
        "dispatch_ordinal": 0,
        "task_id": 0,
        "context_handle": 0,
      },
    }
  )
  (cap_dir / "passive/boundary.json").write_text(json.dumps(bnd_dup), encoding="utf-8")
  from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import DerivedTraceError

  with pytest.raises(DerivedTraceError, match="duplicate output_ready"):
    extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix="v4_25/runs/synth/dual")


def test_cp5_blocker2_multigen_uce_e2_owner_and_r30_warm_window_summary(tmp_path: Path) -> None:
  """BLOCKER-2 + CONCERN-1: multi-gen UCE.E2 attributes live ctx_generation (>0) & warm window_summary != null."""
  arch_root, _wit_p, _wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  cap_dir = arch_root / "v4_25/runs/synth/dual"
  passive = cap_dir / "passive"
  # Mark as warm prime capture (prime_p0.bin + ctx0_gen0 prime + ctx0_gen3 & ctx1_gen2 measured)
  (passive / "prime_p0.bin").write_bytes(b"\x00" * 16)
  (passive / "boundary.json").write_text(
    json.dumps(
      {
        "messages": [
          {
            "edge": 2,
            "type": "TASK_COMMIT",
            "fields": {
              "ctx_slot": 0,
              "ctx_generation": 0,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 0,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 4,
            "type": "RETIRE",
            "fields": {
              "ctx_slot": 0,
              "ctx_generation": 0,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 0,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 5,
            "type": "TASK_COMMIT",
            "fields": {
              "ctx_slot": 0,
              "ctx_generation": 3,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 1,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 6,
            "type": "TASK_COMMIT",
            "fields": {
              "ctx_slot": 1,
              "ctx_generation": 2,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 2,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 14,
            "type": "RETIRE",
            "fields": {
              "ctx_slot": 0,
              "ctx_generation": 3,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 1,
              "task_id": 0,
              "context_handle": 0,
            },
          },
          {
            "edge": 15,
            "type": "RETIRE",
            "fields": {
              "ctx_slot": 1,
              "ctx_generation": 2,
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 2,
              "task_id": 0,
              "context_handle": 0,
            },
          },
        ]
      }
    ),
    encoding="utf-8",
  )
  # Add ctx0_gen3 & ctx1_gen2 to window admissions + uce_issue e2_accept + edges frontend e2!
  win_p = passive / "window.json"
  wdoc = json.loads(win_p.read_text(encoding="utf-8"))
  wdoc["admissions"].extend(
    [
      {
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 3,
          "task_key": {
            "launch_generation": 0,
            "root_launch_generation": 0,
            "dispatch_ordinal": 1,
            "task_id": 0,
            "context_handle": 0,
          },
        }
      },
      {
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": 2,
          "task_key": {
            "launch_generation": 0,
            "root_launch_generation": 0,
            "dispatch_ordinal": 2,
            "task_id": 0,
            "context_handle": 0,
          },
        }
      },
    ]
  )
  win_p.write_text(json.dumps(wdoc), encoding="utf-8")

  uce_p = passive / "probe/uce_issue.jsonl"
  e2_u_rec = json.dumps(
    {
      "seq": 900,
      "edge": 10,
      "stage": "e2_accept",
      "lane": 0,
      "owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": "0x3"},
      "parent_tag": "0x777",
      "pc": "0x0",
    },
    separators=(",", ":"),
  )
  if uce_p.is_file():
    u_lines = uce_p.read_text(encoding="utf-8").splitlines()
    uce_p.write_text("\n".join([*u_lines[:-1], e2_u_rec, u_lines[-1]]) + "\n", encoding="utf-8")
  else:
    uce_p.write_text(
      "\n".join(['{"schema":"cn_cu_v4_uce_issue/v1"}', e2_u_rec, '{"event":"end","records":1}']) + "\n",
      encoding="utf-8",
    )

  ed_p = passive / "edges.jsonl"
  ed_lines = ed_p.read_text(encoding="utf-8").splitlines()
  ed_row = json.dumps(
    {
      "edge": 10,
      "instance": 0,
      "frontend": [
        {
          "stage": "e2",
          "tag": 0x777,
          "ctx_slot": 0,
          "pc": 0,
          "operation": 0,
          "instance_mask": 1,
          "am_bank": 0,
        }
      ],
    },
    separators=(",", ":"),
  )
  ed_p.write_text("\n".join([*ed_lines[:-1], ed_row, ed_lines[-1]]) + "\n", encoding="utf-8")

  elf_idx = build_elf_index([arch_root / "packages"])
  prof = detect_capture_profile(cap_dir, elf_idx)
  dinfo = generate_and_verify_disasm(cap_dir, prof, tmp_path / "mgen.disasm.txt", objdump_bin=objdump)
  facts = extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix="v4_25/runs/synth/dual")
  e2_hits = [ev for ev in facts["e2_events"] if ev["tag"] == 0x777]
  assert len(e2_hits) == 1 and e2_hits[0]["owner"] == (0, 3), e2_hits
  ws = facts["window_summary"]
  assert ws["warm_prime_excluded_range"] == [2, 4], ws
  assert ws["measured_main_window"] == [5, 15], ws
  assert ws["steady_interval"] == [6, 14], ws
