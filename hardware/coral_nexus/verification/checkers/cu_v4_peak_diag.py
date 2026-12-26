"""V4-26: 100% V4-native pure-offline per-instance peak verifier across N=1..4.

Never imports or calls frozen Route A `cu_peak_check`, `cu_peak_run`, `cu_workload_pe`, or
`cu_n1_pe_check`. Directly enforces:
- Complete 10-instance `peak_q.peer_gate` + `peak_p` cohort timing (BLOCKER-2).
- `held_through_grant`, `held_through_work` (`probe_last_mac_edge <= peer_phase_release_edge`),
  and `companion_vme2_events_during_vme3_burst == 0` on `cu_c2_n4/vme3`.
- Full 5-stream R5 join (`uce_issue.jsonl` + `issue_raw.jsonl` + `edges.jsonl`/`n1_pe.jsonl`
  `frontend` `e2` + PE `compute[]` + `retirements.jsonl`), enforcing
  `issue_edge <= e2_accept_edge <= pe_launch_edge <= retire_edge` across ALL peer, probe-target,
  and probe-companion MAC parents (BLOCKER-2 + CONCERN-3.5).
- Safe `v4_n1` tap reading: NEVER reads `n1_pe.jsonl["chain"]` (CONCERN-1); derives `instance = 0`
  implicitly from `n1_pe.jsonl["frontend"]` (CONCERN-3.5); reads bank/chain attribution from
  `probe/stall_and_am.jsonl`.
- Full-window `cu_perf_work_v2.count_work()` paired with target-instance-only (`vme3`-only on
  `n4/vme3`) `cu_perf_work_v2._saturated_instance()` (BLOCKER-2).
- Deduplicated `(edge, instance)` bitwise-OR `stall_and_am.jsonl` stall bits with explicit
  `stall_scope: "mapped_instance_edges"` and `"unknown_or_ambiguous"` gap classification
  (CONCERN-3).
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import N1_PE_FILE
from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import PEAK_PARENTS, V4PeakCase
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.checkers.rvv_supply_join import _issues as iter_c041_issues
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as perf_work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.package import LoadedPackage

_CLASS_MAC = 5
_STRIPS = perf_work._STRIPS
_SKEW = perf_work._SKEW

# Pre-registered stall priority names from cu_v4_control_and_probe.yaml:128
STALL_BIT_NAMES: tuple[str, ...] = (
  "no_parent",
  "missing_row",
  "am_seed",
  "issue",
  "rs_rob",
  "return",
  "vrf_lsu",
  "bank",
  "mfe",
  "credit",
)


@dataclass(frozen=True, slots=True)
class PeakParentTrace:
  ctx_slot: int
  ctx_generation: int
  op_seq: int
  tag: int
  instance: int
  issue_edge: int
  c041_issue_edge: int
  e2_accept_edge: int
  pe_launch_edge: int
  retire_edge: int
  pc: int


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing required peak stream: {path.name}")
  rows: list[dict[str, Any]] = []
  with path.open("r", encoding="utf-8") as fh:
    for line in fh:
      s = line.strip()
      if s:
        rows.append(json.loads(s))
  return rows


def _check_v4_stream_envelope(rows: list[dict[str, Any]], stream_name: str) -> list[dict[str, Any]]:
  if len(rows) < 2 or "schema" not in rows[0] or rows[-1].get("complete") is not True:
    raise CaptureError("INCOMPLETE", f"{stream_name}: missing header or complete trailer")
  trailer = rows[-1]
  if trailer.get("overflow") is not False:
    raise CaptureError("INCOMPLETE", f"{stream_name}: stream overflowed")
  body = rows[1:-1]
  if int(trailer.get("records", -1)) != len(body):
    raise CaptureError("INCOMPLETE", f"{stream_name}: trailer record count mismatch")
  return body


def deduplicate_stall_bits(
  stall_rows: Sequence[Mapping[str, Any]],
  *,
  edge_range: tuple[int, int] | None = None,
  instance_filter: int | None = None,
) -> dict[str, Any]:
  """Deduplicate stall_and_am.jsonl stall_bits per (edge, instance) via set-union / bitwise OR.

  Never sums repeated rows emitted on multi-event edges and never sums overlapping stall types.
  """
  by_edge_inst: dict[tuple[int, int], set[str]] = defaultdict(set)
  for row in stall_rows:
    edge = int(row["edge"])
    inst = int(row["instance"])
    if edge_range is not None and not (edge_range[0] <= edge <= edge_range[1]):
      continue
    if instance_filter is not None and inst != instance_filter:
      continue
    bits = row.get("stall_bits") or ()
    for b in bits:
      if b not in STALL_BIT_NAMES:
        raise CaptureError("input_error", f"unknown stall bit {b!r}")
      by_edge_inst[(edge, inst)].add(str(b))

  per_bit_edges: dict[str, set[tuple[int, int]]] = {b: set() for b in STALL_BIT_NAMES}
  union_edges: set[tuple[int, int]] = set()
  for key, bits in by_edge_inst.items():
    if bits:
      union_edges.add(key)
      for b in bits:
        per_bit_edges[b].add(key)
  return {
    "stall_scope": "mapped_instance_edges",
    "per_bit_edge_counts": {b: len(per_bit_edges[b]) for b in STALL_BIT_NAMES},
    "stall_union_edges": len(union_edges),
    "never_sum_overlapping_waits": True,
    "_by_edge_inst": {k: sorted(v) for k, v in by_edge_inst.items() if v},
  }


def classify_peak_gap(stall_dedup: Mapping[str, Any], *, burst_range: tuple[int, int]) -> dict[str, Any]:
  """Classify saturation gap from deduplicated mapped-instance stall bits.

  If multiple stall bits coexist on the same burst edge without a unique single unmet precondition,
  returns `primary_cause = "unknown_or_ambiguous"` alongside the complete raw bit set.
  """
  by_ei: Mapping[tuple[int, int], list[str]] = stall_dedup.get("_by_edge_inst", {})
  burst_rows = {k: v for k, v in by_ei.items() if burst_range[0] <= k[0] <= burst_range[1] and v}
  raw_union = sorted({b for bits in burst_rows.values() for b in bits})
  if not raw_union:
    return {
      "primary_cause": "unknown_or_ambiguous",
      "raw_stall_bits": [],
      "ambiguous_edges": 0,
      "note": "rate shortfall with zero mapped stall bits in burst window",
    }
  ambiguous_edges = sum(1 for bits in burst_rows.values() if len(bits) > 1)
  if len(raw_union) == 1:
    return {"primary_cause": raw_union[0], "raw_stall_bits": raw_union, "ambiguous_edges": 0}
  if ambiguous_edges > 0:
    return {
      "primary_cause": "unknown_or_ambiguous",
      "raw_stall_bits": raw_union,
      "ambiguous_edges": ambiguous_edges,
      "note": "multiple concurrent stall bits on same burst edge cannot be disambiguated",
    }
  # Disjoint single-bit edges: pick first-unmet-precondition earliest in time.
  earliest_key = min(burst_rows)
  return {"primary_cause": burst_rows[earliest_key][0], "raw_stall_bits": raw_union, "ambiguous_edges": 0}


def _parse_retirements(path: Path, last_edge: int) -> dict[tuple[int, int, int], tuple[int, int]]:
  """Return (ctx_slot, ctx_generation, op_seq) -> (retire_edge, pc) via iter_retirements_raw."""
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing {path.name}")
  retired: dict[tuple[int, int, int], tuple[int, int]] = {}
  for edge, rec in iter_retirements_raw(path, first_edge=1, last_edge=last_edge):
    key = (int(rec["ctx_slot"]), int(rec["ctx_generation"]), int(rec["op_seq"]))
    if key in retired:
      fail(f"duplicate retirement op_seq for {key}")
    retired[key] = (int(edge), int(rec["pc"]))
  return retired


def _parse_uce_issue(
  path: Path,
) -> tuple[dict[tuple[int, int, int], tuple[int, int]], dict[tuple[int, int, int], tuple[int, int, int]]]:
  """Parse probe/uce_issue.jsonl using actual `stage` field (`cn_v4_probe.inc:948`).

  Returns:
    - issues_by_ctx_gen_seq: (ctx_slot, ctx_gen_lo16, op_seq) -> (issue_edge, pc)
    - e2_by_ctx_gen_seq: (ctx_slot, ctx_gen_lo16, op_seq) -> (e2_accept_edge, pc, parent_tag)
  """
  body = _check_v4_stream_envelope(_read_jsonl(path), "uce_issue.jsonl")
  issues: dict[tuple[int, int, int], tuple[int, int]] = {}
  e2_map: dict[tuple[int, int, int], tuple[int, int, int]] = {}
  for row in body:
    stage = str(row.get("stage", ""))
    if stage not in ("issue", "e2_accept"):
      continue
    owner = row.get("owner")
    if not isinstance(owner, dict):
      continue
    ctx = int(owner["ctx_slot"])
    gen = int(str(owner["ctx_generation"]), 16)
    seq = int(row["op_seq"])
    edge = int(row["edge"])
    pc = int(str(row["pc"]), 16) if row.get("pc") is not None else 0
    if stage == "issue":
      ikey = (ctx, gen & 0xFFFF, seq)
      if ikey in issues:
        fail(f"duplicate uce_issue stage=issue for {ikey}")
      issues[ikey] = (edge, pc)
    else:
      ekey = (ctx, gen & 0xFFFF, seq)
      tag = int(str(row["parent_tag"]), 16) if row.get("parent_tag") is not None else 0
      if ekey in e2_map:
        fail(f"duplicate uce_issue stage=e2_accept for {ekey}")
      e2_map[ekey] = (edge, pc, tag)
  return issues, e2_map


def _parse_c041_issue_raw(path: Path, last_edge: int) -> dict[tuple[int, int], tuple[int, int]]:
  """Parse C041 dense probe/issue_raw.jsonl (`cn_probe_issue/v1`) via rvv_supply_join._issues."""
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing {path.name}")
  out: dict[tuple[int, int], tuple[int, int]] = {}
  for dense, _ in iter_c041_issues(path, last_edge):
    ctx = uint(dense, "issue_ctx", 1)
    edge = int(dense["edge"])
    for lane in events(dense, "lanes"):
      if not lane["ready"]:
        continue
      seq = uint(lane, "op_seq", 32)
      pc = uint(lane, "pc", 32)
      key = (ctx, seq)
      if key in out:
        fail(f"duplicate C041 issue_raw op_seq for {key}")
      out[key] = (edge, pc)
  return out


def verify_parent_timings_v4(
  *,
  e2_macs: Mapping[tuple[int, int, int], tuple[int, int, int]],
  pe_launches: Mapping[tuple[int, int, int], tuple[int, int]],
  uce_issues: Mapping[tuple[int, int, int], tuple[int, int]],
  uce_e2: Mapping[tuple[int, int, int], tuple[int, int, int]],
  c041_issue: Mapping[tuple[int, int], tuple[int, int]],
  retirements: Mapping[tuple[int, int, int], tuple[int, int]],
) -> list[PeakParentTrace]:
  """Enforce 5-stream R5 causality `issue <= e2 <= pe_launch <= retire` across ALL MAC parents."""
  if not e2_macs:
    raise CaptureError("INCOMPLETE", "missing E2 MAC parent events")
  if set(e2_macs) != set(pe_launches):
    fail(f"E2 MAC parent set ({len(e2_macs)}) differs from PE launch set ({len(pe_launches)})")
  traces: list[PeakParentTrace] = []
  for key in sorted(e2_macs):
    ctx, gen, seq = key
    e2_edge, e2_inst, e2_tag = e2_macs[key]
    pe_launch, pe_inst = pe_launches[key]
    if pe_inst != e2_inst:
      fail(f"R5 instance mismatch for {key}: e2={e2_inst} vs pe={pe_inst}")
    if _tag_key(e2_tag) != (ctx, gen & 0xFFFF, seq):
      fail(f"R5 tag {e2_tag:#x} disagrees with key {key}")
    ue2 = uce_e2.get((ctx, gen & 0xFFFF, seq))
    if ue2 is None:
      raise CaptureError("INCOMPLETE", f"R5 missing uce_issue e2_accept for MAC parent {key}")
    if ue2[0] != e2_edge or ue2[2] != e2_tag:
      fail(f"R5 uce_issue e2_accept {ue2} != frontend e2 ({e2_edge}, tag={e2_tag:#x}) for {key}")
    uiss = uce_issues.get((ctx, gen & 0xFFFF, seq))
    if uiss is None:
      raise CaptureError("INCOMPLETE", f"R5 missing uce_issue stage=issue for MAC parent {key}")
    iss_edge, u_pc = uiss
    c041 = c041_issue.get((ctx, seq))
    if c041 is None:
      raise CaptureError("INCOMPLETE", f"R5 missing C041 issue_raw record for MAC parent {key}")
    c041_edge, c041_pc = c041
    if c041_edge != iss_edge:
      fail(f"R5 uce_issue ({iss_edge}) disagrees with C041 issue_raw ({c041_edge}) for {key}")
    ret = retirements.get(key)
    if ret is None:
      raise CaptureError("INCOMPLETE", f"R5 missing retirement record for MAC parent {key}")
    ret_edge, ret_pc = ret
    if ret_pc != c041_pc or ret_pc != u_pc:
      fail(f"R5 PC mismatch for {key}: uce={u_pc:#x}, c041={c041_pc:#x}, retire={ret_pc:#x}")
    if not (iss_edge <= e2_edge <= pe_launch <= ret_edge):
      fail(
        f"R5 timing violation for {key}: "
        f"issue({iss_edge}) <= e2({e2_edge}) <= pe_launch({pe_launch}) <= retire({ret_edge})"
      )
    traces.append(
      PeakParentTrace(
        ctx_slot=ctx,
        ctx_generation=gen,
        op_seq=seq,
        tag=e2_tag,
        instance=e2_inst,
        issue_edge=iss_edge,
        c041_issue_edge=c041_edge,
        e2_accept_edge=e2_edge,
        pe_launch_edge=pe_launch,
        retire_edge=ret_edge,
        pc=ret_pc,
      )
    )
  return traces


def _check_peak_cohort(
  case: V4PeakCase,
  boundary_report: Mapping[str, Any],
  p1_phase_signals: Mapping[tuple[tuple[int, ...], int], int],
  admitted_owners: Mapping[int, tuple[int, ...]],
) -> dict[str, Any]:
  """Verify locked 10-instance peak_p / peak_q cohort & peer_gate ordering."""
  wire = boundary_report["wire_cohort"]
  ready_edges = [int(r["edge"]) for r in wire["program_ready"]]
  if not ready_edges:
    raise CaptureError("INCOMPLETE", "missing PROGRAM_READY on wire")
  finals_by_ord: dict[int, int] = {}
  for row in wire["task_commit_final"]:
    ord_id = int(row["dispatch_ordinal"])
    if ord_id in finals_by_ord:
      fail(f"duplicate TASK_COMMIT_FINAL for ordinal {ord_id}")
    finals_by_ord[ord_id] = int(row["edge"])
  if len(finals_by_ord) != len(admitted_owners):
    raise CaptureError("INCOMPLETE", "TASK_COMMIT_FINAL count differs from admitted tasks")
  if not (int(boundary_report["admission_edge"]) < max(ready_edges) < min(finals_by_ord.values())):
    fail("cold peak cohort did not wait for all PROGRAM_READY frames")

  wire_sig: dict[tuple[int, str], int] = {}
  for row in wire["phase_signal"]:
    key = (int(row["dispatch_ordinal"]), str(row["direction"]))
    if key in wire_sig:
      fail(f"duplicate wire PHASE_SIGNAL {key}")
    wire_sig[key] = int(row["edge"])

  waves = boundary_report["wave_windows"]
  for ord_id, owner in sorted(admitted_owners.items()):
    w_in = wire_sig.get((ord_id, "input_released"))
    w_out = wire_sig.get((ord_id, "output_ready"))
    p_in = p1_phase_signals.get((owner, 0))
    p_out = p1_phase_signals.get((owner, 1))
    if w_in is None or w_out is None or p_in is None or p_out is None:
      raise CaptureError("INCOMPLETE", f"missing PHASE_SIGNAL wire/P1 pair for ordinal {ord_id}")
    ack_edge = int(waves[ord_id]["final_l2_ack_edge"])
    if not (finals_by_ord[ord_id] < p_in <= w_in < ack_edge <= p_out <= w_out):
      fail(f"PHASE_SIGNAL out of Task lifetime for ordinal {ord_id}")

  result: dict[str, Any] = {
    "peer_gate": case.peer_gate,
    "final_edges": [finals_by_ord[i] for i in sorted(finals_by_ord)],
  }
  if case.instance == 0:
    if case.peer_gate != "not_applicable_instance_0":
      raise CaptureError("input_error", f"vme0 must use not_applicable_instance_0, got {case.peer_gate}")
    return result

  peer_final, probe_final = finals_by_ord[0], finals_by_ord[1]
  peer_input_released = wire_sig[(0, "input_released")]
  result["peer_input_released_edge"] = peer_input_released
  if case.peer_gate == "dual_chain_peer_input_released":
    if not (peer_final < peer_input_released < probe_final):
      fail(
        f"{case.name}: dual_chain_peer_input_released violated: "
        f"peer_final={peer_final}, peer_in_rel={peer_input_released}, probe_final={probe_final}"
      )
  elif case.peer_gate in ("all_programs_ready_then_dispatch_order", "single_chain_peer_dispatch_order"):
    if not (peer_final < probe_final < peer_input_released):
      fail(
        f"{case.name}: {case.peer_gate} violated: "
        f"peer_final={peer_final}, probe_final={probe_final}, peer_in_rel={peer_input_released}"
      )
  else:
    raise CaptureError("input_error", f"unknown peer_gate {case.peer_gate!r}")
  return result


def grade_v4_peak_pair(
  *,
  case: V4PeakCase,
  pair: Path,
  boundary_report: Mapping[str, Any],
  target: Mapping[str, Any],
  library_sha256: str,
  packages: Mapping[str, LoadedPackage],
  run_sha256: str,
) -> dict[str, Any]:
  """Grade one V4-26 peak diagnostic pair purely offline across N=1..4."""
  del packages
  passive = pair / "passive"
  probe_dir = passive / "probe"
  n = case.n
  window = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  admitted_owners: dict[int, tuple[int, ...]] = {}
  owner_by_ctx_gen: dict[tuple[int, int], tuple[int, ...]] = {}
  for adm in window["admissions"]:
    ok = owner_key(adm["owner"])
    admitted_owners[ok[5]] = ok
    owner_by_ctx_gen[(ok[1], ok[2])] = ok

  probe_ord = 0 if case.instance == 0 else 1
  probe_owner = admitted_owners[probe_ord]
  peer_owner = admitted_owners[0] if case.instance > 0 else None

  # 1. Read stall_and_am.jsonl (deduplicated per (edge, instance); also bank/chain source for v4_n1)
  #    and w1_budget.jsonl (cross-check tile_phase_release edges).
  stall_body = _check_v4_stream_envelope(
    _read_jsonl(probe_dir / "stall_and_am.jsonl"), "stall_and_am.jsonl"
  )
  w1_body = _check_v4_stream_envelope(_read_jsonl(probe_dir / "w1_budget.jsonl"), "w1_budget.jsonl")
  w1_phase_release: dict[tuple[int, ...], int] = {}
  for w1r in w1_body:
    if (
      w1r.get("event_kind") == "tile_phase_release"
      and isinstance(w1r.get("owner"), dict)
      and w1r.get("edge") is not None
    ):
      wo = w1r["owner"]
      tk = wo["task_key"]
      wok = (
        int(wo["tile_id"]),
        int(wo["ctx_slot"]),
        int(str(wo["ctx_generation"]), 16),
        int(str(tk["launch_generation"]), 16),
        int(str(tk["root_launch_generation"]), 16),
        int(str(tk["dispatch_ordinal"]), 16),
        int(str(tk["task_id"]), 16),
        int(str(tk["context_handle"]), 16),
      )
      w1_phase_release[wok] = int(w1r["edge"])

  # On v4_n1, map (edge) -> (chain, bank) for vrf_mac rows from stall_and_am (CONCERN-1!).
  n1_mac_chain_bank: dict[int, tuple[int, int]] = {}
  if n == 1:
    for sr in stall_body:
      if (
        sr.get("source_delivery_kind") in ("vrf_mac", "preload_mac")
        and int(sr.get("effective_work", 0)) > 0
      ):
        ch = sr.get("chain")
        bk = sr.get("bank")
        if ch is not None and bk is not None:
          n1_mac_chain_bank[int(sr["edge"])] = (int(ch), int(bk))

  # 2. Stream edges.jsonl (and n1_pe.jsonl on N=1) for E2 MACs, PE fires, phase open/release, P1 signals.
  pair_win = read_pair_window(pair / "normal", pair / "passive")
  last_edge = int(window["status"]["0"]["posedge_count"])
  e2_macs: dict[tuple[int, int, int], tuple[int, int, int]] = {}
  p1_phase_signals: dict[tuple[tuple[int, ...], int], int] = {}
  phase_open_edges: dict[tuple[int, ...], int] = {}
  phase_release_edges: dict[tuple[int, ...], int] = {}
  phase_grants: dict[tuple[int, ...], tuple[int, tuple[int, ...]]] = {}
  active_owner_by_ctx: dict[int, tuple[int, ...]] = {}
  fires: list[perf_work.Fire] = []
  pe_launches: dict[tuple[int, int, int], tuple[int, int]] = {}
  parent_routes: dict[tuple[int, int, int], perf_work.Route] = {}
  parent_k_steps: dict[perf_work.Route, list[int]] = defaultdict(list)
  vme2_companion_events: list[int] = []

  if n == 1:
    # Read edges.jsonl for P1 phase signals & phase open/release ONLY; NEVER trust n1_pe.jsonl["chain"]!
    for row in iter_pair_rows(passive, pair_win, instances=1):
      edge = int(row["edge"])
      ps = row.get("phase_signal")
      if ps is not None:
        ok = owner_key(ps["owner"])
        p1_phase_signals[(ok, int(ps["index"]))] = edge
      for tr in row.get("transport") or ():
        if tr.get("stage") == "phase_open":
          ok = owner_key(tr["owner"])
          phase_open_edges[ok] = edge
          phase_grants[ok] = (int(tr["grant_generation"]), (0,))
          active_owner_by_ctx[ok[1]] = ok
      rm = int(row.get("release_mask") or 0)
      if rm:
        for ctx_i in (0, 1):
          if (rm & (1 << ctx_i)) and ctx_i in active_owner_by_ctx:
            phase_release_edges[active_owner_by_ctx[ctx_i]] = edge

    n1_rows = _read_jsonl(passive / N1_PE_FILE)
    if (
      len(n1_rows) < 2
      or n1_rows[0].get("schema") != "cn_cu_n1_pe/v1"
      or n1_rows[-1].get("complete") is not True
      or int(n1_rows[-1].get("records", -1)) != last_edge
    ):
      raise CaptureError("INCOMPLETE", f"{N1_PE_FILE}: invalid header/trailer or record count")
    for row in n1_rows[1:-1]:
      edge = int(row["edge"])
      # CONCERN-3.5: n1_pe.jsonl frontend["e2"] omits instance_mask -> derive instance=0 implicitly!
      for fe in row.get("frontend") or ():
        if fe.get("stage") == "e2" and int(fe.get("class", -1)) == _CLASS_MAC:
          tag = int(fe["tag"])
          ctx, gen16, seq = _tag_key(tag)
          full_owner = owner_by_ctx_gen.get((ctx, gen16))
          if full_owner is None:
            fail(f"v4_n1 e2 MAC tag {tag:#x} names unknown owner")
          key = (full_owner[1], full_owner[2], seq)
          if key in e2_macs:
            fail(f"duplicate v4_n1 e2 MAC for {key}")
          e2_macs[key] = (edge, 0, tag)
      # CONCERN-1: Read ONLY compute[], owner, phase_generation from n1_pe.jsonl — NEVER row["chain"]!
      for comp in row.get("compute") or ():
        tag = int(comp["tag"])
        ctx, gen16, seq = _tag_key(tag)
        full_owner = owner_by_ctx_gen.get((ctx, gen16))
        if full_owner is None:
          fail(f"v4_n1 compute tag {tag:#x} names unknown owner")
        pgen = int(row["phase_generation"])
        ch, bk = n1_mac_chain_bank.get(edge, (0, 0))
        route = perf_work.Route(full_owner, pgen, ch, 0, 0, bk)
        pe_block = int(comp["pe_block"])
        strip = int(comp["strip"])
        mask = int(comp["mask"])
        valid_lanes = int(comp["valid_lanes"])
        fires.append(perf_work.Fire(run_sha256, edge, route, seq, pe_block, strip, mask, valid_lanes))
        launch = edge - strip - _SKEW[pe_block]
        pkey = (full_owner[1], full_owner[2], seq)
        if pkey not in pe_launches:
          pe_launches[pkey] = (launch, 0)
          parent_routes[pkey] = route
          parent_k_steps[route].append(seq)
        elif pe_launches[pkey] != (launch, 0):
          fail(f"v4_n1 PE strip launch disagreement for {pkey}")
  else:
    # N = 2..4: edges.jsonl has per-instance rows, phase_open/chain_open, frontend e2, compute[].
    chain_info: dict[tuple[tuple[int, ...], int, int], tuple[int, int, int]] = {}
    tag_bank: dict[int, int] = {}
    for row in iter_pair_rows(passive, pair_win, instances=n):
      edge = int(row["edge"])
      inst = int(row["instance"])
      ps = row.get("phase_signal")
      if ps is not None:
        ok = owner_key(ps["owner"])
        p1_phase_signals[(ok, int(ps["index"]))] = edge
      for tr in row.get("transport") or ():
        stage = tr.get("stage")
        if stage == "phase_open":
          ok = owner_key(tr["owner"])
          phase_open_edges[ok] = edge
          mapping = tr.get("mapping") or ()
          ginsts = tuple(int(m).bit_length() - 1 for m in mapping if int(m) > 0)
          phase_grants[ok] = (int(tr["grant_generation"]), ginsts)
          active_owner_by_ctx[ok[1]] = ok
        elif stage == "chain_open":
          ok = owner_key(tr["owner"])
          pgen = int(tr["grant_generation"])
          lch = int(tr["logical_chain"])
          inc = int(tr["incarnation"])
          smask = int(tr["slot_mask"])
          if smask <= 0 or smask.bit_count() != 1:
            fail(f"chain_open slot_mask {smask:#x} is not single-slot")
          lslot = smask.bit_length() - 1
          ginsts = phase_grants[ok][1]
          phys_i = ginsts[lslot]
          chain_info[(ok, pgen, phys_i)] = (lch, inc, 0)
      if inst == 0:
        rm = int(row.get("release_mask") or 0)
        if rm:
          for ctx_i in (0, 1):
            if (rm & (1 << ctx_i)) and ctx_i in active_owner_by_ctx:
              phase_release_edges[active_owner_by_ctx[ctx_i]] = edge
      for fe in row.get("frontend") or ():
        if fe.get("stage") == "e2" and int(fe.get("class", -1)) == _CLASS_MAC:
          tag = int(fe["tag"])
          imask = int(fe["instance_mask"])
          if imask.bit_count() != 1:
            fail(f"e2 MAC instance_mask {imask:#x} is not single-instance")
          phys_i = imask.bit_length() - 1
          ctx, gen16, seq = _tag_key(tag)
          full_owner = owner_by_ctx_gen.get((ctx, gen16))
          if full_owner is None:
            fail(f"e2 MAC tag {tag:#x} names unknown owner")
          if fe.get("am_bank") is not None:
            tag_bank[tag] = int(fe["am_bank"])
          key = (full_owner[1], full_owner[2], seq)
          if key not in e2_macs:
            e2_macs[key] = (edge, phys_i, tag)
          elif e2_macs[key] != (edge, phys_i, tag):
            fail(f"conflicting e2 MAC record for {key}")
      for comp in row.get("compute") or ():
        tag = int(comp["tag"])
        ctx, gen16, seq = _tag_key(tag)
        full_owner = owner_by_ctx_gen.get((ctx, gen16))
        if full_owner is None:
          fail(f"compute tag {tag:#x} names unknown owner")
        pgen = int(row["phase_generation"])
        lch, inc, bank = chain_info.get((full_owner, pgen, inst), (0, 0, 0))
        if tag in tag_bank:
          bank = tag_bank[tag]
        route = perf_work.Route(full_owner, pgen, lch, inc, inst, bank)
        pe_block = int(comp["pe_block"])
        strip = int(comp["strip"])
        mask = int(comp["mask"])
        valid_lanes = int(comp["valid_lanes"])
        fires.append(perf_work.Fire(run_sha256, edge, route, seq, pe_block, strip, mask, valid_lanes))
        launch = edge - strip - _SKEW[pe_block]
        pkey = (full_owner[1], full_owner[2], seq)
        if pkey not in pe_launches:
          pe_launches[pkey] = (launch, inst)
          parent_routes[pkey] = route
          parent_k_steps[route].append(seq)
        elif pe_launches[pkey] != (launch, inst):
          fail(f"PE strip launch disagreement for {pkey}")
        if case.target == "cu_c2_n4" and case.instance == 3 and full_owner == probe_owner and inst == 2:
          vme2_companion_events.append(edge)

  for ok, w1_rel in w1_phase_release.items():
    if ok in phase_release_edges and phase_release_edges[ok] != w1_rel:
      fail(
        f"{case.name}: edges release_mask ({phase_release_edges[ok]}) "
        f"!= w1_budget tile_phase_release ({w1_rel})"
      )
    phase_release_edges.setdefault(ok, w1_rel)

  # 3. Verify cohort & peer_gate ordering.
  cohort = _check_peak_cohort(case, boundary_report, p1_phase_signals, admitted_owners)

  # 4. Run 5-stream R5 join across ALL MAC parents (peer + probe target + probe companion).
  uce_issues, uce_e2 = _parse_uce_issue(probe_dir / "uce_issue.jsonl")
  c041_issue = _parse_c041_issue_raw(probe_dir / "issue_raw.jsonl", last_edge)
  retirements = _parse_retirements(passive / "retirements.jsonl", last_edge)
  parent_traces = verify_parent_timings_v4(
    e2_macs=e2_macs,
    pe_launches=pe_launches,
    uce_issues=uce_issues,
    uce_e2=uce_e2,
    c041_issue=c041_issue,
    retirements=retirements,
  )

  # 5. Reconcile 100% of physical PE work via cu_perf_work_v2.count_work(full_window).
  if not fires:
    raise CaptureError("INCOMPLETE", f"{case.name}: zero PE compute fires observed")
  fires.sort(key=lambda f: (f.edge, f.route.instance, f.pe_block, f.strip))
  blocks: list[perf_work.Block] = []
  for route, seqs in sorted(
    parent_k_steps.items(), key=lambda kv: (kv[0].owner, kv[0].phase, kv[0].chain, kv[0].instance)
  ):
    s_sorted = sorted(seqs)
    steps = tuple((seq, idx * case.tk) for idx, seq in enumerate(s_sorted))
    blocks.append(perf_work.Block(route, case.m, case.tn, case.k, steps))
  work_target = perf_work.Target(
    name=case.target,
    mode=case.mode,
    library_sha256=library_sha256,
    instances=case.n,
    capabilities_sha256=str(target["capabilities_sha256"]),
  )
  full_window = perf_work.Window(
    target=work_target,
    run=run_sha256,
    first=fires[0].edge,
    last=fires[-1].edge,
    blocks=tuple(blocks),
    fires=tuple(fires),
  )
  try:
    by_instance = perf_work.count_work(full_window)
  except ObservationError as exc:
    raise CaptureError(exc.code, f"{case.name} count_work: {exc.detail}") from exc

  # 6. Project ONLY target instance (`vme3` on n4/vme3) into cu_perf_work_v2._saturated_instance()!
  target_blocks = tuple(
    b for b in blocks if b.route.owner == probe_owner and b.route.instance == case.instance
  )
  target_fires = tuple(
    f for f in fires if f.route.owner == probe_owner and f.route.instance == case.instance
  )
  if len(target_blocks) != 1 or not target_fires:
    fail(f"{case.name}: missing target-instance blocks/fires on vme{case.instance}")
  t_first, t_last = target_fires[0].edge, target_fires[-1].edge
  target_window = perf_work.Window(
    target=work_target, run=run_sha256, first=t_first, last=t_last, blocks=target_blocks, fires=target_fires
  )

  # 7. Peer hold & companion vme2 isolation assertions.
  held_through_grant: bool | None = None
  held_through_work: bool | None = None
  companion_vme2_during_burst: int | None = None
  if peer_owner is not None:
    p_rel = phase_release_edges.get(peer_owner)
    pr_open = phase_open_edges.get(probe_owner)
    if p_rel is None or pr_open is None:
      raise CaptureError("INCOMPLETE", f"{case.name}: missing peer phase_release or probe phase_open edge")
    held_through_grant = pr_open < p_rel
    held_through_work = t_last <= p_rel
    if not held_through_grant:
      fail(f"{case.name}: peer released ({p_rel}) before probe phase_open ({pr_open})")
    if not held_through_work:
      fail(f"{case.name}: peer released ({p_rel}) before probe last MAC edge ({t_last})")
  if case.target == "cu_c2_n4" and case.instance == 3:
    companion_vme2_during_burst = sum(1 for e in vme2_companion_events if t_first <= e <= t_last)
    if companion_vme2_during_burst != 0:
      fail(
        f"{case.name}: companion vme2 emitted {companion_vme2_during_burst} events during vme3 burst "
        f"[{t_first}, {t_last}]"
      )

  # 8. Evaluate saturation & stall attribution on target instance.
  peak_rate = case.peak_macs_per_edge
  steady_start = t_first + _STRIPS
  steady_stop = t_first + PEAK_PARENTS * _STRIPS
  steady_macs = sum(f.valid_lanes for f in target_fires if steady_start <= f.edge < steady_stop)
  steady_edges = steady_stop - steady_start
  steady_frac = Fraction(steady_macs, steady_edges)
  stalls_all = deduplicate_stall_bits(stall_body, instance_filter=case.instance)
  stalls_burst = deduplicate_stall_bits(
    stall_body, edge_range=(t_first, t_last), instance_filter=case.instance
  )

  try:
    sat_inst = perf_work._saturated_instance(target_window, peak_rate)
    if sat_inst != case.instance:
      fail(f"{case.name}: _saturated_instance returned {sat_inst} != {case.instance}")
    saturation_status = "REACHED"
    gap_attribution: dict[str, Any] | None = None
  except ObservationError as exc:
    if exc.code != "FAIL":
      raise CaptureError(exc.code, f"{case.name} saturation: {exc.detail}") from exc
    saturation_status = "NOT_REACHED"
    gap_attribution = classify_peak_gap(stalls_burst, burst_range=(t_first, t_last))
    gap_attribution["detail"] = exc.detail

  return {
    "case": case.name,
    "target": case.target,
    "instance": case.instance,
    "mode": case.mode,
    "launch_policy": case.launch_policy,
    "peer_gate": case.peer_gate,
    "cohort": cohort,
    "saturation_status": saturation_status,
    "theoretical_peak_macs_per_edge": peak_rate,
    "observed_steady_macs": steady_macs,
    "observed_steady_edges": steady_edges,
    "observed_steady_rate_rational": [steady_frac.numerator, steady_frac.denominator],
    "probe_burst_span": {"first_edge": t_first, "last_edge": t_last, "edges": t_last - t_first + 1},
    "useful_macs_by_instance": list(by_instance),
    "r5_verified_parents": len(parent_traces),
    "held_through_grant": held_through_grant,
    "held_through_work": held_through_work,
    "companion_vme2_events_during_vme3_burst": companion_vme2_during_burst,
    "stalls_target_instance": {
      "stall_scope": stalls_all["stall_scope"],
      "per_bit_edge_counts": stalls_all["per_bit_edge_counts"],
      "stall_union_edges": stalls_all["stall_union_edges"],
      "never_sum_overlapping_waits": True,
    },
    "stalls_probe_burst": {
      "stall_scope": stalls_burst["stall_scope"],
      "per_bit_edge_counts": stalls_burst["per_bit_edge_counts"],
      "stall_union_edges": stalls_burst["stall_union_edges"],
      "never_sum_overlapping_waits": True,
    },
    "gap_attribution": gap_attribution,
  }
