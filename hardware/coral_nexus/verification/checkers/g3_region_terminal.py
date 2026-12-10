"""C053 / W3-05 G3 region, numeric, dual-context lease & terminal checker (`cn verify`).

Independently verifies a C053 aggregated `cs1_manifest.json` (`g3_runs` section) when invoked
from `hardware/coral_nexus/verification/checkers/c4_numeric.py:verify_manifest`:
  1. Re-hashes `matrix_ref` (`matrix_sha256`), every run's committed scenario YAML
     (`scenario_sha256`), and every declared evidence artifact (fail-closed on missing, drifted,
     tampered, or duplicate `run_dir` entries, missing subcases, or `incomplete.json`).
  2. Verifies strict 1-to-1 run identity (`manifest.json` case/mode/package_dir/library_sha256)
     and independently checks pinned expected `output.bin` SHA-256 across ALL VME, RVV,
     softmax/norm, and recurrence cases (preventing case substitution such as `relu_tail`=`add`).
  3. Re-runs `checkers/runner.py:check_archive` on EVERY trace archive with ZERO negative-run
     exemptions: ALL 40 runs (positive AND negative) MUST satisfy `t_verdict == "PASS"`,
     `g2_pass == True`, `probe_status == "ok"`, `C1=PASS`, `C2=PASS`, `C3=PASS`.
  4. Re-derives C047 bitwise numeric expectations on `w3_vme_malignant_numeric` (never relaxing
     KD-01 max-normal saturation) and `w3_vme_families` (`vme_kernel_scenarios.check_scenario_pins`
     + exact HBM `output.bin` & twin-ledger flags comparison).
  5. Independently parses real passive hardware probe `probe/vme_region_raw.jsonl`
     (`cn_probe_vme_region/v1`) emitted directly from `u_vme_engine.u_lease`, `u_vme_engine.u_mode`,
     and `final_store_visible_q` / `mv_output_ready` — NEVER fabricating `state_free`,
     `region_done`, or `output_committed` from retired `REGION_END`:
     - Positive VME runs: verifies real hardware ordering
       `e1_grant <= e2_accept < end_accept <= state_free < w6_region_done_ack`, zero
       `w6_fail_term_ack`, real output visibility, and passes real events + actual sealed
       `mode_table` (`c048_tm12` for tail, `reference` for full/dual) into `verify_region_sequence`.
     - Dual contention (`dual`): combines both Contexts into ONE `num_contexts=2, num_instances=1`
       oracle check AND asserts strict hardware N=1 lease exclusivity
       (`w6_region_done_ack(first) < e1_grant(second)`) alongside retirement/lifetime overlap.
     - Cancel & missing-mset runs: asserts exact-once `w6_fail_term_ack`, zero
       `w6_region_done_ack`, zero `DONE` completion, zero `VME_DECL_END`, clean `CANCELLED`
       with zero spurious `FAULT_REPORT` (and real DUT `trigger_edge_ordinal`) on cancel, and
       exact `ctx_slot=0, source=8, engine_id=6, F8:PFLT_MISSING_RESTORE_PREAMBLE(25)` on
       missing-mset.
  6. Verifies non-reference `c048_tm12` tail policy activation (`policy_active == 1`,
     `policy_words_handshaken > 0`, `mode_table == "c048_tm12"`).
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]
REPO = H.parents[1]
ORACLE_DIR = H / "verification/oracle"

for _p in (REPO, HERE.parent, ORACLE_DIR):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

import nexus_extend as ne  # noqa: E402
import vme_kernel_scenarios as vme_scen  # noqa: E402
import w3_malignant_scenarios as w3_mal  # noqa: E402

from checkers import runner as trace_runner  # noqa: E402

G3_SUMMARY_SCHEMA = "cn_g3_verdict_summary/v1"
VME_PROBE_SCHEMA = "cn_probe_vme_region/v1"
DEFAULT_MATRIX_PATH = H / "verification/matrix/w3_scenarios.yaml"

# Sealed opcodes from vme_zvt.inc & cn_layout.json.
VTFMM_MASK, VTFMM_MATCH = 0xFE0070FF, 0xF20010F7
VTZERO_MASK, VTZERO_MATCH = 0xFFFFF0FF, 0x43E06057
VTMV_VT_MASK, VTMV_VT_MATCH = 0xFFF0707F, 0x43F06057
VTMV_TV_MASK, VTMV_TV_MATCH = 0xFE00707F, 0x5E006057
CSR_MREGION_START = 1994
CSR_MREGION_END = 1995
CSR_MREGION_FIRST = 1996
CSR_MREGION_CONTINUE = 1997
CSR_MREGION_FINAL = 1998
CSR_TASK_RET = 2003

# NativeRetirement 16-word layout (pipeline_validator/cosim/abi.py:CN_RETIRE_WORD_NAMES).
W_CTX_SLOT = 0
W_CTX_GEN = 1
W_OP_SEQ = 2
W_PC = 4
W_INSN = 5
W_TRAP = 8

# Hardware vme_policy_store.sv constants (FGRP_F8 / PFLT_*).
FGRP_F8 = 8
PFLT_MISSING_RESTORE_PREAMBLE = 25
PFLT_CODE_TO_ORACLE_NAME: dict[int, str] = {
  23: "UNREGISTERED_MODE",
  24: "TRANSITION_NOT_IN_TABLE",
  25: "MISSING_RESTORE_PREAMBLE",
  26: "ILLEGAL_VSET_IN_ASM_BLOCK",
  27: "DISABLED_MODE",
  29: "ILLEGAL_FRM",
  32: "MISSING_RESTORE_PREAMBLE",
}


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_path(raw: str, manifest_dir: Path) -> Path:
  p = Path(raw)
  if p.is_absolute():
    return p
  cand = manifest_dir / p
  if cand.exists():
    return cand
  return REPO / p


def _csrrwi_x0(word: int) -> tuple[int, int] | None:
  if (word & 0x00007FFF) != ((0b101 << 12) | 0x73):
    return None
  csr = (word >> 20) & 0xFFF
  uimm = (word >> 15) & 0x1F
  return csr, uimm


def _is_vset(word: int) -> bool:
  # RVV vsetvli / vsetivli / vsetvl: opcode=0x57, funct3=0b111.
  return (word & 0x707F) == 0x7057


def decode_vme_retirements(retirements_path: Path) -> dict[str, Any]:
  """Decode real retired VME instructions per Context from `retirements.jsonl`."""
  rows: list[dict[str, Any]] = []
  for raw in retirements_path.read_text(encoding="utf-8").splitlines():
    if not raw.strip():
      continue
    rows.append(json.loads(raw))
  rows.sort(key=lambda r: (int(r["edge_ordinal"]), int(r["lane"])))

  per_ctx_ops: dict[int, list[dict[str, Any]]] = {}
  per_ctx_all_edges: dict[int, list[int]] = {}
  per_ctx_tile_edges: dict[int, list[int]] = {}
  per_ctx_end_edges: dict[int, list[int]] = {}
  per_ctx_start_edges: dict[int, list[int]] = {}
  per_ctx_traps: dict[int, list[dict[str, Any]]] = {}
  per_ctx_vset_edges: dict[int, list[int]] = {}
  total_retires = len(rows)

  for row in rows:
    words = row["words"]
    ctx = int(words[W_CTX_SLOT])
    edge = int(row["edge_ordinal"])
    word = int(words[W_INSN])
    trap = int(words[W_TRAP])
    op_seq = int(words[W_OP_SEQ])
    pc = int(words[W_PC])
    per_ctx_all_edges.setdefault(ctx, []).append(edge)
    if trap:
      per_ctx_traps.setdefault(ctx, []).append(
        {"edge": edge, "op_seq": op_seq, "pc": pc, "word": word}
      )
      if (word & VTFMM_MASK) == VTFMM_MATCH:
        per_ctx_ops.setdefault(ctx, []).append(
          {"kind": "VTFMM_ALT_TRAPPED", "tile_idx": (word >> 8) & 0xF, "edge": edge, "op_seq": op_seq}
        )
      continue

    csr_info = _csrrwi_x0(word)
    op: dict[str, Any] | None = None
    if csr_info is not None:
      csr, uimm = csr_info
      if csr == CSR_MREGION_START:
        op = {"kind": "REGION_START", "chain_id": uimm, "edge": edge}
        per_ctx_start_edges.setdefault(ctx, []).append(edge)
      elif csr == CSR_MREGION_END:
        op = {"kind": "REGION_END", "chain_id": uimm, "edge": edge}
        per_ctx_end_edges.setdefault(ctx, []).append(edge)
      elif csr == CSR_MREGION_FIRST:
        op = {"kind": "CHAIN_FIRST", "chain_id": uimm, "edge": edge}
      elif csr == CSR_MREGION_CONTINUE:
        op = {"kind": "CHAIN_CONTINUE", "chain_id": uimm, "edge": edge}
      elif csr == CSR_MREGION_FINAL:
        op = {"kind": "CHAIN_FINAL", "chain_id": uimm, "edge": edge}
      elif csr == CSR_TASK_RET:
        op = {"kind": "TASK_RET", "edge": edge}
    elif (word & VTZERO_MASK) == VTZERO_MATCH:
      op = {"kind": "VTZERO", "tile_idx": (word >> 8) & 0xF, "edge": edge}
      per_ctx_tile_edges.setdefault(ctx, []).append(edge)
    elif (word & VTFMM_MASK) == VTFMM_MATCH:
      op = {"kind": "VTFMM_ALT", "tile_idx": (word >> 8) & 0xF, "edge": edge}
      per_ctx_tile_edges.setdefault(ctx, []).append(edge)
    elif (word & VTMV_VT_MASK) == VTMV_VT_MATCH:
      op = {"kind": "VTMV_V_T", "tile_idx": 0, "edge": edge}
      per_ctx_tile_edges.setdefault(ctx, []).append(edge)
    elif (word & VTMV_TV_MASK) == VTMV_TV_MATCH:
      op = {"kind": "VTMV_T_V", "tile_idx": 0, "edge": edge}
      per_ctx_tile_edges.setdefault(ctx, []).append(edge)
    elif _is_vset(word):
      per_ctx_vset_edges.setdefault(ctx, []).append(edge)
    if op is not None:
      per_ctx_ops.setdefault(ctx, []).append(op)

  return {
    "total_retires": total_retires,
    "per_ctx_ops": per_ctx_ops,
    "per_ctx_all_edges": per_ctx_all_edges,
    "per_ctx_tile_edges": per_ctx_tile_edges,
    "per_ctx_start_edges": per_ctx_start_edges,
    "per_ctx_end_edges": per_ctx_end_edges,
    "per_ctx_traps": per_ctx_traps,
    "per_ctx_vset_edges": per_ctx_vset_edges,
  }


def parse_vme_region_probe(probe_path: Path) -> tuple[dict[str, Any] | None, list[str]]:
  """Parse and validate `probe/vme_region_raw.jsonl` (`cn_probe_vme_region/v1`) fail-closed."""
  if not probe_path.is_file():
    return None, [f"missing passive VME region probe: {probe_path}"]
  lines = [ln for ln in probe_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
  if len(lines) < 2:
    return None, [f"{probe_path}: truncated VME region probe ({len(lines)} lines)"]
  try:
    header = json.loads(lines[0])
    trailer = json.loads(lines[-1])
  except json.JSONDecodeError as exc:
    return None, [f"{probe_path}: malformed JSON header/trailer: {exc}"]

  errors: list[str] = []
  if header.get("schema") != VME_PROBE_SCHEMA:
    errors.append(f"{probe_path}: schema={header.get('schema')!r} != {VME_PROBE_SCHEMA!r}")
  if trailer.get("event") != "end" or trailer.get("complete") is not True:
    errors.append(f"{probe_path}: missing completion trailer")
  if int(trailer.get("records", -1)) != len(lines):
    errors.append(f"{probe_path}: trailer records={trailer.get('records')} != line_count={len(lines)}")

  events: list[dict[str, Any]] = []
  by_ctx: dict[int, list[dict[str, Any]]] = {}
  inst_states: list[dict[str, Any]] = []
  last_edge = -1
  for idx, raw in enumerate(lines[1:-1], start=2):
    try:
      rec = json.loads(raw)
    except json.JSONDecodeError as exc:
      errors.append(f"{probe_path}:{idx}: malformed JSON: {exc}")
      continue
    edge = int(rec.get("edge", -1))
    if edge < last_edge:
      errors.append(f"{probe_path}:{idx}: non-monotonic edge {edge} < {last_edge}")
    last_edge = edge
    events.append(rec)
    if rec.get("event") == "vme_inst_state":
      inst_states.append(rec)
    elif "ctx" in rec:
      by_ctx.setdefault(int(rec["ctx"]), []).append(rec)

  if errors:
    return None, errors
  return {
    "header": header,
    "trailer": trailer,
    "events": events,
    "by_ctx": by_ctx,
    "inst_states": inst_states,
  }, []


def _ctx_probe_events(probe: Mapping[str, Any], ctx: int, name: str) -> list[dict[str, Any]]:
  return [ev for ev in (probe["by_ctx"].get(ctx) or []) if ev.get("event") == name]


def _seed_mode_for_table(mode_table: str) -> str:
  return "FP32-TAIL" if mode_table == "c048_tm12" else "FP32-MAC"


def build_region_oracle_events_from_probe(
  decoded: Mapping[str, Any],
  probe: Mapping[str, Any],
  *,
  expected_contexts: Sequence[int],
  mode_table: str = "reference",
) -> list[dict[str, Any]]:
  """Build `verify_region_sequence` events grounded strictly in REAL hardware probe & retirements.

  Never fabricates `e1_request`, `e2_consume`, `state_free`, `region_done`, or `output_committed`
  from a retired `REGION_END`: each release/handshake event is emitted ONLY when observed in
  `probe/vme_region_raw.jsonl`, in the exact relative order observed on the DUT.
  """
  seed_mode = _seed_mode_for_table(mode_table)

  def _build_ctx_stream(ctx: int) -> tuple[int, list[dict[str, Any]]]:
    ops = decoded["per_ctx_ops"].get(ctx, [])
    grants = _ctx_probe_events(probe, ctx, "e1_grant") + _ctx_probe_events(probe, ctx, "wake_pulse")
    grants.sort(key=lambda r: int(r["edge"]))
    parks = _ctx_probe_events(probe, ctx, "e1_park")
    e2s = _ctx_probe_events(probe, ctx, "e2_accept")
    ends = _ctx_probe_events(probe, ctx, "end_accept")
    sfrees = _ctx_probe_events(probe, ctx, "state_free")
    rdones = _ctx_probe_events(probe, ctx, "w6_region_done_ack")
    fails = _ctx_probe_events(probe, ctx, "w6_fail_term_ack")
    df_faults = _ctx_probe_events(probe, ctx, "df_fault_pulse")
    fsv = _ctx_probe_events(probe, ctx, "final_store_visible")
    mvor = _ctx_probe_events(probe, ctx, "mv_output_ready")
    output_committed_hw = bool(fsv or mvor)
    has_grant_or_park = bool(grants or parks)
    has_e2 = bool(e2s)

    first_grant_edge = int(grants[0]["edge"]) if grants else (1 << 60)
    evs: list[dict[str, Any]] = []
    mode_initialized = False
    pending_decl: str | None = None
    saw_vset_cleared = False
    vset_edges = list(decoded.get("per_ctx_vset_edges", {}).get(ctx) or [])

    for op in ops:
      kind = str(op["kind"])
      op_edge = int(op.get("edge", 0))
      if kind == "REGION_START":
        evs.append({"op": "csrw_decl", "ctx": ctx, "kind": "REGION_START"})
        if has_grant_or_park:
          evs.append({"op": "e1_request", "ctx": ctx})
        pending_decl = "REGION_START"
      elif kind == "VTZERO":
        if not mode_initialized:
          evs.append({"op": "mode", "ctx": ctx, "target_mode": seed_mode, "is_restore": True})
          mode_initialized = True
        t = int(op.get("tile_idx", 0))
        if has_e2:
          evs.append({"op": "e2_consume", "ctx": ctx, "op_class": "vtzero", "dst_tiles": [t]})
          pending_decl = None
        evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtzero", "tile_idx": t})
      elif kind in ("CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL"):
        evs.append(
          {"op": "csrw_decl", "ctx": ctx, "kind": kind, "chain_id": int(op.get("chain_id", 0))}
        )
        pending_decl = kind
      elif kind == "VTFMM_ALT":
        t = int(op.get("tile_idx", 0))
        if pending_decl == "REGION_START" and has_e2:
          evs.append({"op": "e2_consume", "ctx": ctx, "op_class": "vtfmm", "dst_tiles": [t]})
          pending_decl = None
          evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtfmm", "tile_idx": t})
        else:
          evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtfmm", "tile_idx": t})
          if pending_decl is not None and has_e2:
            evs.append({"op": "e2_consume", "ctx": ctx, "op_class": "vtfmm", "dst_tiles": [t]})
            pending_decl = None
      elif kind == "VTFMM_ALT_TRAPPED":
        # Real trapped VTFMM (e.g. missing mset restore preamble after inter-block vset*).
        if mode_initialized and not saw_vset_cleared and any(ve < op_edge for ve in vset_edges):
          evs.append({"op": "mode", "ctx": ctx, "target_mode": "CLEARED", "is_vset": True})
          saw_vset_cleared = True
        t = int(op.get("tile_idx", 0))
        evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtfmm", "tile_idx": t})
      elif kind == "VTMV_V_T":
        evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtmv.v.t", "tile_idx": 0})
      elif kind == "VTMV_T_V":
        t = int(op.get("tile_idx", 0))
        if pending_decl is not None and has_e2:
          evs.append({"op": "e2_consume", "ctx": ctx, "op_class": "vtmv.t.v", "dst_tiles": [t]})
          pending_decl = None
        evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtmv.t.v", "tile_idx": t})
      elif kind == "REGION_END":
        evs.append({"op": "csrw_decl", "ctx": ctx, "kind": "REGION_END"})
        if ends:
          evs.append(
            {
              "op": "e2_consume",
              "ctx": ctx,
              "op_class": "end",
              "output_committed": output_committed_hw,
            }
          )
          pending_decl = None
        # Emit state_free & region_done STRICTLY in their real hardware edge order,
        # and NEVER fabricate either event if absent from vme_region_raw.jsonl!
        release_hw: list[tuple[int, int, str]] = []
        for sf in sfrees:
          release_hw.append((int(sf["edge"]), 0, "state_free"))
        for rd in rdones:
          release_hw.append((int(rd["edge"]), 1, "region_done"))
        release_hw.sort()
        for _edge, _tie, ev_op in release_hw:
          evs.append({"op": ev_op, "ctx": ctx})
      elif kind == "TASK_RET":
        evs.append({"op": "task_exit", "ctx": ctx})

    if df_faults and not any(op.get("kind") == "VTFMM_ALT_TRAPPED" for op in ops):
      # If hardware observed an F8 missing-restore fault without a trapped retire lane,
      # surface it via CLEARED + tile_op so the oracle never silently passes.
      if mode_initialized and not saw_vset_cleared:
        evs.append({"op": "mode", "ctx": ctx, "target_mode": "CLEARED", "is_vset": True})
      evs.append({"op": "tile_op", "ctx": ctx, "op_name": "vtfmm", "tile_idx": 0})
    if fails and not rdones and not df_faults:
      evs.append({"op": "redirect_or_cancel", "ctx": ctx})
    return first_grant_edge, evs

  per_ctx_built: list[tuple[int, int, list[dict[str, Any]]]] = []
  for ctx in expected_contexts:
    g_edge, evs = _build_ctx_stream(ctx)
    per_ctx_built.append((g_edge, ctx, evs))

  # Order contexts by real hardware grant edge so dual-Context N=1 runs execute winner -> release -> loser.
  per_ctx_built.sort(key=lambda item: (item[0], item[1]))
  if len(per_ctx_built) == 2:
    (_, c_first, evs_first), (_, c_second, evs_second) = per_ctx_built
    # If the second Context genuinely parked on hardware while the first held the N=1 instance,
    # interleave its REGION_START + e1_request before the winner's region_done so the oracle
    # exercises real E1 park -> W6 region_done -> FIFO wake!
    second_parks = _ctx_probe_events(probe, c_second, "e1_park")
    first_rdones = _ctx_probe_events(probe, c_first, "w6_region_done_ack")
    if (
      second_parks
      and first_rdones
      and int(second_parks[0]["edge"]) < int(first_rdones[0]["edge"])
      and len(evs_second) >= 2
      and evs_second[0].get("op") == "csrw_decl"
      and evs_second[1].get("op") == "e1_request"
    ):
      rdone_idx = next(
        (i for i, e in enumerate(evs_first) if e.get("op") == "region_done"),
        len(evs_first),
      )
      combined = evs_first[:rdone_idx] + evs_second[:2] + evs_first[rdone_idx:] + evs_second[2:]
      return combined

  merged: list[dict[str, Any]] = []
  for _, _, evs in per_ctx_built:
    merged.extend(evs)
  return merged


def verify_vme_region_probe_and_retirements(
  run_dir: Path,
  *,
  expected_contexts: Sequence[int],
  mode_table: str = "reference",
  expect_mode: str = "positive",
) -> list[str]:
  """Verify real hardware VME region handshakes (`probe/vme_region_raw.jsonl`) & C047 region FSM."""
  errors: list[str] = []
  probe_path = run_dir / "probe/vme_region_raw.jsonl"
  probe, probe_errs = parse_vme_region_probe(probe_path)
  if probe_errs or probe is None:
    return probe_errs or [f"failed to parse {probe_path}"]

  retirements_path = run_dir / "retirements.jsonl"
  decoded = decode_vme_retirements(retirements_path)

  if expect_mode == "pre_install_fault":
    # Install failed before launch: zero region handshakes allowed.
    for ev_name in ("e1_grant", "e2_accept", "w6_region_done_ack", "w6_fail_term_ack"):
      found = [e for e in probe["events"] if e.get("event") == ev_name]
      if found:
        errors.append(f"pre-install fault run had unexpected {ev_name} hardware event(s)")
    return errors

  if expect_mode in ("cancel", "missing_mset"):
    c = 0
    grants = sorted(
      _ctx_probe_events(probe, c, "e1_grant") + _ctx_probe_events(probe, c, "wake_pulse"),
      key=lambda r: int(r["edge"]),
    )
    e2s = _ctx_probe_events(probe, c, "e2_accept")
    rdones = _ctx_probe_events(probe, c, "w6_region_done_ack")
    fails = _ctx_probe_events(probe, c, "w6_fail_term_ack")
    fsv = _ctx_probe_events(probe, c, "final_store_visible")
    mvor = _ctx_probe_events(probe, c, "mv_output_ready")
    df_faults = _ctx_probe_events(probe, c, "df_fault_pulse")

    if not grants or not e2s:
      errors.append(
        f"negative VME run missing active region entry before abort (grants={len(grants)}, e2={len(e2s)})"
      )
    if len(rdones) != 0:
      errors.append(f"negative VME run emitted {len(rdones)} spurious w6_region_done_ack(s)")
    if len(fails) != 1:
      errors.append(f"negative VME run expected exact-once w6_fail_term_ack, got {len(fails)}")
    elif grants and e2s and not (int(grants[0]["edge"]) <= int(e2s[0]["edge"]) < int(fails[0]["edge"])):
      errors.append(
        f"negative VME fail_term ordering violated: grant={grants[0]['edge']} "
        f"e2={e2s[0]['edge']} fail_ack={fails[0]['edge']}"
      )
    if fsv or mvor:
      errors.append(
        "negative VME run committed output unexpectedly "
        f"(final_store_visible={len(fsv)}, mv_output_ready={len(mvor)})"
      )
    if expect_mode == "missing_mset":
      if not df_faults:
        errors.append("missing_mset run missing hardware df_fault_pulse in vme_region_raw.jsonl")
      else:
        f0 = df_faults[0]
        got_fg = int(f0.get("fault_group", -1))
        got_fc = int(f0.get("fault_code", -1))
        if got_fg != FGRP_F8 or got_fc != PFLT_MISSING_RESTORE_PREAMBLE:
          errors.append(
            f"missing_mset hardware df_fault_pulse mismatch: got group={got_fg} "
            f"code={got_fc}, expected F8({FGRP_F8}):"
            f"PFLT_MISSING_RESTORE_PREAMBLE({PFLT_MISSING_RESTORE_PREAMBLE})"
          )
        if fails and int(f0["edge"]) >= int(fails[0]["edge"]):
          errors.append(
            f"missing_mset df_fault_pulse edge {f0['edge']} not before "
            f"w6_fail_term_ack edge {fails[0]['edge']}"
          )
      # Confirm independent C047 oracle also rejects this exact real trace with MISSING_RESTORE_PREAMBLE.
      events = build_region_oracle_events_from_probe(
        decoded, probe, expected_contexts=(0,), mode_table=mode_table
      )
      res = ne.verify_region_sequence(
        events, num_contexts=1, num_instances=1, policy_tables={0: mode_table}
      )
      if res.get("passed") or (res.get("fault") or {}).get("code") != "MISSING_RESTORE_PREAMBLE":
        errors.append(f"missing_mset oracle mismatch: {res}")
    return errors

  # Positive VME run: check real hardware partial order per expected Context.
  hw_intervals: dict[int, tuple[int, int]] = {}
  hw_region_ids: dict[int, set[int]] = {}
  for ctx in expected_contexts:
    ops = decoded["per_ctx_ops"].get(ctx, [])
    if not ops:
      errors.append(f"ctx{ctx}: no retired VME region operations observed")
      continue
    grants = sorted(
      _ctx_probe_events(probe, ctx, "e1_grant") + _ctx_probe_events(probe, ctx, "wake_pulse"),
      key=lambda r: int(r["edge"]),
    )
    e2s = _ctx_probe_events(probe, ctx, "e2_accept")
    settles = _ctx_probe_events(probe, ctx, "op_settle")
    ends = _ctx_probe_events(probe, ctx, "end_accept")
    sfrees = _ctx_probe_events(probe, ctx, "state_free")
    rdones = _ctx_probe_events(probe, ctx, "w6_region_done_ack")
    fails = _ctx_probe_events(probe, ctx, "w6_fail_term_ack")
    df_faults = _ctx_probe_events(probe, ctx, "df_fault_pulse")
    fsv = _ctx_probe_events(probe, ctx, "final_store_visible")
    mvor = _ctx_probe_events(probe, ctx, "mv_output_ready")

    if not grants:
      errors.append(f"ctx{ctx}: missing hardware e1_grant/wake_pulse in vme_region_raw.jsonl")
    if not e2s:
      errors.append(f"ctx{ctx}: missing hardware e2_accept in vme_region_raw.jsonl")
    if not settles:
      errors.append(f"ctx{ctx}: missing hardware op_settle in vme_region_raw.jsonl")
    if len(ends) != 1:
      errors.append(f"ctx{ctx}: expected exact 1 hardware end_accept, got {len(ends)}")
    if len(sfrees) != 1:
      errors.append(f"ctx{ctx}: expected exact 1 hardware state_free, got {len(sfrees)}")
    if len(rdones) != 1:
      errors.append(f"ctx{ctx}: expected exact 1 hardware w6_region_done_ack, got {len(rdones)}")
    if fails:
      errors.append(f"ctx{ctx}: positive run emitted {len(fails)} w6_fail_term_ack(s)")
    if df_faults:
      errors.append(f"ctx{ctx}: positive run emitted {len(df_faults)} df_fault_pulse(s)")
    if not fsv and not mvor:
      errors.append(f"ctx{ctx}: missing hardware output visibility (final_store_visible / mv_output_ready)")
    if fsv and mvor and int(fsv[0]["edge"]) > int(mvor[0]["edge"]):
      errors.append(
        f"ctx{ctx}: final_store_visible edge {fsv[0]['edge']} after mv_output_ready edge {mvor[0]['edge']}"
      )

    if grants and e2s and len(ends) == 1 and len(sfrees) == 1 and len(rdones) == 1:
      t_grant = int(grants[0]["edge"])
      t_e2_first = int(e2s[0]["edge"])
      t_e2_last = int(e2s[-1]["edge"])
      t_end = int(ends[0]["edge"])
      t_sfree = int(sfrees[0]["edge"])
      t_rdone = int(rdones[0]["edge"])
      if not (t_grant <= t_e2_first <= t_e2_last < t_end <= t_sfree < t_rdone):
        errors.append(
          f"ctx{ctx}: T-62 hardware partial order violated: grant={t_grant} e2=[{t_e2_first},{t_e2_last}] "
          f"end={t_end} state_free={t_sfree} w6_region_done_ack={t_rdone}"
        )
      hw_intervals[ctx] = (t_grant, t_rdone)
      hw_region_ids[ctx] = {int(rdones[0].get("region_id", 0))}

    tile_edges = decoded["per_ctx_tile_edges"].get(ctx, [])
    end_edges = decoded["per_ctx_end_edges"].get(ctx, [])
    if not tile_edges or len(end_edges) != 1:
      errors.append(
        f"ctx{ctx}: expected >=1 retired tile touch and exact 1 REGION_END, "
        f"got tile_touches={len(tile_edges)} ends={len(end_edges)}"
      )

  # Run independent C047 region FSM oracle on real hardware-grounded events with ACTUAL policy table.
  num_ctx = max(int(c) for c in expected_contexts) + 1
  pol_map = {int(c): mode_table for c in range(num_ctx)}
  events = build_region_oracle_events_from_probe(
    decoded, probe, expected_contexts=expected_contexts, mode_table=mode_table
  )
  res = ne.verify_region_sequence(events, num_contexts=num_ctx, num_instances=1, policy_tables=pol_map)
  if not res["passed"]:
    fault = res.get("fault") or {}
    errors.append(
      f"T-62 hardware-grounded region oracle violated ({mode_table}): "
      f"{fault.get('group')}:{fault.get('code')} ({fault.get('detail')})"
    )

  # Strict hardware N=1 exclusivity check for dual-Context contention.
  if len(expected_contexts) == 2 and all(c in hw_intervals for c in expected_contexts):
    c0, c1 = expected_contexts[0], expected_contexts[1]
    g0, r0 = hw_intervals[c0]
    g1, r1 = hw_intervals[c1]
    if max(g0, g1) <= min(r0, r1):
      errors.append(
        f"T-68 N=1 hardware lease overlap detected: ctx{c0}=[{g0},{r0}] intersects ctx{c1}=[{g1},{r1}]"
      )
    if hw_region_ids[c0] & hw_region_ids[c1]:
      errors.append(f"T-68 dual-Context shared region_id: {hw_region_ids[c0]} vs {hw_region_ids[c1]}")
    all0 = decoded["per_ctx_all_edges"].get(c0, [])
    all1 = decoded["per_ctx_all_edges"].get(c1, [])
    if not all0 or not all1 or max(min(all0), min(all1)) > min(max(all0), max(all1)):
      errors.append("T-68 dual-Context retirement windows did not overlap")

  return errors


def _load_smoke_oracle_expectations(oracle_rel: str) -> dict[str, dict[str, Any]]:
  """Load pinned expected output SHA-256 & byte length from an RVV/softmax/recurrence smoke YAML."""
  p = REPO / oracle_rel
  if not p.is_file():
    return {}
  doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
  out: dict[str, dict[str, Any]] = {}
  for case in doc.get("cases") or []:
    name = str(case.get("name", ""))
    exp = case.get("expect") or {}
    if name and isinstance(exp, Mapping):
      out[name] = {
        "output_sha256": str((exp.get("output") or {}).get("sha256", "")),
        "output_bytes": int((exp.get("output") or {}).get("bytes", -1)),
        "kernel": str(case.get("kernel", "")),
        "package_dir": str(case.get("package_dir", "")),
      }
  return out


def _extract_run_scenario_sha(run_manifest: Mapping[str, Any]) -> str | None:
  if isinstance(run_manifest.get("scenario_sha256"), str):
    return str(run_manifest["scenario_sha256"])
  scen_obj = run_manifest.get("scenario")
  if isinstance(scen_obj, Mapping) and isinstance(scen_obj.get("sha256"), str):
    return str(scen_obj["sha256"])
  return None


def _extract_run_library_sha(run_manifest: Mapping[str, Any]) -> str | None:
  if isinstance(run_manifest.get("library_sha256"), str):
    return str(run_manifest["library_sha256"])
  lib_obj = run_manifest.get("library")
  if isinstance(lib_obj, Mapping) and isinstance(lib_obj.get("sha256"), str):
    return str(lib_obj["sha256"])
  return None


def _verify_run_identity(
  sname: str,
  sub_name: str,
  scen: Mapping[str, Any],
  sub: Mapping[str, Any],
  run_manifest: Mapping[str, Any],
  report: Mapping[str, Any],
) -> list[str]:
  """Verify strict 1-to-1 run identity against matrix slot and committed scenario YAML (R4 & R6)."""
  errs: list[str] = []
  scen_path = REPO / str(scen["path"])
  if not scen_path.is_file():
    errs.append(f"committed scenario file missing: {scen['path']}")
  else:
    want_scen_sha = _sha256_file(scen_path)
    got_scen_sha = _extract_run_scenario_sha(run_manifest)
    if got_scen_sha != want_scen_sha:
      errs.append(
        f"SCENARIO_HASH_MISMATCH: run manifest scenario_sha256={got_scen_sha} "
        f"!= {want_scen_sha} ({scen['path']})"
      )

  if sname in (
    "w3_vme_families",
    "w3_vme_malignant_numeric",
    "w3_rvv_families",
    "w3_softmax_norm_families",
    "w3_recurrence_families",
  ):
    if str(run_manifest.get("case", "")) != sub_name:
      errs.append(
        f"RUN_IDENTITY_MISMATCH: manifest.case={run_manifest.get('case')!r} "
        f"!= expected subcase {sub_name!r}"
      )
  elif sname == "w3_vme_dual_contention":
    if str(run_manifest.get("mode", "")) != sub_name or str(report.get("mode", "")) != sub_name:
      errs.append(
        f"RUN_IDENTITY_MISMATCH: dual mode manifest={run_manifest.get('mode')!r} "
        f"report={report.get('mode')!r} != {sub_name!r}"
      )
  elif sname in ("w3_vme_cancel", "w3_vme_bad_digest_fault", "w3_vme_missing_mset_fault"):
    if str(run_manifest.get("case", "")) != sname:
      errs.append(f"RUN_IDENTITY_MISMATCH: manifest.case={run_manifest.get('case')!r} != {sname!r}")
    if str(run_manifest.get("package_dir", "")) != str(sub["package_dir"]):
      errs.append(
        f"RUN_IDENTITY_MISMATCH: manifest.package_dir={run_manifest.get('package_dir')!r} "
        f"!= {sub['package_dir']!r}"
      )
    if str(run_manifest.get("kind", "")) != str(sub["variant"]):
      errs.append(
        f"RUN_IDENTITY_MISMATCH: manifest.kind={run_manifest.get('kind')!r} != {sub['variant']!r}"
      )
  elif sname in ("w3_scalar_foundation", "w3_scalar_bad_digest_fault"):
    scen_obj = run_manifest.get("scenario")
    got_name = (
      str(scen_obj.get("name", ""))
      if isinstance(scen_obj, Mapping)
      else str(run_manifest.get("case", ""))
    )
    if got_name != sname:
      errs.append(f"RUN_IDENTITY_MISMATCH: scalar scenario name={got_name!r} != {sname!r}")

  if sub.get("mode_table") == "c048_tm12":
    rmt = report.get("mode_table") or run_manifest.get("mode_table")
    if rmt is not None and str(rmt) != "c048_tm12":
      errs.append(f"MODE_TABLE_MISMATCH: observed {rmt!r} != 'c048_tm12'")
  return errs


def _verify_run_seal_and_hashes(
  run_dir: Path, entry: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
  errors: list[str] = []
  if (run_dir / "incomplete.json").exists():
    return None, None, [f"{run_dir}: unexpected incomplete.json present"]
  for fname in ("manifest.json", "report.json", "run_end.json", "retirements.jsonl"):
    p = run_dir / fname
    if not p.is_file():
      errors.append(f"{run_dir}: missing {fname}")
  if errors:
    return None, None, errors

  run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
  run_end = json.loads((run_dir / "run_end.json").read_text(encoding="utf-8"))
  report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
  if run_end.get("controlled_completion") is not True:
    errors.append(f"{run_dir}: run_end.json controlled_completion is not true")
  if run_end.get("manifest_sha256") != _sha256_file(run_dir / "manifest.json"):
    errors.append(f"{run_dir}: run_end.json manifest_sha256 mismatch")
  if run_end.get("report_sha256") != _sha256_file(run_dir / "report.json"):
    errors.append(f"{run_dir}: run_end.json report_sha256 mismatch")

  # Re-hash every file hash pinned by the aggregated manifest entry.
  for rel, want_sha in sorted((entry.get("files_sha256") or {}).items()):
    fp = run_dir / rel
    if not fp.is_file():
      errors.append(f"{run_dir}: missing declared file {rel}")
    elif _sha256_file(fp) != str(want_sha):
      errors.append(f"{run_dir}: HASH_MISMATCH on {rel}")
  return run_manifest, report, errors


def verify_g3_runs(
  manifest: Mapping[str, Any], manifest_dir: Path, out_dir: Path
) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
  """Verify all C053 `g3_runs` entries in `manifest`, writing `g3_verdict_summary.json`."""
  checks: list[dict[str, Any]] = []
  all_ok = True

  matrix_ref = manifest.get("matrix_ref")
  matrix_path = _resolve_path(str(matrix_ref), manifest_dir) if matrix_ref else DEFAULT_MATRIX_PATH
  if not matrix_path.is_file():
    summary = {
      "schema": G3_SUMMARY_SCHEMA,
      "verified": False,
      "reason": f"MISSING_MATRIX:{matrix_path}",
      "runs": [],
    }
    (out_dir / "g3_verdict_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return False, [{"evidence": "g3:matrix", "pass": False, "reason": "MISSING_MATRIX"}], summary

  actual_matrix_sha = _sha256_file(matrix_path)
  want_matrix_sha = manifest.get("matrix_sha256")
  if not want_matrix_sha or str(want_matrix_sha) != actual_matrix_sha:
    all_ok = False
    checks.append(
      {
        "evidence": "g3:matrix_sha256",
        "pass": False,
        "reason": f"MATRIX_HASH_MISMATCH: manifest={want_matrix_sha} actual={actual_matrix_sha}",
      }
    )

  matrix = yaml.safe_load(matrix_path.read_text(encoding="utf-8"))
  g3_runs = list(manifest.get("g3_runs") or [])
  runs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
  for row in g3_runs:
    key = (str(row.get("scenario")), str(row.get("subcase")))
    if key in runs_by_key:
      all_ok = False
      checks.append({"evidence": f"g3:{key[0]}/{key[1]}", "pass": False, "reason": "DUPLICATE_RUN"})
    runs_by_key[key] = row

  # Verify completeness against committed scenario matrix (fail-closed on any missing scenario/subcase).
  expected_keys: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
  for scen in matrix.get("scenarios") or []:
    sname = str(scen["name"])
    for sub in scen.get("subcases") or []:
      sub_name = str(sub["name"])
      expected_keys.append((sname, sub_name, scen, sub))
      if (sname, sub_name) not in runs_by_key:
        all_ok = False
        checks.append(
          {"evidence": f"g3:{sname}/{sub_name}", "pass": False, "reason": "MISSING_SCENARIO_SUBCASE"}
        )

  # Pre-derive C047 oracle references once (independent, zero-DUT-trust).
  malignant_refs = {c.name: c for c in w3_mal.derive_malignant_cases()}
  vme_smoke_path = H / "verification/scenarios/w5_matmul_smoke.yaml"
  vme_family_refs = {c.name: c for c in vme_scen.load_cases(vme_smoke_path)}
  try:
    vme_scen.check_scenario_pins(yaml.safe_load(vme_smoke_path.read_text(encoding="utf-8")))
  except vme_scen.ScenarioError as exc:
    all_ok = False
    checks.append({"evidence": "g3:vme_smoke_pins", "pass": False, "reason": str(exc)})

  mal_yaml = H / "verification/scenarios/w3_vme_malignant_numeric.yaml"
  mal_pin_errs = w3_mal.check_malignant_pins(mal_yaml)
  if mal_pin_errs:
    all_ok = False
    checks.append({"evidence": "g3:malignant_pins", "pass": False, "reason": "; ".join(mal_pin_errs)})

  smoke_oracle_cache: dict[str, dict[str, dict[str, Any]]] = {}
  for s_key in ("w3_rvv_families", "w3_softmax_norm_families", "w3_recurrence_families"):
    for scen in matrix.get("scenarios") or []:
      if str(scen["name"]) == s_key:
        smoke_oracle_cache[s_key] = _load_smoke_oracle_expectations(str(scen["oracle_ref"]))

  run_summaries: list[dict[str, Any]] = []
  seen_run_dirs: dict[Path, str] = {}
  library_shas: set[str] = set()
  c048_tm12_verified = 0
  dual_n1_verified = False
  kd01_hbm_verified = 0
  cancel_verified = False
  runtime_faults_verified = 0

  for sname, sub_name, scen, sub in expected_keys:
    entry = runs_by_key.get((sname, sub_name))
    if entry is None:
      continue
    run_dir = _resolve_path(str(entry["run_dir"]), manifest_dir).resolve()
    sclass = str(scen["class"])
    expected_outcome = str(scen["expected_outcome"])
    label = f"{sname}/{sub_name}" if sub_name != "." else sname

    run_manifest, report, errs = _verify_run_seal_and_hashes(run_dir, entry)
    if run_dir in seen_run_dirs:
      errs.append(f"DUPLICATE_RUN_DIR: {run_dir} already used by {seen_run_dirs[run_dir]}")
    else:
      seen_run_dirs[run_dir] = label

    trace_verdict: str | None = None
    trace_statuses: dict[str, Any] = {}

    if run_manifest is not None and report is not None:
      errs.extend(_verify_run_identity(sname, sub_name, scen, sub, run_manifest, report))
      lib_sha = _extract_run_library_sha(run_manifest)
      if not lib_sha:
        errs.append("missing library_sha256 in run manifest.json")
      else:
        library_shas.add(lib_sha)

      # 1. Independently run C1-C3 trace archive checker on ALL runs (ZERO negative exemptions - R1).
      trace_dir = run_dir / "trace"
      if not (trace_dir / "evidence.json").is_file():
        errs.append("missing trace/evidence.json")
      else:
        trep = trace_runner.check_archive(trace_dir)
        trace_verdict = str(trep.get("t_verdict"))
        trace_statuses = {
          str(row["name"]): row.get("status")
          for row in trep.get("checker") or ()
          if isinstance(row, Mapping) and "name" in row
        }
        if trep.get("rejected_reason") is not None or trep.get("archive_findings"):
          errs.append(f"trace archive integrity rejected: {trep.get('rejected_reason')}")
        if trep.get("probe_status") != "ok":
          errs.append(f"trace probe_status={trep.get('probe_status')!r} != 'ok'")
        if trace_verdict != "PASS" or not trep.get("g2_pass"):
          errs.append(f"trace C1-C3 failed: verdict={trace_verdict} statuses={trace_statuses}")
        for cname in ("C1", "C2", "C3"):
          if trace_statuses.get(cname) != "PASS":
            errs.append(f"trace checker {cname} != PASS ({trace_statuses.get(cname)!r})")

      # 2. Outcome & terminal checks.
      verdict = str(report.get("verdict"))
      if sclass == "positive":
        if verdict != "PASS" or report.get("failures"):
          errs.append(f"positive run verdict={verdict} failures={report.get('failures')}")
        if report.get("unclosed") or report.get("residual_pending"):
          errs.append("positive run left unclosed/residual_pending state")
      else:
        if verdict != expected_outcome:
          errs.append(f"negative run verdict={verdict!r}, expected {expected_outcome!r}")
        if report.get("outcome_satisfied") is not True:
          errs.append("negative run outcome_satisfied is not true")
        if report.get("unclosed") or report.get("residual_pending"):
          errs.append("negative run left unclosed/residual_pending state")
        if sname.startswith("w3_vme_"):
          if int(report.get("retired_end_count", -1)) != 0:
            errs.append(f"spurious VME_DECL_END retired ({report.get('retired_end_count')})")
          tc = list(report.get("task_completion_statuses") or [])
          if "DONE" in tc:
            errs.append(f"negative VME run emitted DONE completion: {tc}")
          if sclass == "negative_cancel":
            cstate = report.get("cancel_state") or {}
            if not cstate.get("issued") or int(report.get("cancel_wire_count", 0)) < 1:
              errs.append("cancel_in_flight did not emit real CANCEL_TASK on wire")
            if tc != ["RESET"]:
              errs.append(f"clean cancel must report sealed C017 ['RESET'], got {tc}")
            if list(report.get("task_completion_fault_refs") or []) != [0]:
              errs.append(
                f"clean cancel must carry first_fault_ref == [0], "
                f"got {report.get('task_completion_fault_refs')}"
              )
            tile_faults = [
              r for r in (report.get("fault_records") or []) if int(r.get("tile_id", -1)) >= 0
            ]
            if int(report.get("fault_report_wire_count", -1)) != 0 or tile_faults:
              errs.append(
                f"spurious tile FAULT_REPORT during clean cancel: "
                f"wire={report.get('fault_report_wire_count')} tile_faults={tile_faults}"
              )
            if int(report.get("vme_results_count", -1)) != 0:
              errs.append(
                f"cancelled task published vme_results_count={report.get('vme_results_count')}"
              )
            trig_edge = cstate.get("trigger_edge_ordinal")
            if not isinstance(trig_edge, int) or trig_edge <= 0:
              errs.append(f"cancel_state missing valid DUT trigger_edge_ordinal: {cstate}")
            else:
              dec = decode_vme_retirements(run_dir / "retirements.jsonl")
              all_edges = set(dec["per_ctx_all_edges"].get(0) or [])
              if trig_edge not in all_edges:
                errs.append(f"cancel trigger_edge_ordinal={trig_edge} not present in retirements.jsonl")
            errs.extend(
              verify_vme_region_probe_and_retirements(
                run_dir, expected_contexts=(0,), mode_table=str(sub.get("mode_table") or "reference"),
                expect_mode="cancel",
              )
            )
            if not errs:
              cancel_verified = True
          elif sname == "w3_vme_missing_mset_fault":
            rc = report.get("reset_closure") or {}
            if not rc.get("reset_completed") or rc.get("residual_after_reset") != []:
              errs.append(f"missing_mset post-reset closure failed: {rc}")
            if int(report.get("fault_report_wire_count", 0)) < 1:
              errs.append("missing_mset missing real FAULT_REPORT on wire")
            frecords = list(report.get("fault_records") or [])
            if not frecords:
              errs.append("missing_mset missing fault_records")
            else:
              fr0 = frecords[0]
              if (
                fr0.get("context_id") != 0
                or fr0.get("severity") != 1
                or fr0.get("source") != 8
                or fr0.get("engine_id") != 6
                or fr0.get("code") != "ENGINE_INTERNAL_FAULT"
              ):
                errs.append(f"missing_mset FAULT_REPORT attribution mismatch: {fr0}")
            errs.extend(
              verify_vme_region_probe_and_retirements(
                run_dir, expected_contexts=(0,), mode_table=str(sub.get("mode_table") or "reference"),
                expect_mode="missing_mset",
              )
            )
            if not errs:
              runtime_faults_verified += 1
          else:  # w3_vme_bad_digest_fault
            rc = report.get("reset_closure") or {}
            if not rc.get("reset_completed") or rc.get("residual_after_reset") != []:
              errs.append(f"bad_digest post-reset closure failed: {rc}")
            if int(report.get("fault_report_wire_count", 0)) < 1:
              errs.append("bad_digest missing real FAULT_REPORT on wire")
            frecords = list(report.get("fault_records") or [])
            if not frecords or frecords[0].get("code") != "INVALID_DESCRIPTOR":
              errs.append(f"bad_digest expected INVALID_DESCRIPTOR, got {frecords}")
            errs.extend(
              verify_vme_region_probe_and_retirements(
                run_dir, expected_contexts=(0,), mode_table=str(sub.get("mode_table") or "reference"),
                expect_mode="pre_install_fault",
              )
            )
            if not errs:
              runtime_faults_verified += 1
        elif sname == "w3_scalar_bad_digest_fault":
          rc = report.get("reset_closure") or {}
          if not rc.get("reset_completed") or rc.get("residual_after_reset") != []:
            errs.append(f"scalar bad-digest post-reset closure failed: {rc}")
          if not errs:
            runtime_faults_verified += 1

      # 3. Independent numeric, hardware region probe, mode-table, T-62 & T-68 checks.
      mt = str(sub.get("mode_table") or "reference")
      if sname == "w3_vme_malignant_numeric":
        ref = malignant_refs[sub_name]
        out_bin = run_dir / "output.bin"
        if not out_bin.is_file():
          errs.append("missing output.bin")
        else:
          actual_bytes = out_bin.read_bytes()
          if actual_bytes != ref.expected_output_bytes:
            errs.append("C047 malignant HBM output.bin bitwise mismatch (KD-01 relaxation forbidden)")
          else:
            n_cols = ref.shapes["n"]
            for cell in ref.kd01_divergent_cells:
              off = (int(cell["row"]) * n_cols + int(cell["col"])) * 2
              got_u16 = int.from_bytes(actual_bytes[off : off + 2], "little")
              if f"{got_u16:04x}" != str(cell["normative_bf16_hex"]):
                errs.append(f"KD-01 cell ({cell['row']},{cell['col']}) mismatch")
            kd01_hbm_verified += 1
        obs_flags = report.get("observed_flags") or {}
        if obs_flags.get("vme") != ref.vme_flags_delta or obs_flags.get("rvv") != ref.rvv_flags_delta:
          errs.append(
            f"malignant flags mismatch: got vme={obs_flags.get('vme')} rvv={obs_flags.get('rvv')}, "
            f"expected vme={ref.vme_flags_delta} rvv={ref.rvv_flags_delta}"
          )
        errs.extend(
          verify_vme_region_probe_and_retirements(
            run_dir, expected_contexts=(0,), mode_table=mt, expect_mode="positive"
          )
        )

      elif sname == "w3_vme_families":
        ref = vme_family_refs[sub_name]
        out_bin = run_dir / "output.bin"
        if not out_bin.is_file() or out_bin.read_bytes() != ref.expected_output_bytes:
          errs.append(f"C047 VME family {sub_name} output.bin bitwise mismatch")
        obs_flags = report.get("observed_flags") or {}
        if obs_flags.get("vme") != ref.vme_flags_delta or obs_flags.get("rvv") != ref.rvv_flags_delta:
          errs.append(f"VME family {sub_name} flags mismatch")
        errs.extend(
          verify_vme_region_probe_and_retirements(
            run_dir, expected_contexts=(0,), mode_table=mt, expect_mode="positive"
          )
        )

      elif sname == "w3_vme_dual_contention":
        ctxs = (0, 1) if sub_name == "dual" else ((1,) if sub_name == "ctx1" else (0,))
        errs.extend(
          verify_vme_region_probe_and_retirements(
            run_dir, expected_contexts=ctxs, mode_table=mt, expect_mode="positive"
          )
        )
        if sub_name == "dual":
          ov = report.get("overlap") or {}
          if not (ov.get("retirements") or {}).get("overlapped") or not ov.get("lifetimes_overlapped"):
            errs.append("dual-Context overlap flags not true")
          if not errs:
            dual_n1_verified = True

      elif sname in smoke_oracle_cache:
        # Independent output SHA-256 & byte-length check for every RVV/softmax/recurrence subcase (R4).
        exp_case = smoke_oracle_cache[sname].get(sub_name)
        if exp_case is None:
          errs.append(f"oracle_ref missing expected case {sub_name!r}")
        else:
          out_bin = run_dir / "output.bin"
          if not out_bin.is_file():
            errs.append("missing output.bin")
          else:
            raw_out = out_bin.read_bytes()
            if exp_case["output_bytes"] >= 0 and len(raw_out) != exp_case["output_bytes"]:
              errs.append(
                f"output.bin length {len(raw_out)} != expected {exp_case['output_bytes']} for {sub_name}"
              )
            got_out_sha = hashlib.sha256(raw_out).hexdigest()
            if exp_case["output_sha256"] and got_out_sha != exp_case["output_sha256"]:
              errs.append(
                f"OUTPUT_ORACLE_MISMATCH for {sub_name}: sha256={got_out_sha} "
                f"!= expected {exp_case['output_sha256']}"
              )

      # 4. Non-reference c048_tm12 tail mode-table activation check.
      if sub.get("mode_table") == "c048_tm12":
        vme_inst = report.get("vme_install") or {}
        if (
          int(vme_inst.get("policy_active", 0)) != 1 or int(vme_inst.get("policy_words_handshaken", 0)) <= 0
        ):
          errs.append(f"c048_tm12 policy activation missing: {vme_inst}")
        else:
          c048_tm12_verified += 1

    ok = len(errs) == 0
    if not ok:
      all_ok = False
    checks.append(
      {
        "evidence": f"g3:{label}",
        "pass": ok,
        "verdict": (report or {}).get("verdict"),
        "trace_verdict": trace_verdict,
        "trace_statuses": trace_statuses,
        "reason": "ok" if ok else "; ".join(errs),
      }
    )
    run_summaries.append(
      {
        "scenario": sname,
        "subcase": sub_name,
        "class": sclass,
        "pass": ok,
        "verdict": (report or {}).get("verdict"),
        "trace_verdict": trace_verdict,
        "trace_statuses": trace_statuses,
        "errors": errs,
      }
    )

  if len(library_shas) != 1:
    all_ok = False
    checks.append(
      {
        "evidence": "g3:invariant:single_library_sha256",
        "pass": False,
        "reason": f"expected 1 consistent library_sha256 across all runs, got {sorted(library_shas)}",
      }
    )

  # Anti-vacuous aggregate assertions.
  for flag_name, cond in (
    ("c048_tm12_non_reference_activated", c048_tm12_verified >= 5),
    ("dual_n1_lease_exclusivity_verified", dual_n1_verified),
    ("kd01_hbm_saturation_verified", kd01_hbm_verified >= 2),
    ("cancel_in_flight_verified", cancel_verified),
    ("runtime_faults_verified", runtime_faults_verified >= 3),
  ):
    if not cond:
      all_ok = False
      checks.append({"evidence": f"g3:invariant:{flag_name}", "pass": False, "reason": "NOT_OBSERVED"})

  summary = {
    "schema": G3_SUMMARY_SCHEMA,
    "verified": all_ok,
    "matrix_sha256": actual_matrix_sha,
    "library_sha256": next(iter(library_shas)) if len(library_shas) == 1 else None,
    "total_runs": len(run_summaries),
    "passed_runs": sum(1 for r in run_summaries if r["pass"]),
    "c048_tm12_verified_count": c048_tm12_verified,
    "dual_n1_verified": dual_n1_verified,
    "kd01_hbm_verified_count": kd01_hbm_verified,
    "cancel_verified": cancel_verified,
    "runtime_faults_verified_count": runtime_faults_verified,
    "runs": run_summaries,
  }
  (out_dir / "g3_verdict_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
  return all_ok, checks, summary
