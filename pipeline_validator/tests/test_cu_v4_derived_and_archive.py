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

import copy
import gzip
import hashlib
import json
import os
import shutil
import struct
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
  REQUIRED_REVIEW_STATE,
  combine_verdicts,
  verify_derived_and_archive,
)
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import SCHEMA as BOUNDARY_SCHEMA
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_TRACE_PROCESSOR_BIN,
  DerivedTraceError,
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
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import expected_parent_tag
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.memory_service import STATUS_OK, VIS_L2, VIS_NONE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH
from pipeline_validator.cosim.run import REPO_ROOT

_TP_BIN = DEFAULT_TRACE_PROCESSOR_BIN
_NOP_WORD = 0x00000013  # addi x0, x0, 0
_RET_WORD = 0x00008067  # jalr x0, x1, 0
_VTFMM_WORD = 0xF2000077  # vtfmm.tvv (valid ZVT/VME MAC)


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
    "      mnem = 'nop' if w == 0x00000013 else ('vtfmm.tvv' if w == 0xF2000077 else 'ret')\n"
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


def _write_formal_synthetic_boundary(
  passive: Path,
  *,
  elf_shas: dict[str, str],
  tasks_spec: Sequence[dict[str, Any]],
  last_edge: int = 80,
  scenario: dict[str, Any] | None = None,
  program_epoch: int = 0,
  extra_messages: Sequence[dict[str, Any]] = (),
) -> tuple[str, dict[str, Any]]:
  """Build a strictly valid `cn_cu_workload_boundary/v1` manifest, window & boundary.json.

  Every `tasks_spec` item defines:
    ctx_slot, ctx_generation, dispatch_ordinal, enqueue_edge, commit_edge,
    final_edge, write_ack_edge, output_ready_edge, retire_edge, done_edge,
    and optional io_bytes (default 16).
  Uses real `wire.pack` headers, `VIS_L2` write ACKs, `routes`, `tickets`, `PROGRAM_*`,
  and SHA-256 `session` binding (zero fake boundaries and zero RETIRE-as-ACK fallback!).
  """
  pkg_bytes = b"\x13\x00\x00\x00\x67\x80\x00\x00"  # 8-byte valid image payload
  pkg_hash = hashlib.sha256(pkg_bytes).hexdigest()

  admissions: list[dict[str, Any]] = []
  for idx, ts in enumerate(tasks_spec):
    io_bytes = int(ts.get("io_bytes", 16))
    ctx = int(ts["ctx_slot"])
    gen = int(ts["ctx_generation"])
    disp = int(ts["dispatch_ordinal"])
    admissions.append(
      {
        "frame_generation": idx + 1,
        "owner": {
          "tile_id": 0,
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "task_key": {
            "launch_generation": 0,
            "root_launch_generation": 0,
            "dispatch_ordinal": disp,
            "task_id": 0,
            "context_handle": 0,
          },
        },
        "bindings": [
          {
            "desc_index": 0,
            "binding_id": 1,
            "binding_generation": 1,
            "binding_bytes": io_bytes,
            "binding_offset": 0,
            "bytes": io_bytes,
            "dir_in": 1,
            "readable": 1,
            "writable": 0,
            "frame_offset": 0,
          },
          {
            "desc_index": 1,
            "binding_id": 2,
            "binding_generation": 1,
            "binding_bytes": io_bytes,
            "binding_offset": 0,
            "bytes": io_bytes,
            "dir_in": 0,
            "readable": 0,
            "writable": 1,
            "frame_offset": 1024,
          },
        ],
      }
    )

  man_doc: dict[str, Any] = {
    "mode": "passive",
    "nonce": "synth-formal-nonce-001",
    "elf_sha256": elf_shas,
    "admissions": admissions,
    "residency": "cold",
    "program_epoch": program_epoch,
  }
  if scenario is not None:
    man_doc["scenario"] = scenario
  man_raw = (json.dumps(man_doc, sort_keys=True) + "\n").encode("utf-8")
  (passive / "manifest.json").write_bytes(man_raw)
  session = hashlib.sha256(man_raw).hexdigest()

  win_doc: dict[str, Any] = {
    "closed": True,
    "incomplete": None,
    "first_edge": 1,
    "status": {
      "0": {
        "posedge_count": last_edge,
        "fatal_code": 0,
        "message_seq_gap_seen": 0,
        "proto_err": 0,
        "staged_pending": 0,
        "setup_committed": 1,
        "setup_total": 1,
      }
    },
    "admissions": admissions,
  }
  (passive / "window.json").write_text(json.dumps(win_doc, sort_keys=True) + "\n", encoding="utf-8")

  # Collect raw events (edge, order_tiebreak, msg_type, fields, body, install_handle, meta_tag)
  raw_events: list[tuple[int, int, str, dict[str, Any], list[list[Any]], int | None, Any]] = []
  order_i = 0

  def _push(
    edge: int,
    mtype: str,
    fields: dict[str, Any],
    *,
    body: list[list[Any]] | None = None,
    install_handle: int | None = None,
    meta: Any = None,
  ) -> None:
    nonlocal order_i
    order_i += 1
    raw_events.append((edge, order_i, mtype, fields, body or [], install_handle, meta))

  _push(1, "RUN_BEGIN", {"run_generation": 1})
  prog_id = {"program_id": 1, "version": 1, "package_hash": pkg_hash, "program_epoch": program_epoch}
  # Program install begins right after Task 0's cold bind acquire_edge (acq < install < ready < final)
  first_task = min(tasks_spec, key=lambda t: int(t["enqueue_edge"]))
  p0_base = int(first_task["commit_edge"]) + 6  # Task 0 bind_ack_e == commit_edge + 5 == acq_e
  _push(p0_base, "PROGRAM_INSTALL", {**prog_id, "slot": 0})
  _push(p0_base + 1, "PROGRAM_READ_REQ", dict(prog_id))
  _push(
    p0_base + 2,
    "PROGRAM_READ_RESP",
    {**prog_id, "hbm_chunk_len": len(pkg_bytes)},
    body=[[p0_base + 3, pkg_bytes.hex()]],
  )
  _push(
    p0_base + 4,
    "PROGRAM_INSTALL_ACK",
    {**prog_id, "installed_len": len(pkg_bytes), "measured_hash": pkg_hash},
    install_handle=0,
  )
  _push(p0_base + 5, "PROGRAM_READY", {**prog_id, "local_handle": 0}, meta="prog_ready")

  routes: list[dict[str, Any]] = []
  tickets: list[dict[str, Any]] = []
  mem_txn_id = 100

  def _body_chunks(start_edge: int, length: int) -> list[list[Any]]:
    padded = ((length + 7) // 8) * 8
    chunks: list[list[Any]] = []
    rem = padded
    cur_e = start_edge
    while rem > 0:
      take = min(64, rem)
      cur_e += 1
      chunks.append([cur_e, ("00" * take)])
      rem -= take
    return chunks

  # Sort routes by enqueue_edge so routes are strictly monotonic
  indexed_tasks = sorted(enumerate(tasks_spec), key=lambda pair: (int(pair[1]["enqueue_edge"]), pair[0]))
  for rseq, (orig_idx, ts) in enumerate(indexed_tasks):
    adm = admissions[orig_idx]
    ctx = int(ts["ctx_slot"])
    gen = int(ts["ctx_generation"])
    disp = int(ts["dispatch_ordinal"])
    io_bytes = int(ts.get("io_bytes", 16))
    tk_fields = dict(adm["owner"]["task_key"])
    ctx_fields = {"ctx_slot": ctx, "ctx_generation": gen}
    fgen = int(adm["frame_generation"])
    txn_id = rseq + 1
    enq_e = int(ts["enqueue_edge"])
    commit_e = int(ts["commit_edge"])
    final_e = int(ts["final_edge"])
    wack_e = int(ts["write_ack_edge"])
    oready_e = int(ts["output_ready_edge"])
    ret_e = int(ts["retire_edge"])
    done_e = int(ts["done_edge"])

    routes.append(
      {
        "task_key": tk_fields,
        "ctx_slot": ctx,
        "route_seq": rseq,
        "enqueue_edge": enq_e,
        "group_cycle": enq_e + 10,
      }
    )

    plan_enq = enq_e
    plan_e = commit_e - 2
    plan_ack_e = commit_e - 1
    hold_e = commit_e + 1
    desc0_e = commit_e + 2
    desc1_e = commit_e + 3
    bind_e = commit_e + 4
    bind_ack_e = commit_e + 5
    acq_e = bind_ack_e
    acc_e = final_e + 1

    _push(
      plan_e,
      "TASK_PLAN",
      {**tk_fields, "pool_epoch": 0, "pool_version": 0, "txn_id": txn_id},
      meta=("plan", rseq),
    )
    _push(
      plan_ack_e,
      "ACK",
      {
        "ack_for_message_type": "TASK_PLAN",
        "op_seq": 0,
        "outcome": "ACCEPTED",
        "txn_id": txn_id,
        "wait_reason": None,
      },
    )
    _push(
      commit_e,
      "TASK_COMMIT",
      {
        **tk_fields,
        **ctx_fields,
        "l1_reserved_bytes": 3072,
        "l1_stripe_bytes": 64,
        "pool_version": 0,
        "txn_id": txn_id,
      },
    )
    _push(
      hold_e,
      "ACK",
      {
        "ack_for_message_type": "TASK_COMMIT",
        "op_seq": 0,
        "outcome": "HOLD_READY",
        "txn_id": txn_id,
        "wait_reason": None,
      },
    )
    _push(hold_e, "RESOURCE_UPDATE", {"arena_alloc_gen": fgen, **ctx_fields, "tile_id": 0, "version": 1})
    _push(desc0_e, "TASK_BIND_DESC", {**adm["bindings"][0], **ctx_fields, "txn_id": txn_id})
    _push(desc1_e, "TASK_BIND_DESC", {**adm["bindings"][1], **ctx_fields, "txn_id": txn_id})
    _push(bind_e, "TASK_BIND", {**prog_id, **ctx_fields, "desc_count": 2, "txn_id": txn_id})
    _push(
      bind_ack_e,
      "ACK",
      {
        "ack_for_message_type": "TASK_BIND",
        "op_seq": 0,
        "outcome": "ACCEPTED",
        "txn_id": txn_id,
        "wait_reason": None,
      },
    )
    _push(final_e, "TASK_COMMIT_FINAL", {**tk_fields, **ctx_fields, "txn_id": txn_id})
    _push(
      acc_e,
      "ACK",
      {
        "ack_for_message_type": "TASK_COMMIT_FINAL",
        "op_seq": 0,
        "outcome": "ACCEPTED",
        "txn_id": txn_id,
        "wait_reason": None,
      },
    )

    # Inbound L2 read (binding 1) + Outbound L2 write (binding 2, VIS_L2 ACK at wack_e!)
    n_body = max(1, (io_bytes + 63) // 64)
    rd_txn = mem_txn_id
    mem_txn_id += 1
    rd_req_e = acc_e + 1
    rd_q_e = rd_req_e
    rd_rsp_e = rd_req_e + 1
    rd_body = _body_chunks(rd_rsp_e, io_bytes)
    rd_term_e = rd_body[-1][0] + 1
    _push(
      rd_req_e,
      "MEM_REQ",
      {
        "arena_alloc_gen": fgen,
        "binding_generation": 1,
        "binding_id": 1,
        "binding_offset": 0,
        **ctx_fields,
        "length": io_bytes,
        "mem_op": 0,
        "scope_epoch": L2_SCOPE_EPOCH,
        "slice_count": 1,
        "slice_id": 0,
        "tile_id": 0,
        "txn_id": rd_txn,
      },
    )
    _push(
      rd_rsp_e,
      "MEM_RSP",
      {
        "binding_generation": 1,
        "slice_id": 0,
        "status": STATUS_OK,
        "txn_id": rd_txn,
        "visibility": VIS_NONE,
      },
      body=rd_body,
      meta=("mem_rsp", rd_q_e),
    )
    _push(
      rd_term_e,
      "TERMINAL_ACK",
      {"final_state": "COMPLETED", "slice_count": 1, "slice_id": 0, "txn_id": rd_txn},
    )

    wr_txn = mem_txn_id
    mem_txn_id += 1
    wr_req_e = wack_e - n_body - 1
    wr_body = _body_chunks(wr_req_e, io_bytes)
    wr_q_e = wr_body[-1][0]
    wr_term_e = wack_e + 1
    _push(
      wr_req_e,
      "MEM_REQ",
      {
        "arena_alloc_gen": fgen,
        "binding_generation": 1,
        "binding_id": 2,
        "binding_offset": 0,
        **ctx_fields,
        "length": io_bytes,
        "mem_op": 1,
        "scope_epoch": L2_SCOPE_EPOCH,
        "slice_count": 1,
        "slice_id": 0,
        "tile_id": 0,
        "txn_id": wr_txn,
      },
      body=wr_body,
    )
    _push(
      wack_e,
      "MEM_RSP",
      {"binding_generation": 1, "slice_id": 0, "status": STATUS_OK, "txn_id": wr_txn, "visibility": VIS_L2},
      meta=("mem_rsp", wr_q_e),
    )
    _push(
      wr_term_e,
      "TERMINAL_ACK",
      {"final_state": "COMPLETED", "slice_count": 1, "slice_id": 0, "txn_id": wr_txn},
    )

    _push(oready_e, "PHASE_SIGNAL", {**tk_fields, "direction": "output_ready"})
    _push(ret_e - 1, "RETIRE_READY", {**tk_fields, **ctx_fields, "drain_evidence_seq": rseq + 1})
    _push(ret_e, "RETIRE", {**tk_fields, **ctx_fields, "arena_alloc_gen": fgen, "tile_id": 0})
    _push(done_e, "TASK_COMPLETION", {**tk_fields, "first_fault_ref": 0, "status": "DONE"})

    tickets.append(
      {
        "txn_id": txn_id,
        "plan_seq": -1,  # filled after link sequencing
        "plan_enqueue_edge": plan_enq,
        "route_seq": rseq,
        "task_key": tk_fields,
        "acquire_edge": acq_e,
        "pending": (rseq == 0),
        "acquire_handle": None if (rseq == 0) else 0,
        "completion_id": 1,
        "accepted_edge": acc_e,
        "program_id": 1,
        "version": 1,
        "package_hash": pkg_hash,
        "slot": 0,
        "epoch": program_epoch,
        "local_handle": 0,
        "ready_seq": -1,  # filled after link sequencing
        "bindings": [
          {
            "binding_id": 1,
            "generation": 1,
            "allocation_id": f"l2:alloc:{rseq}:in",
            "backing_id": f"l2:back:{rseq}:in",
            "bytes": io_bytes,
          },
          {
            "binding_id": 2,
            "generation": 1,
            "allocation_id": f"l2:alloc:{rseq}:out",
            "backing_id": f"l2:back:{rseq}:out",
            "bytes": io_bytes,
          },
        ],
      }
    )

  for em in extra_messages:
    _push(int(em["edge"]), str(em["type"]), dict(em["fields"]))

  # Sort messages by (edge, tiebreak) and assign monotonic per-(channel, dir) sequence numbers
  raw_events.sort(key=lambda x: (x[0], x[1]))
  link_seq: dict[tuple[int, int], int] = defaultdict(int)
  messages: list[dict[str, Any]] = []
  reply_queue: list[dict[str, Any]] = []
  prog_ready_seq = 0
  beats = 0
  for edge, _ord, mtype, fields, body, ih, meta in raw_events:
    spec = wire.MESSAGES[wire.MSG_INDEX[mtype]]
    link = (spec["channel"], spec["dir"])
    seq = link_seq[link]
    link_seq[link] += 1
    row: dict[str, Any] = {"edge": edge, "type": mtype, "seq": seq, "fields": fields}
    if body:
      row["body"] = body
    if ih is not None:
      row["install_handle"] = ih
    messages.append(row)
    beats += 1 + len(body)
    if meta == "prog_ready":
      prog_ready_seq = seq
    elif isinstance(meta, tuple) and meta[0] == "plan":
      tickets[meta[1]]["plan_seq"] = seq
    elif isinstance(meta, tuple) and meta[0] == "mem_rsp":
      reply_queue.append({"edge": int(meta[1]), "header": wire.pack("MEM_RSP", fields, seq).hex()})

  for tkt in tickets:
    tkt["ready_seq"] = prog_ready_seq

  bnd_doc: dict[str, Any] = {
    "schema": BOUNDARY_SCHEMA,
    "session": session,
    "last_edge": last_edge,
    "beat_count": beats,
    "routes": routes,
    "tickets": tickets,
    "reply_queue": reply_queue,
    "messages": messages,
  }
  (passive / "boundary.json").write_text(json.dumps(bnd_doc, sort_keys=True) + "\n", encoding="utf-8")
  return session, bnd_doc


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

  # 2. Capture directory with FOUR_MAC at edge 10 and triple L/M/D across inst 0,1,2,3 at edge 12,
  #    backed by a genuine formal cn_cu_workload_boundary/v1 session (R30, zero fake boundary)!
  cap_rel = "v4_25/runs/synth/dual"
  cap_dir = arch_root / cap_rel
  passive = cap_dir / "passive"
  probe = passive / "probe"
  probe.mkdir(parents=True, exist_ok=True)

  run_id, _bnd = _write_formal_synthetic_boundary(
    passive,
    elf_shas=elf_shas,
    last_edge=80,
    tasks_spec=[
      {
        "ctx_slot": 0,
        "ctx_generation": 0,
        "dispatch_ordinal": 0,
        "enqueue_edge": 2,
        "commit_edge": 5,
        "final_edge": 18,
        "write_ack_edge": 40,
        "output_ready_edge": 42,
        "retire_edge": 45,
        "done_edge": 47,
      },
      {
        "ctx_slot": 1,
        "ctx_generation": 0,
        "dispatch_ordinal": 1,
        "enqueue_edge": 20,
        "commit_edge": 23,
        "final_edge": 30,
        "write_ack_edge": 60,
        "output_ready_edge": 62,
        "retire_edge": 65,
        "done_edge": 67,
      },
    ],
  )
  (passive / "services.json").write_text(json.dumps({"faults": [], "flags": []}), encoding="utf-8")
  # Retirements matching Slot A (0x0) for ctx0 and Slot B (0x1000) for ctx1, paired with uce_issue.jsonl!
  _write_jsonl(
    passive / "retirements.jsonl",
    [
      {"edge_ordinal": 15, "lane": 0, "tile": 0, "words": [0, 0, 0, 0, 0x0, _NOP_WORD] + [0] * 10},
      {"edge_ordinal": 33, "lane": 0, "tile": 0, "words": [1, 0, 0, 0, 0x1000, _NOP_WORD] + [0] * 10},
    ],
  )
  ext = ".gz" if gz_streams else ""
  _write_jsonl(
    probe / f"uce_issue.jsonl{ext}",
    [
      {"schema": "cn_cu_v4_uce_issue/v1", "instances": 4},
      {
        "seq": 0,
        "edge": 14,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 1,
        "edge": 15,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 2,
        "edge": 32,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 3,
        "edge": 33,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {"complete": True, "records": 4},
    ],
    gz=gz_streams,
  )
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
  """Verify strict empty arch_spec refusal, pin check, unconditional Ex5 INCOMPLETE/2, PASS & FAIL/1."""
  from hardware.coral_nexus.verification.unit.cu.register_v4_25_witness import (
    _pin_inputs_dir,
    _pin_v4_dual_slot_program_unrestricted,
  )
  from pipeline_validator.tests.test_cu_v4_n4_examples_runner import _build_synthetic_strict_arch_scope

  r3_root = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
  r3_p2 = r3_root / "architecture/repair_p2_01_last_use_w1_reclaim"
  assert r3_p2.is_dir(), f"missing read-only r3 P2-01 fixture: {r3_p2}"

  # Stage an isolated regular-file copy of real P2-01 (n3_peer_wake + n3_whole_task) WITHOUT Ex5 dual.
  root = tmp_path / "p201_staged"
  (root / "configs").mkdir(parents=True)
  shutil.copy2(REPO_ROOT / "hardware/coral_nexus/configs/cu_c2_n3.yaml", root / "configs/cu_c2_n3.yaml")
  b3_src = r3_root / "builds_sync/v4_n3"
  b3_dst = root / "builds_sync/v4_n3"
  (b3_dst / "work").mkdir(parents=True)
  for fn in ("libcn_cosim.so", "build_meta.json", "provider_readback.json", "cu_exec_v4_n3_readback.json"):
    shutil.copy2(b3_src / fn, b3_dst / fn)
  shutil.copy2(b3_src / "work/materialize_manifest.json", b3_dst / "work/materialize_manifest.json")
  p2_dst = root / "architecture/repair_p2_01_last_use_w1_reclaim"
  shutil.copytree(r3_p2, p2_dst)

  # Build real compliant strict arch_spec pinning the staged dual-slot A/B programs & inputs.
  arch_spec = _build_synthetic_strict_arch_scope()
  p201_c = arch_spec["arch_row_contracts"]["repair_p2_01_last_use_w1_reclaim"]
  p201_c["controls"]["n3_peer_wake"]["program"] = _pin_v4_dual_slot_program_unrestricted(
    p2_dst / "pkg_n3_wake/rel_v4_25_n3_peer_wake_n3", label="p201.wake"
  )
  p201_c["controls"]["n3_whole_task"]["program"] = _pin_v4_dual_slot_program_unrestricted(
    p2_dst / "pkg_n3_wt/rel_v4_25_n3_whole_task_n3", label="p201.wt"
  )
  in_pin = _pin_inputs_dir(p2_dst / "n3_peer_wake_inputs", ("A", "B", "ctx1_A", "ctx1_B"), label="p201.in")
  p201_c["controls"]["n3_peer_wake"]["input_sha256"] = copy.deepcopy(in_pin)
  p201_c["controls"]["n3_whole_task"]["input_sha256"] = copy.deepcopy(in_pin)
  row_spec = {
    "id": "repair_p2_01_last_use_w1_reclaim",
    "raw_relpath": "architecture/repair_p2_01_last_use_w1_reclaim",
  }

  # 1. Strict gate: empty arch_spec MUST be rejected up front with input_error (exit 3).
  with pytest.raises(VerifierError, match="strict registration required") as exc_empty:
    _check_last_use_raw(root, row_spec, {}, {}, {}, set())
  assert exc_empty.value.verdict == "input_error" and exc_empty.value.exit_code == 3

  # 2. Tampered dual-slot program pin MUST be rejected with input_error (exit 3).
  arch_bad_pin = copy.deepcopy(arch_spec)
  arch_bad_pin["arch_row_contracts"]["repair_p2_01_last_use_w1_reclaim"]["controls"]["n3_peer_wake"][
    "program"
  ]["slots"]["B"]["elf_sha256"] = "0" * 64
  with pytest.raises(VerifierError, match="witness pin") as exc_pin:
    _check_last_use_raw(root, row_spec, arch_bad_pin, {}, {}, set())
  assert exc_pin.value.verdict == "input_error" and exc_pin.value.exit_code == 3

  # 3. Complete pinned P2-01 scenario missing Ex5 dual w1_budget.jsonl -> INCOMPLETE (exit 2)!
  with pytest.raises(VerifierError, match=r"Ex5 dual missing required w1_budget\.jsonl") as exc_miss:
    _check_last_use_raw(root, row_spec, arch_spec, {}, {}, set())
  assert exc_miss.value.verdict == "INCOMPLETE" and exc_miss.value.exit_code == 2

  # 4. Restore real Ex5 dual w1_budget.jsonl -> PASS; stripping lu_commits -> FAIL (exit 1)!
  ex5_src = r3_root / "runs/cu_n4_matmul_add_matmul/dual/passive"
  ex5_dst = root / "runs/cu_n4_matmul_add_matmul/dual/passive"
  (ex5_dst / "probe").mkdir(parents=True)
  for rel in ("manifest.json", "window.json", "probe/request.json", "probe/w1_budget.jsonl"):
    shutil.copy2(ex5_src / rel, ex5_dst / rel)
  res_ok = _check_last_use_raw(root, row_spec, arch_spec, {}, {}, set())
  assert res_ok["verdict"] == "PASS" and res_ok["ex5_mid_phase_no_release"]["verdict"] == "PASS"

  w1_p = ex5_dst / "probe/w1_budget.jsonl"
  w1_lines = w1_p.read_text(encoding="utf-8").splitlines()
  kept_lines = [w1_lines[0]]
  seq_i = 0
  for ln in w1_lines[1:-1]:
    obj = json.loads(ln)
    if obj.get("event_kind") in (
      "tile_matrix_last_use_commit",
      "group_last_use_receipt",
      "group_last_use_ack",
    ):
      continue
    obj["seq"] = seq_i
    seq_i += 1
    kept_lines.append(json.dumps(obj, separators=(",", ":")))
  trailer = json.loads(w1_lines[-1])
  trailer["records"] = seq_i
  kept_lines.append(json.dumps(trailer, separators=(",", ":")))
  w1_p.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="expected >=1 post-Stage-2 LAST_USE commit, got 0") as exc_lu:
    _check_last_use_raw(root, row_spec, arch_spec, {}, {}, set())
  assert exc_lu.value.verdict == "FAIL" and exc_lu.value.exit_code == 1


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

  # Full-archive 108-roster enforcement rejects missing runs & unexpected extra runs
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
  assert any("mandatory 108-roster run" in e["message"] for e in rec_full["errors"])
  assert any("unexpected extra run IDs" in e["message"] for e in rec_full["errors"])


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


def test_v4_27_sub_verifier_verdict_propagation_and_missing_receipt_handling(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Sub-verifier rc propagation (0/1/2/3), missing v4_25/v4_26 receipts, and compound precedence."""
  import hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier as v25_mod
  import hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier as v26_mod

  arch_root, wit_p, _wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)

  # Populate minimal v4_25/v4_26 witness + receipt files inside archive & bind into external witness
  (arch_root / "witnesses").mkdir(parents=True, exist_ok=True)
  v25_wit = arch_root / "witnesses/witness-v4-25-r3-external.yaml"
  v26_enr = arch_root / "witnesses/enrollment-v4-26-r3-external.json"
  v26_wit = arch_root / "witnesses/witness-v4-26-r3-external.json"
  v25_wit.write_text("schema: cn_cu_v4_run_witness/v1\n", encoding="utf-8")
  v26_enr.write_text('{"schema":"cn_cu_v4_profile_enrollment/v1"}\n', encoding="utf-8")
  v26_wit.write_text('{"schema":"cn_cu_v4_profile_witness/v1"}\n', encoding="utf-8")

  pass_r25 = {"verdict": "PASS", "exit_code": 0, "counts": {"errors": 0}, "errors": []}
  pass_r26 = {
    "verdict": "PASS",
    "r2_gates": {"v6_extends_v5_parity": True},
    "authority": {"perf_verdict": "facts_only", "e3": "NOT_EVALUATED"},
    "counts": {"measurement_pairs_pass": 330, "peak_pairs_pass": 60},
    "errors": [],
  }
  v25_rec_p = arch_root / "v4_25/receipt.json"
  v26_rec_p = arch_root / "v4_26/profile/receipt.json"
  v26_rec_p.parent.mkdir(parents=True, exist_ok=True)
  v25_rec_bytes = (json.dumps(pass_r25, indent=2, sort_keys=True) + "\n").encode("utf-8")
  v26_rec_bytes = (json.dumps(pass_r26, indent=2, sort_keys=True) + "\n").encode("utf-8")
  v25_rec_p.write_bytes(v25_rec_bytes)
  v26_rec_p.write_bytes(v26_rec_bytes)

  wit_p, _ = _resign_synthetic_archive(arch_root, wit_p)
  os.chmod(wit_p, 0o644)
  wdoc = json.loads(wit_p.read_text(encoding="utf-8"))
  wdoc.update(
    {
      "v4_25_witness_relpath": "witnesses/witness-v4-25-r3-external.yaml",
      "v4_25_witness_sha256": sha256_file(v25_wit),
      "v4_25_receipt_sha256": sha256_file(v25_rec_p),
      "v4_26_enrollment_relpath": "witnesses/enrollment-v4-26-r3-external.json",
      "v4_26_enrollment_sha256": sha256_file(v26_enr),
      "v4_26_witness_relpath": "witnesses/witness-v4-26-r3-external.json",
      "v4_26_witness_sha256": sha256_file(v26_wit),
      "v4_26_receipt_sha256": sha256_file(v26_rec_p),
    }
  )
  wit_p.write_text(json.dumps(wdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  os.chmod(wit_p, 0o444)
  wit_sha = sha256_file(wit_p)

  state: dict[str, Any] = {
    "v25_fn": lambda *_a, **_kw: (pass_r25, 0),
    "v26_fn": lambda **_kw: (pass_r26, 0),
  }
  monkeypatch.setattr(v25_mod, "verify_v4_examples_and_matrix", lambda *a, **kw: state["v25_fn"](*a, **kw))
  monkeypatch.setattr(v26_mod, "verify_profile_bundle", lambda **kw: state["v26_fn"](**kw))

  def _run() -> tuple[dict[str, Any], int]:
    return verify_derived_and_archive(
      arch_root,
      external_witness_path=wit_p,
      external_witness_sha256=wit_sha,
      trace_processor_bin=_TP_BIN,
      objdump_bin=objdump,
      run_sub_verifiers=True,
      require_full_archive_sections=False,
      compare_receipt_path=arch_root / "receipt.json",
    )

  # Seed stored archive receipt for compare_receipt_path checks
  rec_init, rc_init = verify_derived_and_archive(
    arch_root,
    external_witness_path=wit_p,
    external_witness_sha256=wit_sha,
    trace_processor_bin=_TP_BIN,
    objdump_bin=objdump,
    run_sub_verifiers=True,
    require_full_archive_sections=False,
  )
  assert rc_init == 0 and rec_init["verdict"] == "PASS", rec_init["errors"]
  (arch_root / "receipt.json").write_text(
    json.dumps(rec_init, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )

  # 1. Clean replay -> rc=0 (PASS)
  rec0, rc0 = _run()
  assert rc0 == 0 and rec0["verdict"] == "PASS"

  # 2. Missing v4_25/receipt.json -> BOTH V4-25 & V4-26 return INCOMPLETE (2), archive MUST stay rc=2!
  v25_rec_p.unlink()
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "INCOMPLETE", "exit_code": 2, "counts": {"errors": 1}, "errors": [{"detail": "missing"}]},
    2,
  )
  state["v26_fn"] = lambda **_kw: (
    {"verdict": "INCOMPLETE", "errors": [{"code": "INCOMPLETE", "detail": "missing v4_25 receipt"}]},
    2,
  )
  rec_m25, rc_m25 = _run()
  assert rc_m25 == 2 and rec_m25["verdict"] == "INCOMPLETE", rec_m25["errors"]
  assert rec_m25["review_state"] == "NOT_READY_INCOMPLETE"
  assert rec_m25["sub_receipts"]["v4_25"]["receipt_sha256"] is None
  v25_rec_p.write_bytes(v25_rec_bytes)

  # 3. Missing v4_26/profile/receipt.json -> stays rc=2 (INCOMPLETE), NOT FileNotFoundError->FAIL!
  v26_rec_p.unlink()
  state["v25_fn"] = lambda *_a, **_kw: (pass_r25, 0)
  state["v26_fn"] = lambda **_kw: (pass_r26, 0)
  rec_m26, rc_m26 = _run()
  assert rc_m26 == 2 and rec_m26["verdict"] == "INCOMPLETE", rec_m26["errors"]
  assert rec_m26["sub_receipts"]["v4_26"]["receipt_sha256"] is None
  v26_rec_p.write_bytes(v26_rec_bytes)

  # 4. V4-25 returns INCOMPLETE (2) (e.g. missing run file, receipt intact) -> stays rc=2!
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "INCOMPLETE", "exit_code": 2, "counts": {"errors": 1}, "errors": [{"detail": "missing Y"}]},
    2,
  )
  rec_i25, rc_i25 = _run()
  assert rc_i25 == 2 and rec_i25["verdict"] == "INCOMPLETE", rec_i25["errors"]

  # 5. V4-25 raises VerifierError("INCOMPLETE") -> stays rc=2 (NOT upgraded to 1)!
  def _raise_inc(*_a: Any, **_kw: Any) -> Any:
    raise VerifierError("INCOMPLETE", "missing sources_report.json")

  state["v25_fn"] = _raise_inc
  rec_ri25, rc_ri25 = _run()
  assert rc_ri25 == 2 and rec_ri25["verdict"] == "INCOMPLETE", rec_ri25["errors"]

  # 6. V4-25 returns input_error (3) (e.g. R01 Y.bin alias) -> stays rc=3 (NOT downgraded to 1)!
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "input_error", "exit_code": 3, "counts": {"errors": 1}, "errors": [{"detail": "Y.bin"}]},
    3,
  )
  rec_e3, rc_e3 = _run()
  assert rc_e3 == 3 and rec_e3["verdict"] == "input_error", rec_e3["errors"]

  # 7. V4-25 raises VerifierError("input_error") -> stays rc=3 (NOT downgraded to 1)!
  def _raise_ie(*_a: Any, **_kw: Any) -> Any:
    raise VerifierError("input_error", "bad witness")

  state["v25_fn"] = _raise_ie
  rec_rie, rc_rie = _run()
  assert rc_rie == 3 and rec_rie["verdict"] == "input_error", rec_rie["errors"]

  # 8. V4-26 returns INCOMPLETE (2) (missing run, receipt intact) -> stays rc=2 (no derived FAIL)!
  state["v25_fn"] = lambda *_a, **_kw: (pass_r25, 0)
  state["v26_fn"] = lambda **_kw: (
    {
      "verdict": "INCOMPLETE",
      "r2_gates": {"v6_extends_v5_parity": True},
      "errors": [{"code": "INCOMPLETE", "detail": "missing pair"}],
    },
    2,
  )
  rec_i26, rc_i26 = _run()
  assert rc_i26 == 2 and rec_i26["verdict"] == "INCOMPLETE", rec_i26["errors"]

  # 9. Compound precedence: V4-25 INCOMPLETE (2) + independent V4-26 v6_parity=False (FAIL, 1) -> rc=1!
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "INCOMPLETE", "exit_code": 2, "counts": {"errors": 1}, "errors": []},
    2,
  )
  state["v26_fn"] = lambda **_kw: (
    {"verdict": "INCOMPLETE", "r2_gates": {"v6_extends_v5_parity": False}, "errors": []},
    2,
  )
  rec_c1, rc_c1 = _run()
  assert rc_c1 == 1 and rec_c1["verdict"] == "FAIL", rec_c1["errors"]

  # 10. Compound precedence: V4-25 FAIL (1) + V4-26 input_error (3) -> rc=3!
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "FAIL", "exit_code": 1, "counts": {"errors": 1}, "errors": []},
    1,
  )
  state["v26_fn"] = lambda **_kw: ({"verdict": "input_error", "errors": []}, 3)
  rec_c3, rc_c3 = _run()
  assert rc_c3 == 3 and rec_c3["verdict"] == "input_error", rec_c3["errors"]

  # 11. Compound precedence: V4-25 INCOMPLETE (2) + tampered v4_25/receipt.json (FAIL, 1) -> rc=1!
  v25_rec_p.write_bytes(v25_rec_bytes + b" ")
  state["v25_fn"] = lambda *_a, **_kw: (
    {"verdict": "INCOMPLETE", "exit_code": 2, "counts": {"errors": 1}, "errors": []},
    2,
  )
  state["v26_fn"] = lambda **_kw: (pass_r26, 0)
  rec_ct, rc_ct = _run()
  assert rc_ct == 1 and rec_ct["verdict"] == "FAIL", rec_ct["errors"]
  v25_rec_p.write_bytes(v25_rec_bytes)

  # 12. Restored clean -> rc=0 (PASS) byte-identical!
  state["v25_fn"] = lambda *_a, **_kw: (pass_r25, 0)
  state["v26_fn"] = lambda **_kw: (pass_r26, 0)
  rec_rest, rc_rest = _run()
  assert rc_rest == 0 and rec_rest["verdict"] == "PASS" and not rec_rest["errors"]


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

  # R19: Reverse-submit formal boundary maps dispatch_ordinal 0 -> ctx1, 1 -> ctx0; duplicate fails!
  cap_dir = arch_root / "v4_25/runs/synth/dual"
  passive_rev = cap_dir / "passive"
  elf_shas_rev = json.loads((passive_rev / "manifest.json").read_text(encoding="utf-8"))["elf_sha256"]
  rev_tasks = [
    {
      "ctx_slot": 1,
      "ctx_generation": 0,
      "dispatch_ordinal": 0,
      "enqueue_edge": 2,
      "commit_edge": 5,
      "final_edge": 18,
      "write_ack_edge": 40,
      "output_ready_edge": 42,
      "retire_edge": 45,
      "done_edge": 47,
    },
    {
      "ctx_slot": 0,
      "ctx_generation": 0,
      "dispatch_ordinal": 1,
      "enqueue_edge": 20,
      "commit_edge": 23,
      "final_edge": 30,
      "write_ack_edge": 60,
      "output_ready_edge": 62,
      "retire_edge": 65,
      "done_edge": 67,
    },
  ]
  _write_formal_synthetic_boundary(passive_rev, elf_shas=elf_shas_rev, last_edge=80, tasks_spec=rev_tasks)
  # Match uce_issue.jsonl task_keys to reverse-submit dispatch_ordinals (ctx1->0, ctx0->1)
  _write_jsonl(
    passive_rev / "probe/uce_issue.jsonl.gz",
    [
      {"schema": "cn_cu_v4_uce_issue/v1", "instances": 4},
      {
        "seq": 0,
        "edge": 14,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 1,
        "edge": 15,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 2,
        "edge": 32,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 3,
        "edge": 33,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {"complete": True, "records": 4},
    ],
    gz=False,
  )
  # Ensure plain uce_issue.jsonl (not .gz) matches _build_synthetic_n4_archive(gz_streams=False)
  (passive_rev / "probe/uce_issue.jsonl.gz").rename(passive_rev / "probe/uce_issue.jsonl")
  elf_idx = build_elf_index([arch_root / "packages"])
  prof = detect_capture_profile(cap_dir, elf_idx)
  dinfo = generate_and_verify_disasm(cap_dir, prof, tmp_path / "r19.disasm.txt", objdump_bin=objdump)
  facts_rev = extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix="v4_25/runs/synth/dual")
  assert facts_rev["output_ready_by_owner"] == {"ctx0_gen0": 62, "ctx1_gen0": 42}

  # Duplicate output_ready publish for ctx1_gen0 MUST FAIL!
  _write_formal_synthetic_boundary(
    passive_rev,
    elf_shas=elf_shas_rev,
    last_edge=80,
    tasks_spec=rev_tasks,
    extra_messages=[
      {
        "edge": 43,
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
    ],
  )
  with pytest.raises(DerivedTraceError, match="duplicate output_ready"):
    extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix="v4_25/runs/synth/dual")


def test_cp5_blocker2_multigen_uce_e2_owner_and_r30_warm_window_summary(tmp_path: Path) -> None:
  """BLOCKER-2 + R30: multi-gen UCE.E2 attributes ctx_generation (>0) & formal warm window."""
  arch_root, _wit_p, _wit_sha, objdump = _build_synthetic_n4_archive(tmp_path)
  cap_dir = arch_root / "v4_25/runs/synth/dual"
  passive = cap_dir / "passive"
  elf_shas = json.loads((passive / "manifest.json").read_text(encoding="utf-8"))["elf_sha256"]
  # Equip Slot A ELF with a genuine ZVT/VME MAC instruction at PC=0x4 so ctx0_gen3 E2+vme_rt is legal.
  slot_a_elf = arch_root / "packages/synth_n4/A/image.elf"
  slot_a_elf.write_bytes(_make_minimal_elf32(0x0, [_NOP_WORD, _VTFMM_WORD, _RET_WORD]))
  elf_shas["A"] = sha256_file(slot_a_elf)
  gen3_tag = expected_parent_tag(0, 3, 0)

  # Formal preregistered warm profile (`dual_contention/N4_dual`, warm, steady_exclusions=None):
  #   wave 0: prime_ctx0 (ctx0_gen0) enqueue=2, commit=5, vis_l2_ack=34, retire=37, done=38
  #   wave 1: ctx0       (ctx0_gen3) enqueue=40, commit=43, vis_l2_ack=82, retire=87, done=88
  #   wave 2: ctx1       (ctx1_gen2) enqueue=42, commit=52, vis_l2_ack=102, retire=107, done=108
  warm_scenario = {
    "schema": "cn_cu_v4_profile_run/v1",
    "workload": "dual_contention",
    "row_key": "dual_contention/N4_dual",
    "row": "N4_dual",
    "variant": "N4",
    "target": "cu_c2_n4",
    "temperature": "warm",
    "provider_kind": "cu_v4_n4",
    "expected_program_epoch": 0,
  }
  _write_formal_synthetic_boundary(
    passive,
    elf_shas=elf_shas,
    last_edge=130,
    scenario=warm_scenario,
    program_epoch=0,
    tasks_spec=[
      {
        "ctx_slot": 0,
        "ctx_generation": 0,
        "dispatch_ordinal": 0,
        "enqueue_edge": 2,
        "commit_edge": 5,
        "final_edge": 18,
        "write_ack_edge": 42,
        "output_ready_edge": 44,
        "retire_edge": 46,
        "done_edge": 47,
        "io_bytes": 16,
      },
      {
        "ctx_slot": 0,
        "ctx_generation": 3,
        "dispatch_ordinal": 1,
        "enqueue_edge": 48,
        "commit_edge": 51,
        "final_edge": 58,
        "write_ack_edge": 90,
        "output_ready_edge": 93,
        "retire_edge": 95,
        "done_edge": 96,
        "io_bytes": 16,
      },
      {
        "ctx_slot": 1,
        "ctx_generation": 2,
        "dispatch_ordinal": 2,
        "enqueue_edge": 50,
        "commit_edge": 66,
        "final_edge": 73,
        "write_ack_edge": 110,
        "output_ready_edge": 113,
        "retire_edge": 115,
        "done_edge": 116,
        "io_bytes": 16,
      },
    ],
  )
  # Decoy filename must NOT affect formal R30 warm-prime detection
  (cap_dir / "prime_p0.bin").write_bytes(b"decoy")
  # Pair retirements.jsonl & uce_issue.jsonl (including ctx0_gen3 issue -> e2_accept -> vme_rt -> retire!)
  _write_jsonl(
    passive / "retirements.jsonl",
    [
      {"edge_ordinal": 15, "lane": 0, "tile": 0, "words": [0, 0, 0, 0, 0x0, _NOP_WORD] + [0] * 10},
      {"edge_ordinal": 56, "lane": 0, "tile": 0, "words": [0, 3, 0, 0, 0x4, _VTFMM_WORD] + [0] * 10},
      {"edge_ordinal": 80, "lane": 0, "tile": 0, "words": [1, 2, 0, 0, 0x1000, _NOP_WORD] + [0] * 10},
    ],
  )
  _write_jsonl(
    passive / "probe/uce_issue.jsonl",
    [
      {"schema": "cn_cu_v4_uce_issue/v1", "instances": 4},
      {
        "seq": 0,
        "edge": 14,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 1,
        "edge": 15,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x0",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x0",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x0",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 2,
        "edge": 54,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x3",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x4",
        "insn_word": hex(_VTFMM_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 3,
        "edge": 55,
        "stage": "e2_accept",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x3",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x4",
        "insn_word": None,
        "parent_tag": hex(gen3_tag),
        "return_source": None,
      },
      {
        "seq": 4,
        "edge": 55,
        "stage": "return",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x3",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": None,
        "insn_word": None,
        "parent_tag": hex(gen3_tag),
        "return_source": "vme_rt",
      },
      {
        "seq": 5,
        "edge": 56,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": "0x3",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x1",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x4",
        "insn_word": hex(_VTFMM_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 6,
        "edge": 79,
        "stage": "issue",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x2",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x2",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {
        "seq": 7,
        "edge": 80,
        "stage": "retire",
        "lane": 0,
        "owner": {
          "tile_id": 0,
          "ctx_slot": 1,
          "ctx_generation": "0x2",
          "task_key": {
            "launch_generation": "0x0",
            "root_launch_generation": "0x0",
            "dispatch_ordinal": "0x2",
            "task_id": "0x0",
            "context_handle": "0x0",
          },
        },
        "op_seq": 0,
        "valid_ready": "11",
        "pc": "0x1000",
        "insn_word": hex(_NOP_WORD),
        "parent_tag": None,
        "return_source": None,
      },
      {"complete": True, "records": 8},
    ],
  )
  ed_p = passive / "edges.jsonl"
  ed_lines = ed_p.read_text(encoding="utf-8").splitlines()
  ed_row = json.dumps(
    {
      "edge": 55,
      "instance": 0,
      "frontend": [
        {
          "stage": "e2",
          "tag": gen3_tag,
          "ctx_slot": 0,
          "pc": 4,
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
  e2_hits = [ev for ev in facts["e2_events"] if ev["tag"] == gen3_tag]
  assert len(e2_hits) == 1 and e2_hits[0]["owner"] == (0, 3), e2_hits
  assert e2_hits[0]["source"] == "edges.frontend.e2+uce_issue.e2_accept"
  ws = facts["window_summary"]
  # R30 assertions: formal priming [enqueue..done], measured [COMMIT..VIS_L2 MEM_RSP ACK] (< RETIRE!),
  # steady_interval=None (NOT context lifecycle overlap), and context_overlap_span separated!
  assert ws["warm_prime_excluded_range"] == [2, 47], ws
  assert ws["measured_main_window"] == [51, 110], ws
  assert ws["measured_main_window_edges"] == 60, ws
  assert ws["steady_interval"] is None, ws
  assert ws["context_overlap_span"] == [66, 90], ws
  lc_by_ow = {lc["owner"]: lc for lc in facts["task_lifecycle"]}
  assert lc_by_ow["ctx1_gen2"]["boundary_remote_ack_edge"] == 110
  assert lc_by_ow["ctx1_gen2"]["retire_edge"] == 115
  assert lc_by_ow["ctx1_gen2"]["boundary_remote_ack_edge"] < lc_by_ow["ctx1_gen2"]["retire_edge"]


def test_bookmark_verifier_rejects_lowbit_gen_spoof_and_instance_mismatch(tmp_path: Path) -> None:
  """D3 regression: _verify_bookmarks rejects 16-bit ctx_generation spoof & wrong instance/track."""
  from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import _verify_bookmarks

  arch_root, _wit_p, _wit_sha, _objdump = _build_synthetic_n4_archive(tmp_path)
  bm_p = arch_root / "derived/bookmarks.json"
  bdoc = json.loads(bm_p.read_text(encoding="utf-8"))
  orig_bm = copy.deepcopy(bdoc["bookmarks"][0])

  # 1. 16-bit low-bit generation spoof: raw_line 2 has ctx0_gen0; ctx0_gen65536 MUST FAIL!
  bm_spoof = {**orig_bm, "owner": "ctx0_gen65536"}
  bm_p.write_text(json.dumps({"bookmarks": [bm_spoof]}, indent=2) + "\n", encoding="utf-8")
  _, errs_gen = _verify_bookmarks(arch_root, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert any(
    v == "FAIL" and "owner ctx0_gen65536 != raw_line 2 owner ctx0_gen0" in m for v, m in errs_gen
  ), errs_gen

  # 2. Wrong instance/track on per-instance stream row (raw_line 2 is instance=0) -> FAIL!
  bm_inst = {
    **orig_bm,
    "bookmark": "LMD/1",
    "family": "LMD/1",
    "owner": "ctx0_gen0",
    "instance": 1,
    "track": "VME 1 / L,M,D",
  }
  bm_p.write_text(json.dumps({"bookmarks": [bm_inst]}, indent=2) + "\n", encoding="utf-8")
  _, errs_inst = _verify_bookmarks(arch_root, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert any(v == "FAIL" and "instance 1 != raw_line 2 instance 0" in m for v, m in errs_inst), errs_inst
