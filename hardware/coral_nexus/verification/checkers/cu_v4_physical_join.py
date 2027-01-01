"""Shared O(1)-memory streaming physical L/M/D/E2/return join verifier for v4 captures.

Provides a single authoritative per-beat bidirectional association engine shared by:
  - `cu_pipeline_check.py` (N=1..4 full-pool triple LMD, M∩D, L1/MFE diagnostics)
  - `cu_multi_check.py` (N=1..4 concurrent MAC & FOUR_MAC diagnostics)
  - `cu_v4_general_check.py` (general VRF/PRELOAD examples & AT-03 model verification)

Every L, M, D, E2, and return beat (on BOTH common and non-common edges) is authenticated
before any counter aggregation:
  - Full owner identity (`tile_id`, `ctx_slot`, `ctx_generation`, 5-tuple `task_key`).
  - W1 phase grant interval `(t_open, t_rel]`, `edges.phase_open` mapping/generation, and
    physical instance binding (`logical_slot -> physical_instance`).
  - `edges.chain_open` transaction `move_key` bound to E2, AM bank route, and D `drain_txn`.
  - E2 provenance & returns:
      * MULTI (`N >= 2`): 1:1 lockstep parity between `edges.frontend.e2` and
        `uce_issue.e2_accept` (`edge`, full owner, `parent_tag`, `pc`, `op_seq`),
        `frontend.mode`, `edges.pipeline` returns, `frontend.rv_done`, and
        `uce_issue.return` (`vme_rt` / `vme_drain`).
      * N=1 (`N == 1`, no `frontend`): `uce_issue.e2_accept` resolved by `rel_pc` against
        disjoint policy operations, cross-joining `edges.compute.op_seq` / `logical_chain`
        with `stall_and_am.parent_tag` / `chain` / `bank` and `uce_issue.return`.
  - Bidirectional L parity: `w4_payload.vec_rsp` <-> `stall_and_am.preload_fill` <->
    8 words of `stall_and_am.preload_l_write` (exact 32-bit `drain_word` parity), plus
    `edges.operand.fill` / `edges.L` on MULTI and `edges.vector` response on N=1, with exact
    per-`(owner, phase_generation, instance, operand_group)` `group_generation` transitions.
  - Bidirectional M parity: 1:1 `(edge, instance, pe_block)` matching between `edges.compute`
    and `stall_and_am.{preload_mac,vrf_mac}` on full owner, phase, instance, E2 tag, chain,
    source kind, AM bank / `mt_index`, PE `(pe_block, strip)` with replay prohibition,
    `valid_lanes == effective_work`, `active_mask`, `pe_a`/`pe_b` words, and exact active
    `group_generation`.
  - Bidirectional D parity: 1:1 `(edge, instance)` matching between `edges.D` and
    `stall_and_am.am_drain` on MULTI (exact chain, bank, `move_key == drain_txn`, row,
    sequential columns 0..15, 32-bit word), and independent `chain_open.move_key` +
    16-beat row completeness + `uce_issue` drain E2/`vme_drain` return parity on N=1.
"""

from __future__ import annotations

import json
import struct
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import fail, uint
from pipeline_validator.cosim.cu_capture import file_sha256

V4_CHAIN_END_MASK = 0xFFF07FFF
V4_CHAIN_END_MATCH = 0x7D905073
V4_STALL_NAMES: tuple[str, ...] = (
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
_PIPELINE_RETURN_STAGES = frozenset(("vmert", "commit", "settle", "retire", "fpexp", "flags"))
_PIPELINE_DRAIN_STAGES = frozenset(("drain", "drain_hold", "writeback"))
_STEP_TO_CLASS = {"seed": 4, "mac": 5, "drain": 6}
_RETIRED_TAG_RING_LIMIT = 512
_SELECTOR_CSR_ADDR = 0x7DA


def parse_uint_or_hex(val: Any, field_name: str) -> int:
  if type(val) is int:
    if val < 0:
      fail(f"{field_name}: negative integer {val}")
    return val
  if isinstance(val, str) and val.startswith("0x"):
    try:
      out = int(val, 16)
    except ValueError as exc:
      fail(f"{field_name}: invalid hex {val!r} ({exc})")
    if out < 0:
      fail(f"{field_name}: negative hex {val!r}")
    return out
  fail(f"{field_name}: expected uint or 0x hex string, got {val!r}")


def extract_task_key(owner_obj: Any, where: str) -> tuple[int, int, int, int, int]:
  if not isinstance(owner_obj, Mapping) or not isinstance(owner_obj.get("task_key"), Mapping):
    fail(f"{where}: owner missing full 5-tuple task_key")
  tk = owner_obj["task_key"]
  return (
    parse_uint_or_hex(tk["launch_generation"], f"{where}.launch_generation"),
    parse_uint_or_hex(tk["root_launch_generation"], f"{where}.root_launch_generation"),
    parse_uint_or_hex(tk["dispatch_ordinal"], f"{where}.dispatch_ordinal"),
    parse_uint_or_hex(tk["task_id"], f"{where}.task_id"),
    parse_uint_or_hex(tk["context_handle"], f"{where}.context_handle"),
  )


def extract_owner_pair(obj: Any, field_name: str) -> tuple[int, int]:
  if not isinstance(obj, Mapping):
    fail(f"{field_name}: missing owner mapping")
  ctx = uint(dict(obj), "ctx_slot", 1)
  gen = parse_uint_or_hex(obj.get("ctx_generation"), f"{field_name}.ctx_generation")
  return ctx, gen


def resolve_owner(
  ctx: int,
  raw_gen: int,
  known_owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  where: str,
) -> tuple[int, int]:
  if (ctx, raw_gen) in known_owners:
    return (ctx, raw_gen)
  if raw_gen < (1 << 16) and (ctx, raw_gen) in owners_lo16:
    return owners_lo16[(ctx, raw_gen)]
  if raw_gen < (1 << 32) and (ctx, raw_gen) in owners_lo32:
    return owners_lo32[(ctx, raw_gen)]
  fail(f"{where}: unowned or stale owner (ctx={ctx}, gen={raw_gen:#x})")


def tag_key(tag: int) -> tuple[int, int, int]:
  """Decode NativeRobIdentity.pack: (ctx_slot, ctx_generation_lo16, op_seq)."""
  return tag & 1, tag >> 45, (tag >> 13) & 0xFFFFFFFF


def compute_shared_grant_intervals(grants: list[dict[str, Any]], instances: int) -> list[tuple[int, int]]:
  """Exact DUT edge intervals [lo, hi] where active grants span all N physical instances."""
  if not grants:
    return []
  full_mask = (1 << instances) - 1
  pts: set[int] = set()
  for g in grants:
    lo = int(g["t_open"]) + 1
    hi = int(g["t_rel"])
    if lo <= hi:
      pts.add(lo)
      pts.add(hi + 1)
  ordered = sorted(pts)
  shared: list[tuple[int, int]] = []
  for a, b in pairwise(ordered):
    seg_lo, seg_hi = a, b - 1
    if seg_lo > seg_hi:
      continue
    union_mask = 0
    for g in grants:
      if int(g["t_open"]) + 1 <= seg_lo and seg_hi <= int(g["t_rel"]):
        m = int(g["grant_mask"])
        if union_mask & m:
          fail(
            f"overlapping physical instance grant mask {union_mask:#x} & {m:#x} "
            f"on edges [{seg_lo}, {seg_hi}]"
          )
        union_mask |= m
    if union_mask == full_mask:
      if shared and shared[-1][1] + 1 == seg_lo:
        shared[-1] = (shared[-1][0], seg_hi)
      else:
        shared.append((seg_lo, seg_hi))
  return shared


def find_grant_for_inst(grants: list[dict[str, Any]], edge: int, inst: int) -> dict[str, Any] | None:
  bit = 1 << inst
  for g in grants:
    if int(g["t_open"]) < edge <= int(g["t_rel"]) and (int(g["grant_mask"]) & bit):
      return g
  return None


def find_grant_for_owner(
  grants: list[dict[str, Any]], edge: int, owner: tuple[int, int]
) -> dict[str, Any] | None:
  for g in grants:
    if g["owner"] == owner and int(g["t_open"]) < edge <= int(g["t_rel"]):
      return g
  return None


@dataclass(slots=True)
class CaptureJoinContext:
  passive_dir: Path
  probe_dir: Path
  window: dict[str, Any]
  last_edge: int
  passive_run: str
  streams_req: dict[str, Any]
  owner_task_keys: dict[tuple[int, int], tuple[int, int, int, int, int]]
  text_bases_by_slot: dict[str, int]
  services_doc: dict[str, Any] | None


def load_capture_join_context(capture_dir: Path) -> CaptureJoinContext:
  """Read immutable capture window, manifest text bases, owner TaskKeys, and probe bounds."""
  passive = capture_dir / "passive"
  probe_dir = passive / "probe"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  last_edge = uint(win["status"]["0"], "posedge_count", 32)
  manifest_path = passive / "manifest.json"
  passive_run = file_sha256(manifest_path)
  manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
  req_path = probe_dir / "probe_request.json"
  if not req_path.is_file():
    req_path = probe_dir / "request.json"
  probe_req = json.loads(req_path.read_text(encoding="utf-8"))
  svc_path = passive / "services.json"
  services_doc = json.loads(svc_path.read_text(encoding="utf-8")) if svc_path.is_file() else None

  owner_tks: dict[tuple[int, int], tuple[int, int, int, int, int]] = {}
  for adm in win.get("admissions", ()):
    ow = adm["owner"]
    okey = (int(ow["ctx_slot"]), int(ow["ctx_generation"]))
    owner_tks[okey] = extract_task_key(ow, "window.admissions")

  text_bases: dict[str, int] = {}
  dsv = (manifest_doc.get("scenario") or {}).get("dual_slot_verification", {}).get("slots", {})
  if isinstance(dsv, Mapping):
    for sname, sinfo in dsv.items():
      if isinstance(sinfo, Mapping) and "text_base" in sinfo:
        text_bases[str(sname)] = int(sinfo["text_base"])
  if not text_bases:
    text_bases = {"A": 0x0, "B": 0x1000}

  return CaptureJoinContext(
    passive_dir=passive,
    probe_dir=probe_dir,
    window=win,
    last_edge=last_edge,
    passive_run=passive_run,
    streams_req=dict(probe_req["streams"]),
    owner_task_keys=owner_tks,
    text_bases_by_slot=text_bases,
    services_doc=services_doc,
  )


def parse_w1_phase_grants(
  w1_rows: Iterable[dict[str, Any]],
  *,
  instances: int,
  policies_by_slot: Mapping[str, Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  known_owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  check_run: Callable[[Mapping[str, Any], str], None],
  record_owner: Callable[[tuple[int, int], Any, str], None],
  task_limit: int | None = None,
  check_quota: bool = False,
) -> list[dict[str, Any]]:
  """Stream `w1_budget` into chronologically sorted, closed phase grants."""
  open_grants: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  closed_grants: list[dict[str, Any]] = []
  for row in w1_rows:
    check_run(row, "w1_budget")
    ek = str(row.get("event_kind", ""))
    if ek not in ("tile_phase_open", "tile_phase_release"):
      continue
    edge = uint(row, "edge")
    o_ctx, o_gen = extract_owner_pair(row.get("owner"), f"w1_budget.{ek}")
    own = resolve_owner(o_ctx, o_gen, known_owners, owners_lo16, owners_lo32, f"w1_budget.{ek}")
    record_owner(own, row.get("owner"), f"w1_budget.{ek}")
    mask = parse_uint_or_hex(row.get("phase_grant_mask", "0x0"), f"w1_budget.{ek}.phase_grant_mask")
    if ek == "tile_phase_open":
      if open_grants[own]:
        fail(f"w1_budget: overlapping tile_phase_open for owner {own} at edge {edge}")
      tkey = parse_uint_or_hex(row.get("ticket_key", "0x0"), "w1_budget.ticket_key")
      open_grants[own].append(
        {
          "owner": own,
          "t_open": edge,
          "t_rel": None,
          "open_mask": mask,
          "grant_mask": 0,
          "phase_generation": tkey,
          "ticket_key": tkey,
          "slot_to_inst": {0: 0} if instances == 1 else {},
        }
      )
    else:
      if not open_grants[own]:
        fail(f"w1_budget: tile_phase_release@{edge} without prior tile_phase_open for owner {own}")
      g = open_grants[own].pop(0)
      rel_mask = mask if mask != 0 else int(g["open_mask"])
      if rel_mask == 0 or (rel_mask & ~((1 << instances) - 1)) != 0:
        fail(f"w1_budget: invalid tile_phase_release phase_grant_mask {rel_mask:#x} at edge {edge}")
      if edge <= int(g["t_open"]):
        fail(f"w1_budget: non-positive grant window ({g['t_open']}, {edge}] for owner {own}")
      if check_quota:
        sname = slot_by_owner[own]
        tp = int(policies_by_slot[sname]["task_pairs"])
        if rel_mask.bit_count() != tp:
          fail(
            f"over_or_under_quota_grant: owner {own} grant_mask {rel_mask:#x} "
            f"count={rel_mask.bit_count()} != task_pairs={tp}"
          )
        if task_limit is not None and rel_mask.bit_count() > task_limit:
          fail(
            f"over_quota_grant: owner {own} grant_mask {rel_mask:#x} exceeds target task_limit={task_limit}"
          )
      g["t_rel"] = edge
      g["grant_mask"] = rel_mask
      closed_grants.append(g)
  for own, rem in open_grants.items():
    if rem:
      fail(f"w1_budget: unclosed phase grant(s) at EOF for owner {own}")
  closed_grants.sort(key=lambda g: (int(g["t_open"]), int(g["t_rel"]), g["owner"]))
  return closed_grants


def iter_lockstep_edge_batches(
  edges_rows: Iterable[dict[str, Any]],
  stall_rows: Iterable[dict[str, Any]],
  uce_rows: Iterable[dict[str, Any]] = (),
  w4_rows: Iterable[dict[str, Any]] = (),
) -> Iterator[
  tuple[int, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]
]:
  """O(1)-memory ascending-edge multi-stream zipper enforcing monotonic order per stream."""
  iters = [iter(edges_rows), iter(stall_rows), iter(uce_rows), iter(w4_rows)]
  names = ("edges", "stall_and_am", "uce_issue", "w4_payload")
  heads: list[dict[str, Any] | None] = [next(it, None) for it in iters]
  prev_edges = [-1, -1, -1, -1]

  while any(h is not None for h in heads):
    cur_edge = min(uint(h, "edge") for h in heads if h is not None)
    batches: list[list[dict[str, Any]]] = [[], [], [], []]
    for i in range(4):
      row = heads[i]
      while row is not None:
        r_edge = uint(row, "edge")
        if r_edge < prev_edges[i]:
          fail(f"{names[i]}: non-monotonic edge {prev_edges[i]} -> {r_edge}")
        if r_edge != cur_edge:
          break
        prev_edges[i] = r_edge
        batches[i].append(row)
        row = next(iters[i], None)
      heads[i] = row
    yield cur_edge, batches[0], batches[1], batches[2], batches[3]


def _validate_operand_group_rule(
  policy: Mapping[str, Any], *, chain: int, slice_index: int, operand_group: int
) -> None:
  chains = policy.get("chains")
  if not isinstance(chains, (list, tuple)) or not 0 <= chain < len(chains):
    fail(f"V4 operand_group check: chain {chain} out of range")
  spec = chains[chain]
  if spec.get("source") != "preload":
    fail(f"V4 operand_group check: chain {chain} is not preload")
  fg = spec.get("first_group")
  if type(fg) is not int or fg not in (0, 1):
    fail(f"V4 operand_group check: chain {chain} invalid first_group {fg!r}")
  if type(slice_index) is not int or slice_index < 0:
    fail(f"V4 operand_group check: invalid slice_index {slice_index!r}")
  if type(operand_group) is not int or operand_group not in (0, 1):
    fail(f"V4 operand_group check: invalid operand_group {operand_group!r}")
  expected = (fg + slice_index) & 1
  if operand_group != expected:
    fail(
      f"V4 chain {chain} slice {slice_index}: operand_group {operand_group} != "
      f"(first_group={fg} + slice_index) mod 2 == {expected}"
    )


def _build_slot_policy_meta(policy: Mapping[str, Any]) -> dict[str, Any]:
  actions = list(policy.get("actions", ()))
  chains = list(policy.get("chains", ()))
  chain_actions = [a for a in actions if a.get("kind") == "chain"]
  if len(chain_actions) != len(chains):
    fail("policy chain actions count differs from chains[]")
  slot_counters: dict[int, int] = defaultdict(int)
  chain_meta: dict[int, dict[str, Any]] = {}
  event_to_chain: dict[int, int] = {}
  for c_idx, (ca, ch) in enumerate(zip(chain_actions, chains, strict=True)):
    lslot = int(ca["logical_slot"])
    bank = int(ca["bank"])
    ev = int(ca["event"])
    bpos = slot_counters[lslot]
    slot_counters[lslot] += 1
    m_active = int(ch["m_mask"]).bit_count() if "m_mask" in ch else int(ch["m"])
    n_active = int(ch["n_mask"]).bit_count() if "n_mask" in ch else int(ch["n"])
    k_val = int(ch["k"])
    chain_meta[c_idx] = {
      "chain": c_idx,
      "logical_slot": lslot,
      "block_pos": bpos,
      "bank": bank,
      "event": ev,
      "first_group": int(ch.get("first_group", 0)),
      "source": str(ch["source"]),
      "k": k_val,
      "slice_k": int(ch.get("slice_k", k_val)),
      "m_active": m_active,
      "n_active": n_active,
      "expected_macs": m_active * n_active * k_val,
    }
    event_to_chain[ev] = c_idx
  ops = list(policy.get("operations", ()))
  return {
    "chains": chain_meta,
    "event_to_chain": event_to_chain,
    "operations": ops,
    "task_pairs": int(policy.get("task_pairs", 0)),
    "has_preload": any(cm["source"] == "preload" for cm in chain_meta.values()),
  }


def _resolve_op_by_pc(
  ops: list[Mapping[str, Any]], slot_text: bytes | None, rel_pc: int, *, instances: int, where: str
) -> tuple[int, Mapping[str, Any]]:
  """Resolve `(op_idx, op_row)` from `rel_pc` (and preceding SELECT CSR when `slot_text` given)."""
  if not ops:
    fail(f"{where}: E2 accept rel_pc=0x{rel_pc:x} on policy with zero operations")
  if instances >= 2 and slot_text is not None and 4 <= rel_pc <= len(slot_text):
    prev_word = struct.unpack_from("<I", slot_text, rel_pc - 4)[0]
    sel_pattern = (_SELECTOR_CSR_ADDR << 20) | (5 << 12) | 0x73
    if (prev_word & 0xFFF07FFF) == sel_pattern:
      op_idx = (prev_word >> 15) & 31
      if not 0 <= op_idx < len(ops):
        fail(f"{where}: rel_pc=0x{rel_pc:x} SELECT op_idx={op_idx} out of range (len={len(ops)})")
      op_row = ops[op_idx]
      if not (int(op_row["pc_begin"]) <= rel_pc < int(op_row["pc_end"])):
        fail(
          f"{where}: rel_pc=0x{rel_pc:x} SELECT op_idx={op_idx} span "
          f"[{op_row['pc_begin']}, {op_row['pc_end']}) does not contain parent"
        )
      return op_idx, op_row
  matches = [
    (idx, op)
    for idx, op in enumerate(ops)
    if "pc_begin" in op and "pc_end" in op and int(op["pc_begin"]) <= rel_pc < int(op["pc_end"])
  ]
  if len(matches) != 1:
    fail(
      f"{where}: rel_pc=0x{rel_pc:x} matched {len(matches)} policy operations (expected unique operation)"
    )
  return matches[0]


@dataclass(slots=True)
class VerifiedLBeat:
  owner: tuple[int, int]
  phase_generation: int
  instance: int
  chain: int
  operand_group: int
  group_generation: int
  slice_index: int
  word: int | None
  data: int | None
  producer_kind: str | None
  source_lock_id: int | None
  move_txn: int | None
  side: str | None
  row_index: int | None


@dataclass(slots=True)
class VerifiedMBeat:
  owner: tuple[int, int]
  phase_generation: int
  instance: int
  chain: int
  bank: int
  operand_group: int
  group_generation: int
  slice_index: int
  source_kind: str
  parent_tag: int | None
  op_seq: int | None
  pe_block: int
  strip: int | None
  valid_lanes: int
  active_mask: int
  mt_index: int


@dataclass(slots=True)
class VerifiedDBeat:
  owner: tuple[int, int]
  phase_generation: int
  instance: int
  chain: int
  bank: int
  drain_txn: int | None
  row: int | None
  column: int | None
  data: int | None


@dataclass(slots=True)
class EdgeJoinFacts:
  edge: int
  l_beats: list[VerifiedLBeat]
  m_beats: list[VerifiedMBeat]
  d_beats: list[VerifiedDBeat]
  diag_zero_cancel_by_inst: dict[int, int]
  stall_bits_by_inst: dict[int, list[str]]
  stall_kind_by_inst: dict[int, str]
  edge_row_by_inst: dict[int, dict[str, Any]]
  edge_line_by_inst: dict[int, int]
  active_grant_by_inst: dict[int, dict[str, Any] | None]
  tile_live_am: int
  raw_injection_sources: list[str]
  raw_injection_hit: bool


@dataclass(slots=True)
class _ActiveParent:
  owner: tuple[int, int]
  phase_generation: int
  instance: int
  tag: int
  op_seq: int
  pc: int
  operation: int
  step: str
  cls: int
  chain: int
  bank: int
  move_key: int | None
  e2_edge: int
  mode_checked: bool = False
  seen_strips: set[tuple[int, int]] = field(default_factory=set)
  total_lanes: int = 0
  pipeline_retired: int | None = None
  rv_done_edge: int | None = None
  vme_rt_count: int = 0
  vme_drain_count: int = 0
  first_drain_ret_edge: int | None = None
  last_drain_ret_edge: int | None = None


@dataclass(slots=True)
class _PendingFill:
  chain: int
  grp: int
  producer_kind: str
  source_lock_id: int
  move_txn: int
  side: str
  words: tuple[int, ...]
  fill_edge: int
  next_word: int = 0


@dataclass(slots=True)
class JoinSummary:
  locked_run: str | None
  edges_streamed: int
  task_key_by_owner: dict[tuple[int, int], tuple[int, int, int, int, int]]
  seed_counts_by_owner: dict[tuple[int, int], int]
  macs_by_owner_chain: dict[tuple[int, int], Counter[int]]
  vrf_macs_by_owner_chain: dict[tuple[int, int], Counter[int]]
  preload_macs_by_owner_chain: dict[tuple[int, int], Counter[int]]
  vrf_mac_total_by_owner: dict[tuple[int, int], int]
  preload_mac_total_by_owner: dict[tuple[int, int], int]
  observed_banks_by_inst: dict[int, set[int]]
  observed_groups_by_inst_chain: dict[tuple[int, int], set[int]]
  max_group_gen: dict[tuple[int, int], int]
  chain_open_edge: dict[tuple[tuple[int, int], int], int]
  first_l_edge_by_inst_chain: dict[tuple[tuple[int, int], int, int], int]
  operand_release_edge: dict[tuple[tuple[int, int], int, int, int], int]
  last_mac_edge_by_chain: dict[tuple[tuple[int, int], int, int], int]
  end_retire_edge: dict[tuple[tuple[int, int], int], int]
  diag_zero_cancel_by_inst: dict[int, int]
  stall_hist_by_inst: dict[int, Counter[str]]
  l_beats_total: int
  m_beats_total: int
  d_beats_total: int
  e2_parents_total: int
  vme_rt_returns_total: int
  vme_drain_returns_total: int


class V4PhysicalJoinVerifier:
  """Streaming per-beat physical L/M/D/E2/return join engine (O(1) active state)."""

  def __init__(
    self,
    *,
    instances: int,
    policies_by_slot: Mapping[str, Mapping[str, Any]],
    slot_by_owner: Mapping[tuple[int, int], str],
    closed_grants: list[dict[str, Any]],
    expected_run: str | None = None,
    tile_id: int = 0,
    owner_task_keys: Mapping[tuple[int, int], tuple[int, int, int, int, int]] | None = None,
    text_bases_by_slot: Mapping[str, int] | None = None,
    slot_text_by_slot: Mapping[str, bytes] | None = None,
    strict: bool = True,
    expect_w4_stream: bool = True,
    expect_uce_stream: bool = True,
    allow_legacy_vrf_chain_lag: bool = False,
  ) -> None:
    if instances not in (1, 2, 3, 4):
      fail(f"unsupported physical instance count {instances}")
    if not slot_by_owner:
      fail("slot_by_owner must be non-empty")

    self.instances = instances
    self.policies_by_slot = policies_by_slot
    self.slot_by_owner = dict(slot_by_owner)
    self.closed_grants = closed_grants
    self.tile_id = tile_id
    self.strict = strict
    self.expect_w4_stream = expect_w4_stream and strict
    self.expect_uce_stream = expect_uce_stream and strict
    self.allow_legacy_vrf_chain_lag = allow_legacy_vrf_chain_lag and not strict

    self.known_owners = set(slot_by_owner.keys())
    self.owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
    self.owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
    for ctx, gen in self.known_owners:
      k16 = (ctx, gen & 0xFFFF)
      k32 = (ctx, gen & 0xFFFFFFFF)
      if k16 in self.owners_lo16:
        fail(f"ambiguous 16-bit ctx_generation alias on ctx {ctx}")
      if k32 in self.owners_lo32:
        fail(f"ambiguous 32-bit ctx_generation alias on ctx {ctx}")
      self.owners_lo16[k16] = (ctx, gen)
      self.owners_lo32[k32] = (ctx, gen)

    self.meta_by_slot = {s: _build_slot_policy_meta(pol) for s, pol in policies_by_slot.items()}
    self.text_bases_by_slot: dict[str, int] = (
      dict(text_bases_by_slot) if text_bases_by_slot is not None else {"A": 0x0, "B": 0x1000}
    )
    self.slot_text_by_slot: Mapping[str, bytes] | None = slot_text_by_slot

    self.locked_run: str | None = expected_run
    self.task_key_by_owner: dict[tuple[int, int], tuple[int, int, int, int, int]] = (
      dict(owner_task_keys) if owner_task_keys is not None else {}
    )

    # Phase/chain lifecycle state
    self._phase_open_edges: dict[tuple[tuple[int, int], int], tuple[int, int, dict[int, int]]] = {}
    self._chain_open_edge: dict[tuple[tuple[int, int], int], int] = {}
    self._active_chain_mk: dict[tuple[tuple[int, int], int, int], int] = {}
    self._chain_by_mk: dict[tuple[tuple[int, int], int, int], int] = {}

    # Active E2 parent tables (bounded by ROB/RS depth) + retired tag ring for return checks
    self._active_by_tag: dict[int, _ActiveParent] = {}
    self._active_by_owner_seq: dict[tuple[tuple[int, int], int], _ActiveParent] = {}
    self._retired_ring: deque[int] = deque()
    self._retired_parents: dict[int, _ActiveParent] = {}
    self._unreturned_parents: dict[int, _ActiveParent] = {}
    self._drain_e2_counts: Counter[tuple[tuple[int, int], int, int, int]] = Counter()
    self._drain_ret_counts: Counter[tuple[tuple[int, int], int, int, int]] = Counter()

    # Operand group / preload fill / drain state
    self._pending_fill: dict[tuple[tuple[int, int], int], _PendingFill] = {}
    self._grp_state: dict[tuple[tuple[int, int], int, int, int], dict[str, Any]] = {}
    self._tag_operand_meta: dict[tuple[tuple[int, int], int], tuple[int, int, int, int | None]] = {}
    self._operand_release_edge: dict[tuple[tuple[int, int], int, int, int], int] = {}
    self._group_reuse_transitions: list[tuple[tuple[int, int], int, int, int, int, int, int]] = []
    self._drain_row_beats: Counter[tuple[tuple[int, int], int, int, int, int]] = Counter()
    self._drain_row_next_col: dict[tuple[tuple[int, int], int, int, int, int], int] = {}
    self._drain_row_first_edge: dict[tuple[tuple[int, int], int, int, int, int], int] = {}

    # Aggregated authenticated counters (populated ONLY from verified per-beat records)
    self._edges_streamed = 0
    self._row_line_counter = 1
    self._seed_counts: dict[tuple[int, int], int] = dict.fromkeys(self.known_owners, 0)
    self._macs_by_owner_chain: dict[tuple[int, int], Counter[int]] = {
      o: Counter() for o in self.known_owners
    }
    self._vrf_macs_by_owner_chain: dict[tuple[int, int], Counter[int]] = {
      o: Counter() for o in self.known_owners
    }
    self._preload_macs_by_owner_chain: dict[tuple[int, int], Counter[int]] = {
      o: Counter() for o in self.known_owners
    }
    self._vrf_total: dict[tuple[int, int], int] = dict.fromkeys(self.known_owners, 0)
    self._preload_total: dict[tuple[int, int], int] = dict.fromkeys(self.known_owners, 0)
    self._observed_banks: dict[int, set[int]] = {i: set() for i in range(instances)}
    self._observed_groups: dict[tuple[int, int], set[int]] = defaultdict(set)
    self._max_group_gen: dict[tuple[int, int], int] = {}
    self._first_l_edge: dict[tuple[tuple[int, int], int, int], int] = {}
    self._last_mac_edge: dict[tuple[tuple[int, int], int, int], int] = {}
    self._last_mac_edge_by_slice: dict[tuple[tuple[int, int], int, int, int], int] = {}
    self._end_retire_edge: dict[tuple[tuple[int, int], int], int] = {}
    self._diag_zero_cancel: dict[int, int] = dict.fromkeys(range(instances), 0)
    self._stall_hist: dict[int, Counter[str]] = {i: Counter() for i in range(instances)}
    self._l_beats_total = 0
    self._m_beats_total = 0
    self._d_beats_total = 0
    self._e2_parents_total = 0
    self._vme_rt_total = 0
    self._vme_drain_total = 0

  def check_run(self, row: Mapping[str, Any], stream_name: str) -> None:
    r_run = row.get("run")
    if type(r_run) is not str or not r_run:
      fail(f"{stream_name}: missing run digest")
    if self.locked_run is None:
      self.locked_run = r_run
    elif r_run != self.locked_run:
      fail(
        f"separate_runs_stitched_into_full_pool / cross_run_or_adjacent_edge_stitching: "
        f"{stream_name} run {r_run!r} != {self.locked_run!r}"
      )
    if "tile" in row and row["tile"] is not None and int(row["tile"]) != self.tile_id:
      fail(f"cross_tile_stitching: {stream_name} tile {row['tile']} != {self.tile_id}")

  def resolve_full_owner(self, owner_obj: Any, where: str) -> tuple[int, int]:
    if not isinstance(owner_obj, Mapping):
      fail(f"{where}: missing owner mapping")
    if "tile_id" in owner_obj and owner_obj["tile_id"] is not None:
      if int(owner_obj["tile_id"]) != self.tile_id:
        fail(f"{where}: foreign owner tile_id {owner_obj['tile_id']} != {self.tile_id}")
    elif self.strict:
      fail(f"{where}: owner missing tile_id")
    ctx, raw_gen = extract_owner_pair(owner_obj, where)
    own = resolve_owner(ctx, raw_gen, self.known_owners, self.owners_lo16, self.owners_lo32, where)
    if isinstance(owner_obj.get("task_key"), Mapping):
      tk = extract_task_key(owner_obj, where)
      prev = self.task_key_by_owner.get(own)
      if prev is not None and prev != tk:
        fail(f"conflicting_task_key: {where} owner {own} task_key {tk} != {prev}")
      self.task_key_by_owner[own] = tk
    elif self.strict:
      fail(f"{where}: owner {own} missing full 5-tuple task_key")
    return own

  def _expected_inst_for_chain(
    self, grant: dict[str, Any], owner: tuple[int, int], chain: int, where: str
  ) -> int:
    cmeta = self.meta_by_slot[self.slot_by_owner[owner]]["chains"].get(chain)
    if cmeta is None:
      fail(f"{where}: unknown chain {chain} for owner {owner}")
    if self.instances == 1:
      return 0
    s2i: dict[int, int] = grant.get("slot_to_inst") or {}
    lslot = int(cmeta["logical_slot"])
    if lslot in s2i:
      return s2i[lslot]
    return -1

  def _retire_parent_from_active(self, parent: _ActiveParent) -> None:
    self._active_by_tag.pop(parent.tag, None)
    self._active_by_owner_seq.pop((parent.owner, parent.op_seq), None)
    if parent.tag not in self._retired_parents:
      self._retired_ring.append(parent.tag)
      self._retired_parents[parent.tag] = parent
      while len(self._retired_ring) > _RETIRED_TAG_RING_LIMIT:
        old_t = self._retired_ring.popleft()
        self._retired_parents.pop(old_t, None)

  def _lookup_parent_by_tag(self, tag: int) -> _ActiveParent | None:
    p = self._active_by_tag.get(tag)
    if p is not None:
      return p
    p = self._unreturned_parents.get(tag)
    if p is not None:
      return p
    return self._retired_parents.get(tag)

  def _maybe_clear_unreturned(self, parent: _ActiveParent) -> None:
    if parent.step == "drain":
      if parent.vme_drain_count >= 4 and (self.instances == 1 or parent.rv_done_edge is not None):
        self._unreturned_parents.pop(parent.tag, None)
    else:
      if parent.vme_rt_count == 1 and (self.instances == 1 or parent.pipeline_retired is not None):
        self._unreturned_parents.pop(parent.tag, None)

  def _check_chain_route_state(
    self, row: Mapping[str, Any], bank: int, chain: int, move_key: int | None, where: str
  ) -> None:
    chains_arr = row.get("chains")
    if not isinstance(chains_arr, list) or len(chains_arr) != 2:
      return
    st = chains_arr[bank]
    if not isinstance(st, Mapping):
      fail(f"{where}: edges.chains[{bank}] is null during active chain {chain}")
    if uint(dict(st), "logical_chain", 6) != chain or uint(dict(st), "am_bank", 1) != bank:
      fail(f"{where}: edges.chains[{bank}]={st} disagrees with (chain={chain}, bank={bank})")
    if move_key is not None and uint(dict(st), "move_key", 32) != move_key:
      fail(f"{where}: edges.chains[{bank}].move_key={st.get('move_key')} != chain move_key={move_key}")

  def _register_phase_open(self, cur_edge: int, item: Mapping[str, Any]) -> None:
    p_own = self.resolve_full_owner(item.get("owner"), f"edges.phase_open@{cur_edge}")
    gg = int(item.get("grant_generation", 0))
    slot_to_inst: dict[int, int] = {}
    if self.instances == 1:
      omap = 1
      slot_to_inst[0] = 0
    else:
      mapping = item.get("mapping")
      if not isinstance(mapping, list) or len(mapping) != 2:
        fail(f"edges.phase_open@{cur_edge}: missing 2-slot mapping {mapping!r}")
      omap = int(mapping[0]) | int(mapping[1])
      for lslot, smask in enumerate(mapping):
        sm = int(smask)
        if sm == 0:
          continue
        if sm.bit_count() != 1:
          if self.strict:
            fail(f"edges.phase_open@{cur_edge}: slot {lslot} non-singleton mask {sm:#x}")
          continue
        slot_to_inst[lslot] = sm.bit_length() - 1
    self._phase_open_edges[(p_own, cur_edge)] = (omap, gg, slot_to_inst)
    for g in self.closed_grants:
      if g["owner"] == p_own and int(g["t_open"]) == cur_edge:
        if gg > 0:
          if int(g["phase_generation"]) == 0:
            g["phase_generation"] = gg
          elif int(g["phase_generation"]) != gg:
            fail(
              f"edges.phase_open@{cur_edge}: owner {p_own} grant_generation {gg} "
              f"!= w1 ticket_key {g['phase_generation']}"
            )
        g["slot_to_inst"] = dict(slot_to_inst)
        break

  def _register_chain_open(self, cur_edge: int, item: Mapping[str, Any]) -> None:
    c_own = self.resolve_full_owner(item.get("owner"), f"edges.chain_open@{cur_edge}")
    s_meta = self.meta_by_slot[self.slot_by_owner[c_own]]
    ch_o: int | None = None
    if item.get("logical_chain") is not None:
      ch_o = uint(dict(item), "logical_chain")
    elif item.get("logical_slot") is not None:
      ev_id = uint(dict(item), "logical_slot")
      ch_o = s_meta["event_to_chain"].get(ev_id)
    if ch_o is None or ch_o not in s_meta["chains"]:
      fail(f"edges.chain_open@{cur_edge}: unknown chain for owner {c_own} item={item}")
    self._chain_open_edge.setdefault((c_own, ch_o), cur_edge)
    g = find_grant_for_owner(self.closed_grants, cur_edge, c_own)
    if g is None:
      fail(f"edges.chain_open@{cur_edge}: owner {c_own} chain {ch_o} outside active phase grant")
    gg_raw = item.get("grant_generation")
    pg = int(g["phase_generation"])
    if gg_raw is not None:
      gg_i = int(gg_raw)
      if pg > 0 and gg_i != pg:
        fail(f"edges.chain_open@{cur_edge}: grant_generation {gg_i} != active phase {pg}")
      pg = gg_i
    if item.get("move_key") is not None:
      mk = uint(dict(item), "move_key", 32)
      prev_ch = self._chain_by_mk.get((c_own, pg, mk))
      if prev_ch is not None and prev_ch != ch_o:
        fail(f"edges.chain_open@{cur_edge}: move_key {mk:#x} collides between chains {prev_ch} and {ch_o}")
      self._active_chain_mk[(c_own, pg, ch_o)] = mk
      self._chain_by_mk[(c_own, pg, mk)] = ch_o

  def step_edge(
    self,
    cur_edge: int,
    e_batch: Sequence[dict[str, Any]],
    s_batch: Sequence[dict[str, Any]],
    u_batch: Sequence[dict[str, Any]] = (),
    w4_batch: Sequence[dict[str, Any]] = (),
  ) -> EdgeJoinFacts:
    """Authenticate one DUT edge across all streams and return verified L/M/D facts."""
    # ---- 0. Index w4_payload preload responses at cur_edge ----
    w4_preload_by_owner: dict[tuple[int, int], list[tuple[str, int, int, str, int, tuple[int, ...]]]] = (
      defaultdict(list)
    )
    for wrow in w4_batch:
      self.check_run(wrow, "w4_payload")
      if (
        str(wrow.get("path_kind", "")) == "vec_rsp"
        and int(wrow.get("visible", 0)) == 0
        and wrow.get("producer_kind") not in (None, "bypass")
      ):
        w_own = self.resolve_full_owner(wrow.get("owner"), f"w4_payload.vec_rsp@{cur_edge}")
        prod = str(wrow["producer_kind"])
        if self.expect_w4_stream:
          slock = uint(wrow, "source_lock_id")
          mtxn = parse_uint_or_hex(wrow.get("move_txn", "0x0"), f"w4_payload.move_txn@{cur_edge}")
          pside_raw = wrow.get("preload_side")
          if not isinstance(pside_raw, str) or not pside_raw:
            fail(f"w4_payload.vec_rsp@{cur_edge}: missing preload_side")
          req_seq = parse_uint_or_hex(wrow.get("req_id", "0x0"), f"w4_payload.req_id@{cur_edge}") >> 8
          phex = wrow.get("payload_hex")
          if not isinstance(phex, str) or len(phex) != 64:
            fail(f"w4_payload.vec_rsp@{cur_edge}: missing 32-byte payload_hex")
          words: tuple[int, ...] = struct.unpack("<8I", bytes.fromhex(phex))
          w4_preload_by_owner[w_own].append((prod, slock, mtxn, pside_raw, req_seq, words))

    # ---- 1. Index uce_issue batch at cur_edge (e2_accept, return, END retire) ----
    uce_e2_rows: list[tuple[tuple[int, int], int, int, int]] = []
    uce_return_rows: list[tuple[tuple[int, int], str, int | None, int | None]] = []
    for urow in u_batch:
      self.check_run(urow, "uce_issue")
      ustg = str(urow.get("stage", ""))
      if ustg == "retire":
        insn_raw = urow.get("insn_word")
        if insn_raw is not None:
          insn = parse_uint_or_hex(insn_raw, f"uce_issue.insn_word@{cur_edge}")
          if (insn & V4_CHAIN_END_MASK) == V4_CHAIN_END_MATCH:
            ch_end = (insn >> 15) & 0x1F
            u_own = self.resolve_full_owner(urow.get("owner"), f"uce_issue.retire@{cur_edge}")
            self._end_retire_edge.setdefault((u_own, ch_end), cur_edge)
      elif ustg == "e2_accept":
        u_own = self.resolve_full_owner(urow.get("owner"), f"uce_issue.e2_accept@{cur_edge}")
        u_seq = uint(urow, "op_seq", 32)
        u_pc = parse_uint_or_hex(urow.get("pc"), f"uce_issue.e2_accept.pc@{cur_edge}")
        u_ptag = parse_uint_or_hex(urow.get("parent_tag"), f"uce_issue.e2_accept.parent_tag@{cur_edge}")
        uce_e2_rows.append((u_own, u_ptag, u_seq, u_pc))
      elif ustg == "return":
        rsrc = str(urow.get("return_source", ""))
        if rsrc in ("vme_rt", "vme_drain"):
          u_own = self.resolve_full_owner(urow.get("owner"), f"uce_issue.return@{cur_edge}")
          u_ptag_opt = (
            parse_uint_or_hex(urow["parent_tag"], f"uce_issue.return.parent_tag@{cur_edge}")
            if urow.get("parent_tag") is not None
            else None
          )
          u_seq_opt = uint(urow, "op_seq", 32) if urow.get("op_seq") is not None else None
          uce_return_rows.append((u_own, rsrc, u_ptag_opt, u_seq_opt))

    # ---- 2. Process edges.jsonl batch at cur_edge ----
    edge_row_by_inst: dict[int, dict[str, Any]] = {}
    edge_line_by_inst: dict[int, int] = {}
    active_grant_by_inst: dict[int, dict[str, Any] | None] = {
      i: find_grant_for_inst(self.closed_grants, cur_edge, i) for i in range(self.instances)
    }
    tile_live_am = 0
    raw_inj_sources: list[str] = []
    raw_inj_hit = False

    edges_l_by_inst: dict[int, list[dict[str, Any]]] = defaultdict(list)
    edges_op_fill_by_inst: dict[int, list[dict[str, Any]]] = defaultdict(list)
    edges_comp_by_inst: dict[int, list[dict[str, Any]]] = defaultdict(list)
    edges_d_by_inst: dict[int, list[dict[str, Any]]] = defaultdict(list)
    edges_vec_rsp_by_owner_seq: dict[tuple[tuple[int, int], int], dict[str, Any]] = {}
    edges_fe_e2_matched: set[tuple[tuple[int, int], int]] = set()
    uce_e2_by_owner_tag: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
    for u_own, u_ptag, u_seq, u_pc in uce_e2_rows:
      if (u_own, u_ptag) in uce_e2_by_owner_tag:
        fail(f"uce_issue.e2_accept@{cur_edge}: duplicate parent_tag {u_ptag:#x} for owner {u_own}")
      uce_e2_by_owner_tag[(u_own, u_ptag)] = (u_seq, u_pc)

    if e_batch:
      self._edges_streamed += 1
      if len(e_batch) != self.instances:
        fail(f"edges.jsonl edge {cur_edge}: expected {self.instances} rows, got {len(e_batch)}")
      seen_inst_mask = 0
      for row in e_batch:
        self._row_line_counter += 1
        self.check_run(row, "edges")
        inst = uint(row, "instance", 4)
        if inst >= self.instances or (seen_inst_mask & (1 << inst)):
          fail(f"edges.jsonl edge {cur_edge}: invalid or duplicate instance {inst}")
        seen_inst_mask |= 1 << inst
        edge_row_by_inst[inst] = row
        edge_line_by_inst[inst] = self._row_line_counter

        # Raw injection flags on edges.vector / edges.operand
        vec_obj = row.get("vector")
        if isinstance(vec_obj, Mapping):
          if int(vec_obj.get("injected", 0)) == 1:
            raw_inj_hit = True
            if "edges.vector.injected" not in raw_inj_sources:
              raw_inj_sources.append("edges.vector.injected")
          if vec_obj.get("stage") == "response" and int(vec_obj.get("write", 0)) == 0:
            v_own = resolve_owner(
              uint(dict(vec_obj), "ctx_slot", 1),
              uint(dict(vec_obj), "ctx_generation"),
              self.known_owners,
              self.owners_lo16,
              self.owners_lo32,
              f"edges.vector@{cur_edge}",
            )
            edges_vec_rsp_by_owner_seq[(v_own, uint(dict(vec_obj), "op_seq", 32))] = dict(vec_obj)
        for op_ev in row.get("operand") or ():
          if isinstance(op_ev, Mapping) and int(op_ev.get("injected", 0)) == 1:
            raw_inj_hit = True
            if "edges.operand.injected" not in raw_inj_sources:
              raw_inj_sources.append("edges.operand.injected")

        # bank_live tracking
        blive = int(row.get("bank_live") or 0)
        tile_live_am += blive.bit_count()
        for bk in (0, 1):
          if (blive >> bk) & 1:
            self._observed_banks[inst].add(bk)

        # Validate row owner / phase_generation against active grant
        active_g = active_grant_by_inst[inst]
        if row.get("owner") is not None:
          row_own = self.resolve_full_owner(row["owner"], f"edges.owner@{cur_edge}")
          if active_g is None or active_g["owner"] != row_own:
            fail(
              f"edges.jsonl edge {cur_edge} inst {inst}: row owner {row_own} "
              f"disagrees with active phase grant {active_g}"
            )
          rpg = row.get("phase_generation")
          if rpg is not None:
            pg_int = int(rpg)
            if int(active_g["phase_generation"]) == 0:
              active_g["phase_generation"] = pg_int
            elif active_g.get("edges_phase_gen") is None:
              if self.strict and int(active_g["phase_generation"]) != pg_int:
                fail(
                  f"edges.jsonl edge {cur_edge} inst {inst}: phase_generation {pg_int} "
                  f"!= active grant phase_generation {active_g['phase_generation']}"
                )
              active_g["edges_phase_gen"] = pg_int
              active_g["phase_generation"] = pg_int
            elif int(active_g["edges_phase_gen"]) != pg_int:
              fail(
                f"edges.jsonl edge {cur_edge} inst {inst}: phase_generation {pg_int} "
                f"!= {active_g['edges_phase_gen']}"
              )

        # phase_open and chain_open events in entries/transport
        for fld in ("entries", "transport"):
          for item in row.get(fld) or ():
            stg = str(item.get("stage", ""))
            if stg == "phase_open" and isinstance(item.get("owner"), Mapping):
              self._register_phase_open(cur_edge, item)
            elif stg == "chain_open" and isinstance(item.get("owner"), Mapping):
              self._register_chain_open(cur_edge, item)

      if seen_inst_mask != (1 << self.instances) - 1:
        fail(f"edges.jsonl edge {cur_edge}: incomplete instance mask {seen_inst_mask:#x}")

      if self.instances > 1:
        for g in self.closed_grants:
          if int(g["t_open"]) == cur_edge and (g["owner"], cur_edge) not in self._phase_open_edges:
            fail(
              f"phase_release_mask_mismatch_mapping: missing edges.phase_open "
              f"for owner {g['owner']} at edge {cur_edge}"
            )

      # Pass 2 on e_batch: frontend E2/mode/rv_done, L, operand, compute, D
      for inst in range(self.instances):
        row = edge_row_by_inst[inst]
        active_g = active_grant_by_inst[inst]

        # Frontend E2 / mode / rv_done (MULTI)
        for fev in row.get("frontend") or ():
          fstg = str(fev.get("stage", ""))
          if fstg == "e2":
            self._handle_multi_frontend_e2(cur_edge, fev, uce_e2_by_owner_tag, edges_fe_e2_matched)
          elif fstg == "mode":
            tag_id = uint(fev, "tag")
            p = self._active_by_tag.get(tag_id)
            if int(fev.get("accepted", 0)) != 1 or p is None:
              fail(f"edges.frontend.mode@{cur_edge}: rejected or unknown parent tag {tag_id:#x}")
            if p.mode_checked or cur_edge <= p.e2_edge:
              fail(f"edges.frontend.mode@{cur_edge}: duplicate or premature mode check for {tag_id:#x}")
            if self.strict:
              if uint(fev, "ctx_slot", 1) != p.owner[0] or uint(fev, "class", 4) != p.cls:
                fail(f"edges.frontend.mode@{cur_edge}: owner/class mismatch for tag {tag_id:#x}")
              if fev.get("pc") is not None and uint(fev, "pc", 32) != p.pc:
                fail(f"edges.frontend.mode@{cur_edge}: pc mismatch for tag {tag_id:#x}")
            p.mode_checked = True
          elif fstg == "rv_done":
            d_ctx = uint(fev, "ctx_slot", 1)
            d_gen = uint(fev, "ctx_generation", 16)
            d_seq = uint(fev, "op_seq", 32)
            d_own = resolve_owner(
              d_ctx, d_gen, self.known_owners, self.owners_lo16, self.owners_lo32, f"rv_done@{cur_edge}"
            )
            p_dr = self._active_by_owner_seq.get((d_own, d_seq))
            if p_dr is None or p_dr.step != "drain":
              fail(f"edges.frontend.rv_done@{cur_edge}: unknown or non-drain op_seq={d_seq} owner={d_own}")
            p_dr.rv_done_edge = cur_edge
            self._retire_parent_from_active(p_dr)
            self._maybe_clear_unreturned(p_dr)

        # L / operand / compute / D raw extraction per instance
        if self.instances > 1:
          for litem in row.get("L") or ():
            l_own = resolve_owner(
              uint(litem, "ctx_slot", 1),
              uint(litem, "ctx_generation"),
              self.known_owners,
              self.owners_lo16,
              self.owners_lo32,
              f"edges.L@{cur_edge}",
            )
            l_pg = uint(litem, "phase_generation")
            if (
              active_g is None
              or active_g["owner"] != l_own
              or int(active_g["phase_generation"]) not in (0, l_pg)
            ):
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: edges.L@{cur_edge} inst {inst} "
                f"owner/phase ({l_own}, {l_pg}) != active grant {active_g}"
              )
            edges_l_by_inst[inst].append(litem)

          for op in row.get("operand") or ():
            ostg = str(op.get("stage", ""))
            if ostg == "fill":
              edges_op_fill_by_inst[inst].append(op)
            elif ostg in ("consume", "release"):
              self._handle_multi_operand_event(cur_edge, inst, active_g, op)

          for dr in row.get("D") or ():
            edges_d_by_inst[inst].append(dr)

        for comp in row.get("compute") or ():
          edges_comp_by_inst[inst].append(comp)

    # ---- 3. Cross-check uce_issue.e2_accept: MULTI bijection vs N=1 registration ----
    if self.instances == 1:
      for u_own, u_ptag, u_seq, u_pc in uce_e2_rows:
        self._register_n1_e2_accept(cur_edge, u_own, u_ptag, u_seq, u_pc)
    elif self.expect_uce_stream:
      unmatched_u = set(uce_e2_by_owner_tag.keys()) - edges_fe_e2_matched
      if unmatched_u:
        fail(
          f"uce_issue/edges E2 parity mismatch at edge {cur_edge}: "
          f"uce_issue.e2_accept without edges.frontend.e2: {sorted(unmatched_u)}"
        )

    # ---- 4. Bucket stall_and_am batch at cur_edge ----
    stall_fills: dict[int, list[tuple[tuple[int, int], dict[str, Any]]]] = defaultdict(list)
    stall_ls: dict[int, list[tuple[tuple[int, int], dict[str, Any]]]] = defaultdict(list)
    stall_ms: dict[int, list[tuple[tuple[int, int], dict[str, Any]]]] = defaultdict(list)
    stall_ds: dict[int, list[tuple[tuple[int, int], dict[str, Any]]]] = defaultdict(list)
    zero_cancel_blocks: set[tuple[int, int]] = set()
    diag_zc_at_edge: dict[int, int] = {}
    stall_bits_at_edge: dict[int, list[str]] = defaultdict(list)
    stall_kind_by_inst: dict[int, str] = {}

    for srow in s_batch:
      self.check_run(srow, "stall_and_am")
      s_inst = uint(srow, "instance", 4)
      if s_inst >= self.instances:
        fail(f"stall_and_am@{cur_edge}: instance {s_inst} >= {self.instances}")
      sdk = str(srow.get("source_delivery_kind", ""))
      if sdk:
        stall_kind_by_inst[s_inst] = sdk
      sbits_raw = srow.get("stall_bits", [])
      if isinstance(sbits_raw, list):
        for bn in sbits_raw:
          bns = str(bn)
          self._stall_hist[s_inst][bns] += 1
          if bns not in stall_bits_at_edge[s_inst]:
            stall_bits_at_edge[s_inst].append(bns)
      elif sbits_raw:
        sbits = parse_uint_or_hex(sbits_raw, "stall_and_am.stall_bits")
        for bi, bname in enumerate(V4_STALL_NAMES):
          if (sbits >> bi) & 1:
            self._stall_hist[s_inst][bname] += 1
            if bname not in stall_bits_at_edge[s_inst]:
              stall_bits_at_edge[s_inst].append(bname)

      pe_blk_opt = int(srow["pe_block"]) if srow.get("pe_block") is not None else 0
      if sdk == "diag_zero_or_cancel" or int(srow.get("diag_zero_or_cancel", 0)) == 1:
        self._diag_zero_cancel[s_inst] += 1
        diag_zc_at_edge[s_inst] = diag_zc_at_edge.get(s_inst, 0) + 1
        zero_cancel_blocks.add((s_inst, pe_blk_opt))
        continue
      if sdk not in ("preload_fill", "preload_l_write", "preload_mac", "vrf_mac", "am_drain"):
        continue
      if sdk in ("preload_mac", "vrf_mac"):
        amask = parse_uint_or_hex(srow.get("active_mask", "0x0"), "stall_and_am.active_mask")
        eff = int(srow.get("effective_work", 0))
        if eff <= 0 or amask == 0:
          self._diag_zero_cancel[s_inst] += 1
          diag_zc_at_edge[s_inst] = diag_zc_at_edge.get(s_inst, 0) + 1
          zero_cancel_blocks.add((s_inst, pe_blk_opt))
          continue
      if srow.get("owner") is None:
        fail(f"stall_and_am.{sdk}@{cur_edge} inst {s_inst}: missing owner")
      s_own = self.resolve_full_owner(srow["owner"], f"stall_and_am.{sdk}@{cur_edge}")
      if sdk in ("preload_mac", "vrf_mac") and not e_batch:
        fail(
          f"edges/stall_and_am MAC parity mismatch at edge {cur_edge} inst {s_inst}: "
          f"orphan stall_and_am.{sdk} without edges.jsonl row"
        )
      active_g = active_grant_by_inst[s_inst]
      if active_g is None or active_g["owner"] != s_own:
        fail(
          f"cross_instance_or_cross_owner_stitching: stall_and_am.{sdk}@{cur_edge} inst {s_inst} "
          f"owner {s_own} disagrees with active grant {active_g}"
        )
      if self.strict and s_inst in edge_row_by_inst:
        erow = edge_row_by_inst[s_inst]
        if erow.get("owner") is None or erow.get("phase_generation") is None:
          fail(
            f"edges/stall_and_am@{cur_edge} inst {s_inst}: missing edges.owner/phase_generation "
            f"during {sdk}"
          )
      if sdk == "preload_fill":
        stall_fills[s_inst].append((s_own, srow))
      elif sdk == "preload_l_write":
        stall_ls[s_inst].append((s_own, srow))
      elif sdk in ("preload_mac", "vrf_mac"):
        stall_ms[s_inst].append((s_own, srow))
      elif sdk == "am_drain":
        stall_ds[s_inst].append((s_own, srow))

    # ---- 5. Bidirectional 1:1 L matching (fill + preload_l_write <-> w4_payload & edges.L) ----
    verified_l = self._verify_edge_l(
      cur_edge,
      active_grant_by_inst,
      stall_fills,
      stall_ls,
      edges_op_fill_by_inst,
      edges_l_by_inst,
      w4_preload_by_owner,
      edges_vec_rsp_by_owner_seq,
    )

    # ---- 6. Bidirectional 1:1 M matching (edges.compute <-> stall_and_am MAC <-> E2/group) ----
    verified_m = self._verify_edge_m(
      cur_edge,
      active_grant_by_inst,
      edge_row_by_inst,
      edges_comp_by_inst,
      stall_ms,
      zero_cancel_blocks,
      diag_zc_at_edge,
    )

    # ---- 7. Bidirectional 1:1 D matching (edges.D <-> stall_and_am.am_drain <-> chain_open) ----
    verified_d = self._verify_edge_d(
      cur_edge, active_grant_by_inst, edge_row_by_inst, edges_d_by_inst, stall_ds
    )

    # ---- 8. Verify edges.pipeline returns (MULTI) & uce_issue returns (N=1 & MULTI) ----
    if e_batch and self.instances > 1:
      for inst in range(self.instances):
        self._verify_multi_pipeline_returns(
          cur_edge, inst, active_grant_by_inst[inst], edge_row_by_inst[inst]
        )
    for u_own, rsrc, u_ptag_opt, u_seq_opt in uce_return_rows:
      self._verify_uce_return(cur_edge, u_own, rsrc, u_ptag_opt, u_seq_opt)

    return EdgeJoinFacts(
      edge=cur_edge,
      l_beats=verified_l,
      m_beats=verified_m,
      d_beats=verified_d,
      diag_zero_cancel_by_inst=diag_zc_at_edge,
      stall_bits_by_inst=dict(stall_bits_at_edge),
      stall_kind_by_inst=stall_kind_by_inst,
      edge_row_by_inst=edge_row_by_inst,
      edge_line_by_inst=edge_line_by_inst,
      active_grant_by_inst=active_grant_by_inst,
      tile_live_am=tile_live_am,
      raw_injection_sources=raw_inj_sources,
      raw_injection_hit=raw_inj_hit,
    )

  def _handle_multi_frontend_e2(
    self,
    cur_edge: int,
    fev: Mapping[str, Any],
    uce_e2_by_owner_tag: Mapping[tuple[tuple[int, int], int], tuple[int, int]],
    edges_fe_e2_matched: set[tuple[tuple[int, int], int]],
  ) -> None:
    if int(fev.get("armed", 0)) != 1:
      fail(f"edges.frontend.e2@{cur_edge}: unarmed E2 event")
    tag_id = uint(dict(fev), "tag")
    f_ctx = uint(dict(fev), "ctx_slot", 1)
    t_ctx, t_gen_lo16, t_seq = tag_key(tag_id)
    if t_ctx != f_ctx:
      fail(f"edges.frontend.e2@{cur_edge}: tag ctx {t_ctx} != ctx_slot {f_ctx}")
    f_own = resolve_owner(
      f_ctx,
      t_gen_lo16,
      self.known_owners,
      self.owners_lo16,
      self.owners_lo32,
      f"edges.frontend.e2@{cur_edge}",
    )
    imask = uint(dict(fev), "instance_mask", 4)
    if imask == 0 or imask >= (1 << self.instances) or imask.bit_count() != 1:
      fail(f"edges.frontend.e2@{cur_edge}: invalid singleton instance_mask {imask:#x}")
    p_inst = imask.bit_length() - 1
    g_pi = find_grant_for_inst(self.closed_grants, cur_edge, p_inst)
    if g_pi is None or g_pi["owner"] != f_own:
      fail(f"edges.frontend.e2@{cur_edge}: owner {f_own} lacks active grant on inst {p_inst}")
    pg = int(g_pi["phase_generation"])
    sname = self.slot_by_owner[f_own]
    s_meta = self.meta_by_slot[sname]
    op_idx = uint(dict(fev), "operation", 6)
    ops = s_meta["operations"]
    if op_idx >= len(ops):
      fail(f"edges.frontend.e2@{cur_edge}: unauthorized operation index {op_idx}")
    op_row = ops[op_idx]
    step = str(op_row["step"])
    cls = uint(dict(fev), "class", 4)
    if cls != _STEP_TO_CLASS.get(step):
      fail(f"edges.frontend.e2@{cur_edge}: class {cls} disagrees with op[{op_idx}].step={step!r}")
    ch_idx = int(op_row["chain"])
    cmeta = s_meta["chains"][ch_idx]
    exp_bk = int(cmeta["bank"])
    am_bk = uint(dict(fev), "am_bank", 1)
    if am_bk != exp_bk:
      fail(f"edges.frontend.e2@{cur_edge}: am_bank {am_bk} != policy bank {exp_bk} for chain {ch_idx}")
    exp_inst = self._expected_inst_for_chain(g_pi, f_own, ch_idx, f"edges.frontend.e2@{cur_edge}")
    if exp_inst >= 0 and p_inst != exp_inst:
      fail(
        f"edges.frontend.e2@{cur_edge}: inst {p_inst} != slot_to_inst[{cmeta['logical_slot']}]={exp_inst} "
        f"for chain {ch_idx}"
      )
    pc_val = uint(dict(fev), "pc", 32)
    if self.strict:
      rel_pc = pc_val - self.text_bases_by_slot[sname]
      if "pc_begin" in op_row and "pc_end" in op_row:
        if not (int(op_row["pc_begin"]) <= rel_pc < int(op_row["pc_end"])):
          fail(
            f"edges.frontend.e2@{cur_edge}: rel_pc=0x{rel_pc:x} outside op[{op_idx}] "
            f"[{op_row['pc_begin']}, {op_row['pc_end']})"
          )
      if self.slot_text_by_slot is not None:
        dec_idx, _dec_op = _resolve_op_by_pc(
          ops, self.slot_text_by_slot[sname], rel_pc, instances=self.instances, where=f"e2@{cur_edge}"
        )
        if dec_idx != op_idx:
          fail(f"edges.frontend.e2@{cur_edge}: operation {op_idx} != ELF SELECT operation {dec_idx}")
    mk_val = uint(dict(fev), "move_key", 32) if fev.get("move_key") is not None else None
    exp_mk = self._active_chain_mk.get((f_own, pg, ch_idx))
    if exp_mk is not None:
      if mk_val != exp_mk:
        fail(
          f"edges.frontend.e2@{cur_edge}: move_key {mk_val} != chain_open move_key {exp_mk} "
          f"for chain {ch_idx}"
        )
    elif self.strict:
      fail(f"edges.frontend.e2@{cur_edge}: chain {ch_idx} E2 before chain_open (owner={f_own}, pg={pg})")
    if self.expect_uce_stream:
      u_info = uce_e2_by_owner_tag.get((f_own, tag_id))
      if u_info is None:
        fail(
          f"uce_issue/edges E2 parity mismatch at edge {cur_edge}: "
          f"edges.frontend.e2 tag {tag_id:#x} owner {f_own} missing from uce_issue.e2_accept"
        )
      u_seq, u_pc = u_info
      if u_seq != t_seq or u_pc != pc_val:
        fail(
          f"uce_issue/edges E2 parity mismatch at edge {cur_edge}: tag {tag_id:#x} "
          f"uce=(seq={u_seq}, pc=0x{u_pc:x}) != edges=(seq={t_seq}, pc=0x{pc_val:x})"
        )
      edges_fe_e2_matched.add((f_own, tag_id))
    if tag_id in self._active_by_tag or (f_own, t_seq) in self._active_by_owner_seq:
      fail(f"edges.frontend.e2@{cur_edge}: duplicate live parent tag {tag_id:#x} / op_seq {t_seq}")
    parent = _ActiveParent(
      owner=f_own,
      phase_generation=pg,
      instance=p_inst,
      tag=tag_id,
      op_seq=t_seq,
      pc=pc_val,
      operation=op_idx,
      step=step,
      cls=cls,
      chain=ch_idx,
      bank=am_bk,
      move_key=exp_mk if exp_mk is not None else mk_val,
      e2_edge=cur_edge,
    )
    self._active_by_tag[tag_id] = parent
    self._active_by_owner_seq[(f_own, t_seq)] = parent
    self._unreturned_parents[tag_id] = parent
    self._e2_parents_total += 1
    if step == "seed":
      self._seed_counts[f_own] += 1
    elif step == "drain":
      self._drain_e2_counts[(f_own, pg, p_inst, ch_idx)] += 1

  def _register_n1_e2_accept(
    self, cur_edge: int, u_own: tuple[int, int], u_ptag: int, u_seq: int, u_pc: int
  ) -> None:
    g = find_grant_for_inst(self.closed_grants, cur_edge, 0)
    if g is None or g["owner"] != u_own:
      fail(f"N=1 uce_issue.e2_accept@{cur_edge}: owner {u_own} lacks active grant on inst 0")
    pg = int(g["phase_generation"])
    sname = self.slot_by_owner[u_own]
    s_meta = self.meta_by_slot[sname]
    rel_pc = u_pc - self.text_bases_by_slot[sname]
    op_idx, op_row = _resolve_op_by_pc(
      s_meta["operations"], None, rel_pc, instances=1, where=f"N=1 uce_issue.e2_accept@{cur_edge}"
    )
    step = str(op_row["step"])
    ch_idx = int(op_row["chain"])
    cmeta = s_meta["chains"][ch_idx]
    bank = int(cmeta["bank"])
    exp_mk = self._active_chain_mk.get((u_own, pg, ch_idx))
    if self.strict and exp_mk is None:
      fail(f"N=1 uce_issue.e2_accept@{cur_edge}: chain {ch_idx} E2 before chain_open")
    if u_ptag in self._active_by_tag or (u_own, u_seq) in self._active_by_owner_seq:
      fail(f"N=1 uce_issue.e2_accept@{cur_edge}: duplicate parent_tag {u_ptag:#x} / op_seq {u_seq}")
    parent = _ActiveParent(
      owner=u_own,
      phase_generation=pg,
      instance=0,
      tag=u_ptag,
      op_seq=u_seq,
      pc=u_pc,
      operation=op_idx,
      step=step,
      cls=_STEP_TO_CLASS[step],
      chain=ch_idx,
      bank=bank,
      move_key=exp_mk,
      e2_edge=cur_edge,
      mode_checked=True,  # N=1 has no frontend.mode stream
    )
    self._active_by_tag[u_ptag] = parent
    self._active_by_owner_seq[(u_own, u_seq)] = parent
    self._unreturned_parents[u_ptag] = parent
    self._e2_parents_total += 1
    if step == "seed":
      self._seed_counts[u_own] += 1
    elif step == "drain":
      self._drain_e2_counts[(u_own, pg, 0, ch_idx)] += 1

  def _handle_multi_operand_event(
    self, cur_edge: int, inst: int, active_g: dict[str, Any] | None, op: Mapping[str, Any]
  ) -> None:
    ostg = str(op["stage"])
    op_own = resolve_owner(
      uint(dict(op), "ctx_slot", 1),
      uint(dict(op), "ctx_generation"),
      self.known_owners,
      self.owners_lo16,
      self.owners_lo32,
      f"edges.operand.{ostg}@{cur_edge}",
    )
    ch_op = uint(dict(op), "block")
    grp_op = uint(dict(op), "operand_group", 1)
    frag = op.get("fragment")
    sidx_op = uint(dict(frag), "slice_index") if isinstance(frag, Mapping) else 0
    ggen_op: int | None = (
      uint(dict(frag), "group_generation")
      if isinstance(frag, Mapping) and frag.get("group_generation") is not None
      else None
    )
    if self.strict:
      if active_g is None or active_g["owner"] != op_own:
        fail(f"edges.operand.{ostg}@{cur_edge} inst {inst}: owner {op_own} != active grant {active_g}")
      pg = int(active_g["phase_generation"])
      if op.get("phase_generation") is not None and uint(dict(op), "phase_generation") != pg:
        fail(f"edges.operand.{ostg}@{cur_edge} inst {inst}: phase_generation mismatch vs {pg}")
      st = self._grp_state.get((op_own, pg, inst, grp_op))
      if st is None or int(st["chain"]) != ch_op or int(st["slice"]) != sidx_op:
        fail(
          f"edges.operand.{ostg}@{cur_edge} inst {inst}: (ch={ch_op}, slice={sidx_op}, grp={grp_op}) "
          f"disagrees with active group state {st}"
        )
      if ggen_op is not None and ggen_op != int(st["active_gen"]):
        fail(
          f"wrong_generation_or_stale_row_counted_as_L: edges.operand.{ostg}@{cur_edge} inst {inst} "
          f"fragment.group_generation {ggen_op} != active_gen {st['active_gen']}"
        )
      if ostg == "consume" and op.get("move_key") is not None:
        exp_mk = self._active_chain_mk.get((op_own, pg, ch_op))
        if exp_mk is not None and uint(dict(op), "move_key", 32) != exp_mk:
          fail(
            f"edges.operand.consume@{cur_edge} inst {inst}: move_key {op.get('move_key')} "
            f"!= chain move_key {exp_mk}"
          )
    if ostg == "release":
      self._operand_release_edge[(op_own, inst, ch_op, sidx_op)] = cur_edge
    tag_v = op.get("tag")
    if type(tag_v) is int:
      if self.strict:
        p = self._lookup_parent_by_tag(tag_v)
        if p is None or p.owner != op_own or p.instance != inst or p.chain != ch_op or p.step != "mac":
          fail(f"edges.operand.{ostg}@{cur_edge} inst {inst}: tag {tag_v:#x} disagrees with E2 parent {p}")
      self._tag_operand_meta[(op_own, tag_v)] = (ch_op, sidx_op, grp_op, ggen_op)

  def _verify_edge_l(
    self,
    cur_edge: int,
    active_grant_by_inst: Mapping[int, dict[str, Any] | None],
    stall_fills: Mapping[int, list[tuple[tuple[int, int], dict[str, Any]]]],
    stall_ls: Mapping[int, list[tuple[tuple[int, int], dict[str, Any]]]],
    edges_op_fill_by_inst: Mapping[int, list[dict[str, Any]]],
    edges_l_by_inst: Mapping[int, list[dict[str, Any]]],
    w4_preload_by_owner: dict[tuple[int, int], list[tuple[str, int, int, str, int, tuple[int, ...]]]],
    edges_vec_rsp_by_owner_seq: Mapping[tuple[tuple[int, int], int], dict[str, Any]],
  ) -> list[VerifiedLBeat]:
    verified: list[VerifiedLBeat] = []

    # 1. Verify preload_fill <-> w4_payload.vec_rsp <-> edges.operand.fill (MULTI) / edges.vector (N=1)
    for inst in range(self.instances):
      s_fills = stall_fills.get(inst, ())
      e_fills = list(edges_op_fill_by_inst.get(inst, ()))
      if self.strict and self.instances > 1 and len(s_fills) != len(e_fills):
        fail(
          f"stall_and_am/edges preload_fill parity mismatch at edge {cur_edge} inst {inst}: "
          f"stall={len(s_fills)} edges.operand.fill={len(e_fills)}"
        )
      for s_own, srow in s_fills:
        active_g = active_grant_by_inst[inst]
        assert active_g is not None
        pg = int(active_g["phase_generation"])
        ch = int(srow["chain"])
        grp = int(srow["operand_group"])
        ggen = parse_uint_or_hex(srow.get("group_generation", "0x0"), "stall_and_am.group_generation")
        exp_inst = self._expected_inst_for_chain(active_g, s_own, ch, f"preload_fill@{cur_edge}")
        if exp_inst >= 0 and inst != exp_inst:
          fail(
            f"cross_instance_or_cross_owner_stitching: preload_fill@{cur_edge} inst {inst} "
            f"!= chain {ch} instance {exp_inst}"
          )
        st = self._grp_state.get((s_own, pg, inst, grp))
        exp_ggen = 0 if st is None else int(st["active_gen"])
        if ggen != exp_ggen:
          fail(
            f"wrong_generation_or_stale_row_counted_as_L: preload_fill@{cur_edge} inst {inst} "
            f"chain {ch} group {grp} ggen {ggen} != expected {exp_ggen}"
          )
        prod = str(srow.get("producer_kind", ""))
        slock = uint(srow, "source_lock_id")
        mtxn = parse_uint_or_hex(srow.get("move_txn", "0x0"), "stall_and_am.move_txn")
        pside = str(srow.get("preload_side", ""))
        ef_match: dict[str, Any] | None = None
        if self.instances > 1 and e_fills:
          side_i = 0 if pside == "A" else 1
          for fi, ef in enumerate(e_fills):
            if (
              uint(ef, "block") == ch
              and uint(ef, "operand_group", 1) == grp
              and uint(ef, "move_key", 32) == mtxn
              and uint(ef, "side", 1) == side_i
            ):
              ef_match = e_fills.pop(fi)
              break
          if ef_match is None:
            fail(
              f"stall_and_am/edges preload_fill parity mismatch at edge {cur_edge} inst {inst}: "
              f"no edges.operand.fill for (ch={ch}, grp={grp}, move_key={mtxn:#x}, side={pside})"
            )
          ef_frag = ef_match.get("fragment")
          if isinstance(ef_frag, Mapping) and ef_frag.get("group_generation") is not None:
            if uint(dict(ef_frag), "group_generation") != ggen:
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: edges.operand.fill@{cur_edge} "
                f"inst {inst} ggen {ef_frag['group_generation']} != stall {ggen}"
              )
        if self.expect_w4_stream:
          cands = w4_preload_by_owner.get(s_own, [])
          match_ci: int | None = None
          ef_seq = uint(ef_match, "op_seq", 32) if ef_match is not None else None
          ef_data = ef_match.get("data") if ef_match is not None else None
          for ci, cand in enumerate(cands):
            c_prod, c_lock, c_mtxn, c_side, c_seq, c_words = cand
            if (c_prod, c_lock, c_mtxn, c_side) != (prod, slock, mtxn, pside):
              continue
            if ef_seq is not None and c_seq != ef_seq:
              continue
            if isinstance(ef_data, list) and list(c_words) != ef_data:
              continue
            match_ci = ci
            break
          if match_ci is None:
            fail(
              f"w4_payload/stall_and_am preload_fill parity mismatch at edge {cur_edge} inst {inst}: "
              f"missing w4_payload.vec_rsp for ({s_own}, {prod}, lock={slock}, txn={mtxn:#x}, side={pside})"
            )
          _cp, _cl, _cm, _cs, c_seq, c_words = cands.pop(match_ci)
          if self.instances == 1 and (s_own, c_seq) not in edges_vec_rsp_by_owner_seq:
            fail(
              f"N=1 edges.vector/w4_payload parity mismatch at edge {cur_edge}: "
              f"preload vec_rsp op_seq={c_seq} owner={s_own} absent from edges.vector"
            )
          if (s_own, inst) in self._pending_fill:
            fail(
              f"stall_and_am.preload_fill@{cur_edge} inst {inst}: new fill arrived while prior fill "
              f"only wrote {self._pending_fill[(s_own, inst)].next_word}/8 L words"
            )
          self._pending_fill[(s_own, inst)] = _PendingFill(
            chain=ch,
            grp=grp,
            producer_kind=prod,
            source_lock_id=slock,
            move_txn=mtxn,
            side=pside,
            words=c_words,
            fill_edge=cur_edge,
          )
    if self.expect_w4_stream:
      for w_own, rem_w4 in w4_preload_by_owner.items():
        if rem_w4:
          fail(
            f"w4_payload/stall_and_am preload_fill parity mismatch at edge {cur_edge}: "
            f"{len(rem_w4)} w4_payload preload vec_rsp(s) for owner {w_own} absent from stall_and_am"
          )

    # 2. Verify preload_l_write <-> edges.L (MULTI) & pending_fill 8-word payload (N=1 & MULTI)
    for inst in range(self.instances):
      s_list = stall_ls.get(inst, ())
      e_list = list(edges_l_by_inst.get(inst, ()))
      if self.instances > 1 and len(s_list) != len(e_list):
        fail(
          f"stall_and_am/edges L parity mismatch at edge {cur_edge} inst {inst}: "
          f"stall_and_am={len(s_list)} edges.L={len(e_list)}"
        )
      for s_own, srow in s_list:
        active_g = active_grant_by_inst[inst]
        assert active_g is not None
        pg = int(active_g["phase_generation"])
        ch = int(srow["chain"])
        grp = int(srow["operand_group"])
        ggen = parse_uint_or_hex(srow.get("group_generation", "0x0"), "stall_and_am.group_generation")
        row_idx_opt: int | None = int(srow["row_index"]) if srow.get("row_index") is not None else None
        slot_name = self.slot_by_owner[s_own]
        pol = self.policies_by_slot[slot_name]
        s_meta = self.meta_by_slot[slot_name]
        cmeta = s_meta["chains"].get(ch)
        if cmeta is None:
          fail(f"stall_and_am.preload_l_write@{cur_edge} inst {inst}: unknown chain {ch}")
        exp_inst = self._expected_inst_for_chain(active_g, s_own, ch, f"preload_l_write@{cur_edge}")
        if exp_inst >= 0 and inst != exp_inst:
          fail(
            f"cross_instance_or_cross_owner_stitching: preload_l_write@{cur_edge} inst {inst} "
            f"!= chain {ch} instance {exp_inst}"
          )
        prod_opt = str(srow["producer_kind"]) if srow.get("producer_kind") is not None else None
        slock_opt = uint(srow, "source_lock_id") if srow.get("source_lock_id") is not None else None
        mtxn_opt = (
          parse_uint_or_hex(srow["move_txn"], "stall_and_am.move_txn")
          if srow.get("move_txn") is not None
          else None
        )
        side_opt = str(srow["preload_side"]) if srow.get("preload_side") is not None else None
        dw_opt = (
          parse_uint_or_hex(srow["drain_word"], "stall_and_am.drain_word")
          if srow.get("drain_word") is not None
          else None
        )
        word_idx: int | None = None

        # Cross-check against staged w4_payload 8-word fill (both N=1 and MULTI when expect_w4_stream)
        if self.expect_w4_stream:
          pf = self._pending_fill.get((s_own, inst))
          if pf is None:
            fail(
              f"stall_and_am.preload_l_write@{cur_edge} inst {inst}: L beat without staged w4_payload fill"
            )
          word_idx = pf.next_word
          if (pf.chain, pf.grp, pf.producer_kind, pf.source_lock_id, pf.move_txn, pf.side) != (
            ch,
            grp,
            prod_opt,
            slock_opt,
            mtxn_opt,
            side_opt,
          ):
            fail(
              f"stall_and_am.preload_l_write@{cur_edge} inst {inst}: metadata "
              f"({ch}, {grp}, {prod_opt}, {slock_opt}, {mtxn_opt}, {side_opt}) != fill "
              f"({pf.chain}, {pf.grp}, {pf.producer_kind}, {pf.source_lock_id}, {pf.move_txn}, {pf.side})"
            )
          if dw_opt is None or dw_opt != pf.words[word_idx]:
            fail(
              f"w4_payload/stall_and_am L data mismatch at edge {cur_edge} inst {inst} word {word_idx}: "
              f"stall drain_word={dw_opt} != w4_payload word={pf.words[word_idx]:#x}"
            )
          pf.next_word += 1
          if pf.next_word == 8:
            del self._pending_fill[(s_own, inst)]

        # Cross-check against edges.L (MULTI) or l_slice/l_word (N=1)
        sidx = 0
        if self.instances > 1:
          matched_el: dict[str, Any] | None = None
          for ei, el in enumerate(e_list):
            el_own = resolve_owner(
              uint(el, "ctx_slot", 1),
              uint(el, "ctx_generation"),
              self.known_owners,
              self.owners_lo16,
              self.owners_lo32,
              f"edges.L@{cur_edge}",
            )
            if el_own == s_own and uint(el, "block") == ch and uint(el, "operand_group", 1) == grp:
              matched_el = e_list.pop(ei)
              break
          if matched_el is None:
            fail(
              f"stall_and_am/edges L parity mismatch at edge {cur_edge} inst {inst}: "
              f"stall=({s_own}, ch={ch}, grp={grp}) unmatched in edges.L"
            )
          frag = matched_el.get("fragment")
          sidx = uint(dict(frag), "slice_index") if isinstance(frag, Mapping) else 0
          if self.strict:
            if not isinstance(frag, Mapping):
              fail(f"edges.L@{cur_edge} inst {inst}: missing fragment metadata")
            if uint(dict(frag), "group_generation") != ggen:
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: edges.L@{cur_edge} inst {inst} "
                f"fragment.group_generation {frag['group_generation']} != stall {ggen}"
              )
            if uint(dict(frag), "logical_slot") != int(cmeta["logical_slot"]):
              fail(
                f"edges.L@{cur_edge} inst {inst}: fragment.logical_slot {frag['logical_slot']} "
                f"!= policy {cmeta['logical_slot']}"
              )
            if uint(matched_el, "valid_bytes") != 4:
              fail(f"edges.L@{cur_edge} inst {inst}: valid_bytes {matched_el.get('valid_bytes')} != 4")
            if word_idx is not None and uint(matched_el, "word", 3) != word_idx:
              fail(f"edges.L@{cur_edge} inst {inst}: word {matched_el.get('word')} != {word_idx}")
            if dw_opt is not None and uint(matched_el, "data", 32) != dw_opt:
              fail(f"edges.L@{cur_edge} inst {inst}: data {matched_el.get('data'):#x} != stall {dw_opt:#x}")
            if mtxn_opt is not None and uint(matched_el, "move_key", 32) != mtxn_opt:
              fail(
                f"edges.L@{cur_edge} inst {inst}: move_key {matched_el.get('move_key')} != stall {mtxn_opt}"
              )
            if side_opt is not None and uint(matched_el, "side", 1) != (0 if side_opt == "A" else 1):
              fail(f"edges.L@{cur_edge} inst {inst}: side {matched_el.get('side')} != stall {side_opt}")
            word_idx = uint(matched_el, "word", 3)
            dw_opt = uint(matched_el, "data", 32)
        else:
          if srow.get("l_slice") is not None:
            sidx = int(srow["l_slice"])
          elif self.strict:
            fail(f"N=1 preload_l_write@{cur_edge}: missing l_slice")
          if srow.get("l_word") is not None:
            lw = int(srow["l_word"])
            if not (0 <= lw <= 7):
              fail(f"N=1 preload_l_write invalid l_word {lw} at edge {cur_edge}")
            if word_idx is not None and lw != word_idx:
              fail(f"N=1 preload_l_write@{cur_edge}: l_word {lw} != staged word {word_idx}")
            word_idx = lw
          elif self.strict:
            fail(f"N=1 preload_l_write@{cur_edge}: missing l_word")

        _validate_operand_group_rule(pol, chain=ch, slice_index=sidx, operand_group=grp)
        if row_idx_opt is not None and (row_idx_opt < 0 or row_idx_opt >= int(cmeta["slice_k"])):
          fail(
            f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
            f"chain {ch} row_index {row_idx_opt} outside [0, {cmeta['slice_k']})"
          )

        # Exact (owner, phase_generation, inst, grp) group_generation transition machine
        gk = (s_own, pg, inst, grp)
        st = self._grp_state.get(gk)
        if st is None:
          if (self.strict and ggen != 0) or (not self.strict and ggen not in (0, 1)):
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} initial ggen {ggen} invalid"
            )
          self._grp_state[gk] = {
            "chain": ch,
            "slice": sidx,
            "prev_gen": 0,
            "active_gen": 1,
            "words": 1,
            "rows_words": Counter({row_idx_opt: 1}) if row_idx_opt is not None else Counter(),
          }
        elif int(st["chain"]) == ch and int(st["slice"]) == sidx:
          st["words"] = int(st["words"]) + 1
          if int(st["words"]) > int(cmeta["slice_k"]) * 16:
            fail(
              f"repeated_slice_advances_cursor: edge {cur_edge} inst {inst} chain {ch} "
              f"exceeded {int(cmeta['slice_k']) * 16} total A+B L words for slice {sidx}"
            )
          if row_idx_opt is not None:
            st["rows_words"][row_idx_opt] += 1
            if st["rows_words"][row_idx_opt] > 16:
              fail(
                f"repeated_slice_advances_cursor: edge {cur_edge} inst {inst} chain {ch} "
                f"row {row_idx_opt} exceeded 16 A+B L words"
              )
          if ggen != int(st["active_gen"]):
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} ggen {ggen} != expected {st['active_gen']}"
            )
        else:
          old_ch = int(st["chain"])
          old_sidx = int(st["slice"])
          self._group_reuse_transitions.append((s_own, inst, grp, old_ch, old_sidx, ch, cur_edge))
          rel_e = self._operand_release_edge.get((s_own, inst, old_ch, old_sidx))
          if rel_e is not None and cur_edge <= rel_e:
            fail(
              f"delayed_last_consume_early_group_overwrite: edge {cur_edge} inst {inst} "
              f"chain {ch} overwrote group {grp} before chain {old_ch} release at {rel_e}"
            )
          prev_gen = int(st["active_gen"])
          if (self.strict and ggen != prev_gen) or (
            not self.strict and not (prev_gen <= ggen <= prev_gen + 1)
          ):
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} transition ggen {ggen} invalid after prev_gen {prev_gen}"
            )
          self._grp_state[gk] = {
            "chain": ch,
            "slice": sidx,
            "prev_gen": prev_gen,
            "active_gen": prev_gen + 1,
            "words": 1,
            "rows_words": Counter({row_idx_opt: 1}) if row_idx_opt is not None else Counter(),
          }

        self._max_group_gen[(inst, grp)] = max(self._max_group_gen.get((inst, grp), 0), ggen)
        self._observed_groups[(inst, ch)].add(grp)
        self._first_l_edge.setdefault((s_own, inst, ch), cur_edge)
        self._l_beats_total += 1
        verified.append(
          VerifiedLBeat(
            owner=s_own,
            phase_generation=pg,
            instance=inst,
            chain=ch,
            operand_group=grp,
            group_generation=ggen,
            slice_index=sidx,
            word=word_idx,
            data=dw_opt,
            producer_kind=prod_opt,
            source_lock_id=slock_opt,
            move_txn=mtxn_opt,
            side=side_opt,
            row_index=row_idx_opt,
          )
        )
    return verified

  def _verify_edge_m(
    self,
    cur_edge: int,
    active_grant_by_inst: Mapping[int, dict[str, Any] | None],
    edge_row_by_inst: Mapping[int, dict[str, Any]],
    edges_comp_by_inst: Mapping[int, list[dict[str, Any]]],
    stall_ms: Mapping[int, list[tuple[tuple[int, int], dict[str, Any]]]],
    zero_cancel_blocks: set[tuple[int, int]],
    diag_zc_at_edge: dict[int, int],
  ) -> list[VerifiedMBeat]:
    verified: list[VerifiedMBeat] = []
    for inst in range(self.instances):
      active_g = active_grant_by_inst[inst]
      erow = edge_row_by_inst.get(inst)
      # Filter & check edges.compute beats
      eff_comps: list[tuple[int | None, dict[str, Any]]] = []
      seen_e_blocks: set[int] = set()
      for comp in edges_comp_by_inst.get(inst, ()):
        if comp.get("stage") is not None and comp.get("stage") != "bf16_pe_accept":
          fail(f"edges.compute@{cur_edge} inst {inst}: unexpected stage {comp.get('stage')!r}")
        vlanes = uint(comp, "valid_lanes", 32)
        has_mask = comp.get("mask") is not None
        cmask = parse_uint_or_hex(comp["mask"], f"edges.compute.mask@{cur_edge}") if has_mask else -1
        if vlanes <= 0 or (has_mask and cmask == 0):
          self._diag_zero_cancel[inst] += 1
          diag_zc_at_edge[inst] = diag_zc_at_edge.get(inst, 0) + 1
          continue
        if has_mask and cmask.bit_count() != vlanes * 2:
          fail(
            f"fourth_instance_zero_mask_or_cancelled: edges.compute@{cur_edge} inst {inst} "
            f"mask.bit_count={cmask.bit_count()} != valid_lanes*2={vlanes * 2}"
          )
        pb_e: int | None = uint(comp, "pe_block", 2) if comp.get("pe_block") is not None else None
        if pb_e is not None:
          if pb_e in seen_e_blocks:
            fail(f"edges.compute@{cur_edge} inst {inst}: duplicate pe_block {pb_e} on same edge")
          seen_e_blocks.add(pb_e)
          if (inst, pb_e) in zero_cancel_blocks:
            fail(
              f"fourth_instance_zero_mask_or_cancelled: edges.compute@{cur_edge} inst {inst} "
              f"pe_block {pb_e} collides with stall_and_am diag_zero_or_cancel"
            )
        elif self.strict:
          fail(f"edges.compute@{cur_edge} inst {inst}: missing pe_block")
        eff_comps.append((pb_e, comp))

      # Index stall_and_am MAC beats for inst
      s_items = list(stall_ms.get(inst, ()))
      seen_s_blocks: set[int] = set()
      for _so, sr in s_items:
        if sr.get("pe_block") is not None:
          sb = uint(sr, "pe_block", 2)
          if sb in seen_s_blocks:
            fail(f"stall_and_am@{cur_edge} inst {inst}: duplicate MAC pe_block {sb}")
          seen_s_blocks.add(sb)
        elif self.strict:
          fail(f"stall_and_am@{cur_edge} inst {inst}: MAC missing pe_block")

      if len(eff_comps) != len(s_items):
        fail(
          f"edges/stall_and_am MAC parity mismatch at edge {cur_edge} inst {inst}: "
          f"edges.compute={len(eff_comps)} stall_and_am={len(s_items)}"
        )

      for pb_e, comp in eff_comps:
        vlanes = uint(comp, "valid_lanes", 32)
        has_mask = comp.get("mask") is not None
        cmask = parse_uint_or_hex(comp["mask"], f"edges.compute.mask@{cur_edge}") if has_mask else -1
        mt_e = uint(comp, "mt_index", 4) if comp.get("mt_index") is not None else None
        strip_e = uint(comp, "strip", 2) if comp.get("strip") is not None else None
        tag_e = uint(comp, "tag") if comp.get("tag") is not None else None

        # Match exact corroborating stall_and_am row on (pe_block, strip, lanes)
        match_i: int | None = None
        for si, (_so, sr) in enumerate(s_items):
          sb_opt = uint(sr, "pe_block", 2) if sr.get("pe_block") is not None else None
          if pb_e is not None and sb_opt is not None and sb_opt != pb_e:
            continue
          if int(sr.get("effective_work", 0)) != vlanes:
            continue
          st_s = uint(sr, "pe_strip", 2) if sr.get("pe_strip") is not None else None
          if strip_e is not None and st_s is not None and st_s != strip_e:
            continue
          match_i = si
          break
        if match_i is None:
          fail(
            f"edges/stall_and_am MAC parity mismatch at edge {cur_edge} inst {inst}: "
            f"no stall_and_am MAC matched pe_block={pb_e} strip={strip_e} lanes={vlanes}"
          )
        s_own, srow = s_items.pop(match_i)
        if active_g is None or active_g["owner"] != s_own:
          fail(f"cross_owner_mac_stitching: edge {cur_edge} inst {inst} owner {s_own} != grant {active_g}")
        pg = int(active_g["phase_generation"])
        sdk = str(srow["source_delivery_kind"])
        s_mask = parse_uint_or_hex(srow.get("active_mask", "0x0"), "stall_and_am.active_mask")
        s_eff = int(srow["effective_work"])
        if s_eff != vlanes or (has_mask and s_mask != cmask):
          fail(
            f"edges/stall_and_am MAC parity mismatch at edge {cur_edge} inst {inst} pe_block={pb_e}: "
            f"stall=(work={s_eff}, mask={s_mask:#x}) != edges=(lanes={vlanes}, mask={cmask:#x})"
          )
        if self.strict and s_mask.bit_count() != 2 * s_eff:
          fail(
            f"stall_and_am.{sdk}@{cur_edge} inst {inst}: active_mask bit_count "
            f"{s_mask.bit_count()} != 2 * effective_work {s_eff}"
          )
        ptag_s = (
          parse_uint_or_hex(srow["parent_tag"], f"stall_and_am.parent_tag@{cur_edge}")
          if srow.get("parent_tag") is not None
          else None
        )
        strip_s = uint(srow, "pe_strip", 2) if srow.get("pe_strip") is not None else None
        if self.strict:
          if ptag_s is None or strip_s is None or strip_e is None or mt_e is None:
            fail(f"edges/stall_and_am@{cur_edge} inst {inst}: missing required parent_tag/strip/mt_index")
          if strip_s != strip_e:
            fail(f"edges/stall_and_am@{cur_edge} inst {inst}: pe_strip {strip_s} != edges.strip {strip_e}")
          if "a" in comp and "pe_a" in srow and comp["a"] != srow["pe_a"]:
            fail(f"edges/stall_and_am@{cur_edge} inst {inst}: pe_a words disagree with edges.compute.a")
          if "b" in comp and "pe_b" in srow and comp["b"] != srow["pe_b"]:
            fail(f"edges/stall_and_am@{cur_edge} inst {inst}: pe_b words disagree with edges.compute.b")

        slot_name = self.slot_by_owner[s_own]
        pol = self.policies_by_slot[slot_name]
        s_meta = self.meta_by_slot[slot_name]

        # Resolve & authenticate E2 parent, chain, bank, and PE sub-coordinates
        parent: _ActiveParent | None = None
        ch_id: int
        true_bank: int
        op_seq_val: int | None = None
        resolved_tag: int | None = ptag_s

        if self.instances > 1:
          if tag_e is not None:
            parent = self._active_by_tag.get(tag_e)
            if parent is None or parent.step != "mac":
              fail(
                f"unaccepted_or_foreign_pe_tag: edges.compute@{cur_edge} inst {inst} "
                f"tag {tag_e:#x} not an E2-accepted MAC parent"
              )
            if not parent.mode_checked:
              fail(
                f"unaccepted_or_foreign_pe_tag: edges.compute@{cur_edge} inst {inst} "
                f"tag {tag_e:#x} lacks frontend.mode acceptance"
              )
            if parent.owner != s_own or parent.instance != inst or parent.phase_generation != pg:
              fail(
                f"unaccepted_or_foreign_pe_tag: edges.compute@{cur_edge} inst {inst} "
                f"tag {tag_e:#x} belongs to (owner={parent.owner}, inst={parent.instance}, "
                f"pg={parent.phase_generation})"
              )
            if ptag_s is not None and ptag_s != tag_e:
              fail(
                f"edges/stall_and_am MAC parent_tag mismatch at edge {cur_edge} inst {inst}: "
                f"stall={ptag_s:#x} != edges={tag_e:#x}"
              )
            ch_id = parent.chain
            true_bank = parent.bank
            op_seq_val = parent.op_seq
            resolved_tag = tag_e
            if srow.get("chain") is None:
              fail(f"stall_and_am.{sdk}@{cur_edge} inst {inst}: missing chain")
            s_ch = int(srow["chain"])
            if s_ch != ch_id and not (
              self.allow_legacy_vrf_chain_lag and sdk == "vrf_mac" and ptag_s is None
            ):
              fail(
                f"edges/stall_and_am MAC chain mismatch at edge {cur_edge} inst {inst}: "
                f"stall chain={s_ch} != E2 chain={ch_id} (tag={tag_e:#x})"
              )
            if srow.get("bank") is not None:
              s_bk = int(srow["bank"])
              if s_bk != true_bank and not (
                self.allow_legacy_vrf_chain_lag and sdk == "vrf_mac" and ptag_s is None
              ):
                fail(
                  f"return_routed_to_wrong_bank: edge {cur_edge} inst {inst} chain {ch_id} "
                  f"{sdk} stall bank {s_bk} != E2/policy bank {true_bank}"
                )
            elif self.strict:
              fail(f"stall_and_am.{sdk}@{cur_edge} inst {inst}: missing bank")
          else:
            if self.strict:
              fail(f"edges.compute@{cur_edge} inst {inst}: missing E2 tag")
            if srow.get("chain") is None:
              fail(f"stall_and_am.{sdk}@{cur_edge} inst {inst}: missing chain")
            ch_id = int(srow["chain"])
            pol_bk = int(s_meta["chains"][ch_id]["bank"])
            s_bk = int(srow["bank"]) if srow.get("bank") is not None else -1
            if s_bk != pol_bk:
              fail(
                f"return_routed_to_wrong_bank: edge {cur_edge} inst {inst} chain {ch_id} "
                f"{sdk} bank {s_bk} != policy bank {pol_bk}"
              )
            true_bank = s_bk
        else:
          # N=1: no edges.frontend; cross-join uce_issue.e2_accept <-> edges.compute <-> stall_and_am!
          if self.expect_uce_stream or comp.get("op_seq") is not None:
            if comp.get("op_seq") is None:
              fail(f"N=1 edges.compute@{cur_edge}: missing op_seq")
            c_seq = uint(comp, "op_seq", 32)
            if comp.get("ctx_slot") is not None and comp.get("ctx_generation") is not None:
              c_own = resolve_owner(
                uint(comp, "ctx_slot", 1),
                uint(comp, "ctx_generation"),
                self.known_owners,
                self.owners_lo16,
                self.owners_lo32,
                f"N=1 edges.compute@{cur_edge}",
              )
              if c_own != s_own:
                fail(f"N=1 edges.compute@{cur_edge}: owner {c_own} != stall owner {s_own}")
            parent = self._active_by_owner_seq.get((s_own, c_seq))
            if parent is None or parent.step != "mac":
              fail(
                f"N=1 unaccepted_or_foreign_pe_op_seq: edges.compute@{cur_edge} "
                f"op_seq={c_seq} owner={s_own} not an E2-accepted MAC parent"
              )
            if parent.phase_generation != pg:
              fail(f"N=1 edges.compute@{cur_edge}: op_seq={c_seq} phase {parent.phase_generation} != {pg}")
            ch_id = parent.chain
            true_bank = parent.bank
            op_seq_val = c_seq
            resolved_tag = parent.tag
            if comp.get("logical_chain") is None or uint(comp, "logical_chain") != ch_id:
              fail(
                f"N=1 edges.compute@{cur_edge}: logical_chain={comp.get('logical_chain')} "
                f"!= uce_issue E2 chain={ch_id} (op_seq={c_seq})"
              )
            if srow.get("chain") is None or int(srow["chain"]) != ch_id:
              fail(f"N=1 stall_and_am.{sdk}@{cur_edge}: chain={srow.get('chain')} != E2 chain={ch_id}")
            if ptag_s is None or ptag_s != parent.tag:
              fail(
                f"N=1 stall_and_am.{sdk}@{cur_edge}: parent_tag={srow.get('parent_tag')} "
                f"!= uce_issue E2 parent_tag={parent.tag:#x} (op_seq={c_seq})"
              )
            s_bk = int(srow["bank"]) if srow.get("bank") is not None else -1
            if s_bk != true_bank:
              fail(
                f"return_routed_to_wrong_bank: N=1 edge {cur_edge} chain {ch_id} "
                f"{sdk} bank {s_bk} != E2/policy bank {true_bank}"
              )
          else:
            if srow.get("chain") is None:
              fail(f"N=1 stall_and_am.{sdk}@{cur_edge}: missing chain")
            ch_id = int(srow["chain"])
            if comp.get("logical_chain") is not None and uint(comp, "logical_chain") != ch_id:
              fail(
                f"N=1 edges.compute@{cur_edge}: logical_chain={comp.get('logical_chain')} != stall {ch_id}"
              )
            pol_bk = int(s_meta["chains"][ch_id]["bank"])
            s_bk = int(srow["bank"]) if srow.get("bank") is not None else -1
            if s_bk != pol_bk:
              fail(
                f"return_routed_to_wrong_bank: N=1 edge {cur_edge} chain {ch_id} "
                f"{sdk} bank {s_bk} != policy bank {pol_bk}"
              )
            true_bank = s_bk

        # Common AM mt_index, chain source kind, route, and PE sub-coordinate replay checks
        cmeta = s_meta["chains"][ch_id]
        if self.strict:
          want_sdk = "preload_mac" if cmeta["source"] == "preload" else "vrf_mac"
          if sdk != want_sdk:
            fail(
              f"stall_and_am@{cur_edge} inst {inst} chain {ch_id}: delivery kind {sdk!r} "
              f"!= policy source {want_sdk!r}"
            )
        if mt_e is not None and mt_e != 4 * true_bank:
          fail(
            f"wrong_bank_mt_index: edges.compute@{cur_edge} inst {inst} "
            f"mt_index={mt_e} != 4*bank={4 * true_bank} (chain={ch_id})"
          )
        if self.instances > 1 and erow is not None and self.strict:
          self._check_chain_route_state(
            erow,
            true_bank,
            ch_id,
            parent.move_key if parent is not None else None,
            f"edges.compute@{cur_edge} inst {inst}",
          )
        pb_val = pb_e if pb_e is not None else 0
        if parent is not None:
          if strip_e is not None:
            if (pb_val, strip_e) in parent.seen_strips:
              fail(
                f"duplicate_or_recomputed_macs: edge {cur_edge} inst {inst} "
                f"replayed (tag={parent.tag:#x}, pe_block={pb_val}, strip={strip_e})"
              )
            parent.seen_strips.add((pb_val, strip_e))
          parent.total_lanes += vlanes

        # Exact operand group & group_generation verification (NO positive-only bypass!)
        mac_ggen = parse_uint_or_hex(srow.get("group_generation", "0x0"), "stall_and_am.group_generation")
        sidx_m = 0
        if sdk == "preload_mac":
          if srow.get("operand_group") is None:
            if self.strict:
              fail(f"stall_and_am.preload_mac@{cur_edge} inst {inst} chain {ch_id}: missing operand_group")
            grp = int(cmeta["first_group"])
          else:
            grp = int(srow["operand_group"])
          gk = (s_own, pg, inst, grp)
          st = self._grp_state.get(gk)
          if st is not None:
            if int(st["chain"]) != ch_id:
              if self.strict:
                fail(
                  f"wrong_generation_or_stale_row_counted_as_L / "
                  f"delayed_last_consume_early_group_overwrite: preload_mac@{cur_edge} inst {inst} "
                  f"group {grp} claims chain {ch_id} while active group holds chain {st['chain']}"
                )
            elif mac_ggen != int(st["active_gen"]):
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: preload_mac@{cur_edge} inst {inst} "
                f"chain {ch_id} group {grp} group_generation {mac_ggen} != active_gen {st['active_gen']}"
              )
            else:
              sidx_m = int(st["slice"])
          elif self.strict:
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: preload_mac@{cur_edge} inst {inst} "
              f"chain {ch_id} group {grp} used before any preload_l_write"
            )
          if not self.strict and srow.get("group_generation") is not None and mac_ggen <= 0:
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: preload_mac@{cur_edge} inst {inst} "
              f"chain {ch_id} group {grp} non-positive group_generation {mac_ggen}"
            )
          if resolved_tag is not None and (s_own, resolved_tag) in self._tag_operand_meta:
            t_ch, t_sidx, t_grp, t_ggen = self._tag_operand_meta[(s_own, resolved_tag)]
            if t_ch != ch_id or t_grp != grp or (st is not None and t_sidx != sidx_m):
              fail(
                f"stall_and_am/edges operand mismatch at edge {cur_edge} inst {inst}: "
                f"tag {resolved_tag:#x} stall=(ch={ch_id}, grp={grp}, sidx={sidx_m}) "
                f"!= edges=(ch={t_ch}, grp={t_grp}, sidx={t_sidx})"
              )
            if t_ggen is not None and mac_ggen != t_ggen:
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: tag {resolved_tag:#x} "
                f"stall ggen {mac_ggen} != edges.operand ggen {t_ggen}"
              )
            sidx_m = t_sidx
          if cmeta["source"] == "preload":
            _validate_operand_group_rule(pol, chain=ch_id, slice_index=sidx_m, operand_group=grp)
        else:
          if self.strict and mac_ggen != 0:
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: vrf_mac@{cur_edge} inst {inst} "
              f"chain {ch_id} non-zero group_generation {mac_ggen}"
            )
          grp = int(srow["operand_group"]) if srow.get("operand_group") is not None else 0

        # Record ONLY after full per-beat authentication succeeds
        self._observed_banks[inst].add(true_bank)
        self._observed_groups[(inst, ch_id)].add(grp)
        self._last_mac_edge[(s_own, inst, ch_id)] = cur_edge
        self._last_mac_edge_by_slice[(s_own, inst, ch_id, sidx_m)] = cur_edge
        self._macs_by_owner_chain[s_own][ch_id] += vlanes
        if sdk == "vrf_mac":
          self._vrf_total[s_own] += vlanes
          self._vrf_macs_by_owner_chain[s_own][ch_id] += vlanes
        else:
          self._preload_total[s_own] += vlanes
          self._preload_macs_by_owner_chain[s_own][ch_id] += vlanes
        self._m_beats_total += 1

        verified.append(
          VerifiedMBeat(
            owner=s_own,
            phase_generation=pg,
            instance=inst,
            chain=ch_id,
            bank=true_bank,
            operand_group=grp,
            group_generation=mac_ggen,
            slice_index=sidx_m,
            source_kind=sdk,
            parent_tag=resolved_tag,
            op_seq=op_seq_val,
            pe_block=pb_val,
            strip=strip_e,
            valid_lanes=vlanes,
            active_mask=s_mask,
            mt_index=mt_e if mt_e is not None else 4 * true_bank,
          )
        )
    return verified

  def _verify_edge_d(
    self,
    cur_edge: int,
    active_grant_by_inst: Mapping[int, dict[str, Any] | None],
    edge_row_by_inst: Mapping[int, dict[str, Any]],
    edges_d_by_inst: Mapping[int, list[dict[str, Any]]],
    stall_ds: Mapping[int, list[tuple[tuple[int, int], dict[str, Any]]]],
  ) -> list[VerifiedDBeat]:
    verified: list[VerifiedDBeat] = []
    for inst in range(self.instances):
      s_list = stall_ds.get(inst, ())
      e_list = list(edges_d_by_inst.get(inst, ()))
      erow = edge_row_by_inst.get(inst)
      if self.instances > 1 and len(s_list) != len(e_list):
        fail(
          f"MULTI stall_and_am/edges D parity mismatch at edge {cur_edge} inst {inst}: "
          f"stall_and_am={len(s_list)} edges.D={len(e_list)}"
        )
      for s_own, srow in s_list:
        active_g = active_grant_by_inst[inst]
        assert active_g is not None
        pg = int(active_g["phase_generation"])
        s_meta = self.meta_by_slot[self.slot_by_owner[s_own]]
        d_bank = int(srow["bank"]) if srow.get("bank") is not None else -1
        d_txn = (
          parse_uint_or_hex(srow["drain_txn"], f"stall_and_am.drain_txn@{cur_edge}")
          if srow.get("drain_txn") is not None
          else None
        )
        d_row = int(srow["drain_row"]) if srow.get("drain_row") is not None else None
        d_word = (
          parse_uint_or_hex(srow["drain_word"], f"stall_and_am.drain_word@{cur_edge}")
          if srow.get("drain_word") is not None
          else None
        )
        d_col: int | None = None

        if self.instances == 1:
          if srow.get("chain") is None:
            fail(f"N=1 stall_and_am.am_drain missing chain at edge {cur_edge}")
          d_ch = int(srow["chain"])
          cmeta = s_meta["chains"].get(d_ch)
          if cmeta is None:
            fail(f"N=1 stall_and_am.am_drain@{cur_edge}: unknown chain {d_ch}")
          pol_bk = int(cmeta["bank"])
          if d_bank != pol_bk:
            fail(
              f"return_routed_to_wrong_bank: N=1 edge {cur_edge} am_drain chain {d_ch} "
              f"bank {d_bank} != policy bank {pol_bk}"
            )
          if self.strict:
            if d_txn is None or d_txn == 0:
              fail(f"N=1 stall_and_am.am_drain@{cur_edge}: missing or zero drain_txn")
            exp_mk = self._active_chain_mk.get((s_own, pg, d_ch))
            if exp_mk is None or d_txn != exp_mk:
              fail(
                f"N=1 am_drain transaction mismatch at edge {cur_edge} chain {d_ch}: "
                f"drain_txn={d_txn:#x} != chain_open move_key={exp_mk}"
              )
            if d_row is None or not (0 <= d_row < int(cmeta["m_active"])):
              fail(
                f"N=1 am_drain@{cur_edge} chain {d_ch}: drain_row={d_row} outside [0, {cmeta['m_active']})"
              )
          elif d_txn == 0:
            fail(f"N=1 stall_and_am.am_drain zero drain_txn at edge {cur_edge}")
        else:
          ed = e_list.pop(0)
          if ed.get("logical_chain") is None:
            fail(f"MULTI edges.D@{cur_edge} inst {inst}: missing logical_chain")
          d_ch = uint(ed, "logical_chain")
          if srow.get("chain") is not None and int(srow["chain"]) != d_ch:
            fail(
              f"MULTI am_drain chain mismatch at edge {cur_edge} inst {inst}: "
              f"stall={srow['chain']} != edges={d_ch}"
            )
          cmeta = s_meta["chains"].get(d_ch)
          if cmeta is None:
            fail(f"MULTI am_drain@{cur_edge} inst {inst}: unknown chain {d_ch}")
          exp_inst = self._expected_inst_for_chain(active_g, s_own, d_ch, f"am_drain@{cur_edge}")
          if exp_inst >= 0 and inst != exp_inst:
            fail(
              f"cross_instance_or_cross_owner_stitching: am_drain@{cur_edge} inst {inst} "
              f"!= chain {d_ch} instance {exp_inst}"
            )
          pol_bk = int(cmeta["bank"])
          ed_bk = (
            uint(ed, "am_bank", 1)
            if ed.get("am_bank") is not None
            else (uint(ed, "bank", 1) if ed.get("bank") is not None else -1)
          )
          if d_bank != pol_bk or (ed_bk >= 0 and ed_bk != d_bank):
            fail(
              f"MULTI am_drain bank mismatch at edge {cur_edge} inst {inst}: "
              f"stall={d_bank} edges={ed_bk} policy={pol_bk} chain={d_ch}"
            )
          if self.strict:
            if d_txn is None or ed.get("move_key") is None:
              fail(f"MULTI am_drain@{cur_edge} inst {inst}: missing drain_txn/move_key")
            ed_mk = uint(ed, "move_key", 32)
            exp_mk = self._active_chain_mk.get((s_own, pg, d_ch))
            if d_txn != ed_mk or (exp_mk is not None and ed_mk != exp_mk):
              fail(
                f"MULTI am_drain transaction mismatch at edge {cur_edge} inst {inst} chain {d_ch}: "
                f"stall={d_txn:#x} edges={ed_mk:#x} chain_open={exp_mk}"
              )
            ed_row = uint(ed, "row", 4)
            ed_col = uint(ed, "column", 4)
            ed_beat = uint(ed, "row_beat", 8)
            ed_data = uint(ed, "data", 32)
            if d_row != ed_row or d_word != ed_data or ed_beat != 16 * ed_row + ed_col:
              fail(
                f"MULTI am_drain payload/coord mismatch at edge {cur_edge} inst {inst}: "
                f"stall=(row={d_row}, word={d_word}) "
                f"edges=(row={ed_row}, col={ed_col}, beat={ed_beat}, data={ed_data})"
              )
            if not (0 <= ed_row < int(cmeta["m_active"])):
              fail(f"MULTI am_drain@{cur_edge} inst {inst} chain {d_ch}: row {ed_row} out of range")
            rkey = (s_own, pg, inst, d_ch, ed_row)
            want_col = self._drain_row_next_col.get(rkey, 0)
            if ed_col != want_col:
              fail(
                f"MULTI am_drain column order mismatch at edge {cur_edge} inst {inst} "
                f"chain {d_ch} row {ed_row}: got col {ed_col} != expected {want_col}"
              )
            self._drain_row_next_col[rkey] = want_col + 1
            d_col = ed_col
            if erow is not None:
              self._check_chain_route_state(erow, d_bank, d_ch, ed_mk, f"edges.D@{cur_edge} inst {inst}")

        if d_row is not None:
          rkey = (s_own, pg, inst, d_ch, d_row)
          self._drain_row_beats[rkey] += 1
          self._drain_row_first_edge.setdefault(rkey, cur_edge)
        self._observed_banks[inst].add(d_bank)
        self._d_beats_total += 1
        verified.append(
          VerifiedDBeat(
            owner=s_own,
            phase_generation=pg,
            instance=inst,
            chain=d_ch,
            bank=d_bank,
            drain_txn=d_txn,
            row=d_row,
            column=d_col,
            data=d_word,
          )
        )
    return verified

  def _verify_multi_pipeline_returns(
    self, cur_edge: int, inst: int, active_g: dict[str, Any] | None, row: Mapping[str, Any]
  ) -> None:
    eff_own = active_g["owner"] if active_g is not None else None
    for pev in row.get("pipeline") or ():
      pstg = str(pev.get("stage", ""))
      if pstg not in _PIPELINE_RETURN_STAGES and pstg not in _PIPELINE_DRAIN_STAGES:
        continue
      tag_id = uint(dict(pev), "tag")
      p = self._active_by_tag.get(tag_id)
      if p is None:
        fail(f"wrong_bound_return: edges.pipeline.{pstg}@{cur_edge} inst {inst} unknown tag {tag_id:#x}")
      if eff_own is None or p.owner != eff_own or p.instance != inst:
        fail(
          f"wrong_bound_return: edges.pipeline.{pstg}@{cur_edge} inst {inst} "
          f"tag {tag_id:#x} owner={p.owner} inst={p.instance} disagrees with inst owner={eff_own}"
        )
      if pstg in _PIPELINE_DRAIN_STAGES and p.step != "drain":
        fail(
          f"wrong_bound_return: edges.pipeline.{pstg}@{cur_edge} inst {inst} "
          f"non-drain tag {tag_id:#x} (step={p.step})"
        )
      if pstg == "retire":
        if p.step == "drain":
          fail(f"wrong_bound_return: edges.pipeline.retire@{cur_edge} on drain tag {tag_id:#x}")
        if p.step == "mac" and p.total_lanes <= 0:
          fail(f"edges.pipeline.retire@{cur_edge} inst {inst} MAC tag {tag_id:#x} had 0 lanes")
        p.pipeline_retired = cur_edge
        self._retire_parent_from_active(p)
        self._maybe_clear_unreturned(p)

  def _verify_uce_return(
    self, cur_edge: int, u_own: tuple[int, int], rsrc: str, u_ptag_opt: int | None, u_seq_opt: int | None
  ) -> None:
    if u_ptag_opt is None:
      if self.strict:
        fail(f"wrong_bound_return: uce_issue.return({rsrc})@{cur_edge} owner {u_own} missing parent_tag")
      return
    parent = self._lookup_parent_by_tag(u_ptag_opt)
    if parent is None:
      if self.instances == 1 and not self.expect_uce_stream:
        return
      fail(
        f"wrong_bound_return: uce_issue.return({rsrc})@{cur_edge} owner {u_own} "
        f"unknown parent_tag {u_ptag_opt:#x}"
      )
    if parent.owner != u_own:
      fail(
        f"wrong_bound_return: uce_issue.return({rsrc})@{cur_edge} owner {u_own} "
        f"parent_tag {u_ptag_opt:#x} belongs to {parent.owner}"
      )
    if self.strict:
      if u_seq_opt is None or u_seq_opt != parent.op_seq:
        fail(
          f"wrong_bound_return: uce_issue.return({rsrc})@{cur_edge} owner {u_own} "
          f"op_seq {u_seq_opt} != E2 op_seq {parent.op_seq} (tag={u_ptag_opt:#x})"
        )
      if cur_edge <= parent.e2_edge:
        fail(
          f"wrong_bound_return: uce_issue.return({rsrc})@{cur_edge} <= e2_edge {parent.e2_edge} "
          f"(tag={u_ptag_opt:#x})"
        )
    if rsrc == "vme_rt":
      if parent.step == "drain":
        fail(f"wrong_bound_return: uce_issue.return(vme_rt)@{cur_edge} for drain parent {u_ptag_opt:#x}")
      parent.vme_rt_count += 1
      if parent.vme_rt_count > 1:
        fail(f"wrong_bound_return: duplicate uce_issue.return(vme_rt)@{cur_edge} for tag {u_ptag_opt:#x}")
      self._vme_rt_total += 1
      if self.instances == 1:
        if parent.step == "mac" and parent.total_lanes <= 0:
          fail(f"N=1 uce_issue.return(vme_rt)@{cur_edge}: MAC tag {u_ptag_opt:#x} returned with 0 lanes")
        self._retire_parent_from_active(parent)
      self._maybe_clear_unreturned(parent)
    else:
      if parent.step != "drain":
        fail(
          f"wrong_bound_return: uce_issue.return(vme_drain)@{cur_edge} "
          f"for {parent.step} tag {u_ptag_opt:#x}"
        )
      parent.vme_drain_count += 1
      if parent.vme_drain_count > 4:
        fail(
          f"wrong_bound_return: excess uce_issue.return(vme_drain) ({parent.vme_drain_count} > 4) "
          f"for tag {u_ptag_opt:#x}"
        )
      if parent.first_drain_ret_edge is None:
        parent.first_drain_ret_edge = cur_edge
      parent.last_drain_ret_edge = cur_edge
      self._vme_drain_total += 1
      self._drain_ret_counts[(parent.owner, parent.phase_generation, parent.instance, parent.chain)] += 1
      if self.instances == 1 and parent.vme_drain_count == 4:
        self._retire_parent_from_active(parent)
      self._maybe_clear_unreturned(parent)

  def finish(self) -> JoinSummary:
    """Post-EOF integrity & completeness assertions across grants, L, M, D, E2, and returns."""
    # 1. Cross-check every closed grant against edges.phase_open mapping/generation
    for g in self.closed_grants:
      own = g["owner"]
      t_open = int(g["t_open"])
      rel_mask = int(g["grant_mask"])
      if self.instances == 1:
        if rel_mask != 1:
          fail(f"N=1 phase_release mask {rel_mask:#x} != 0x1 for owner {own}")
        if self.strict and (own, t_open) not in self._phase_open_edges:
          fail(
            f"phase_release_mask_mismatch_mapping: N=1 owner {own} t_open={t_open} "
            f"missing edges.jsonl phase_open record"
          )
      else:
        pmap = self._phase_open_edges.get((own, t_open))
        if pmap is None:
          fail(
            f"phase_release_mask_mismatch_mapping: owner {own} t_open={t_open} "
            f"missing edges.jsonl phase_open record"
          )
        open_mask, open_gg, _s2i = pmap
        if rel_mask != open_mask:
          fail(
            f"phase_release_mask_mismatch_mapping: owner {own} t_open={t_open} "
            f"release_mask={rel_mask:#x} != phase_open mapping={open_mask:#x}"
          )
        if int(g["phase_generation"]) == 0 and open_gg > 0:
          g["phase_generation"] = open_gg

    # 2. Group-reuse WAR check: overwriting preload_l_write strictly after prior release / last MAC
    for (
      tr_own,
      tr_inst,
      tr_grp,
      tr_old_ch,
      tr_old_sidx,
      tr_new_ch,
      tr_edge,
    ) in self._group_reuse_transitions:
      if self.instances > 1:
        rel_e = self._operand_release_edge.get((tr_own, tr_inst, tr_old_ch, tr_old_sidx))
        if rel_e is None:
          fail(
            f"delayed_last_consume_early_group_overwrite: edge {tr_edge} inst {tr_inst} "
            f"chain {tr_new_ch} overwrote group {tr_grp} without prior chain {tr_old_ch} operand.release"
          )
        if tr_edge <= rel_e:
          fail(
            f"delayed_last_consume_early_group_overwrite: edge {tr_edge} inst {tr_inst} "
            f"chain {tr_new_ch} overwrote group {tr_grp} before chain {tr_old_ch} release at {rel_e}"
          )
      else:
        lmac = self._last_mac_edge_by_slice.get((tr_own, tr_inst, tr_old_ch, tr_old_sidx))
        if lmac is None or tr_edge <= lmac:
          fail(
            f"delayed_last_consume_early_group_overwrite: N=1 edge {tr_edge} inst {tr_inst} "
            f"chain {tr_new_ch} overwrote group {tr_grp} before chain {tr_old_ch} slice {tr_old_sidx} "
            f"last_mac ({lmac})"
          )

    # 3. Strict post-EOF completeness: zero dropped L words, zero unreturned E2 parents, exact D rows
    if self.strict:
      if self._pending_fill:
        rem_f = {k: (v.chain, v.next_word) for k, v in self._pending_fill.items()}
        fail(f"incomplete preload_l_write: unfinished staged fills at EOF: {rem_f}")

      if self._unreturned_parents:
        bad = [
          (p.owner, p.step, hex(p.tag), p.op_seq, p.vme_rt_count, p.vme_drain_count, p.pipeline_retired)
          for p in list(self._unreturned_parents.values())[:4]
        ]
        fail(
          f"missing_return_for_e2_parent: {len(self._unreturned_parents)} unreturned E2 parent(s): {bad}"
        )

      # Every drained row must have all 16 beats; drained row count must equal drain E2 count per chain!
      rows_by_chain: Counter[tuple[tuple[int, int], int, int, int]] = Counter()
      for (d_own, d_pg, d_inst, d_ch, d_row), beat_cnt in self._drain_row_beats.items():
        if beat_cnt != 16:
          fail(
            f"incomplete_am_drain_row: owner={d_own} pg={d_pg} inst={d_inst} chain={d_ch} "
            f"row={d_row} had {beat_cnt} beats != 16"
          )
        rows_by_chain[(d_own, d_pg, d_inst, d_ch)] += 1
      all_drain_keys = set(rows_by_chain) | set(self._drain_e2_counts)
      for dk in sorted(all_drain_keys):
        got_rows = rows_by_chain[dk]
        e2_drains = self._drain_e2_counts[dk]
        ret_drains = self._drain_ret_counts[dk]
        if got_rows != e2_drains:
          fail(
            f"am_drain_vs_e2_row_count_mismatch: key={dk} drained_rows={got_rows} != drain_e2={e2_drains}"
          )
        if ret_drains != 4 * e2_drains:
          fail(f"vme_drain_return_count_mismatch: key={dk} vme_drain_returns={ret_drains} != 4*{e2_drains}")

      if sum(self._diag_zero_cancel.values()) == 0:
        for own, slot in sorted(self.slot_by_owner.items()):
          s_meta = self.meta_by_slot[slot]
          for ch_id, cm in sorted(s_meta["chains"].items()):
            got_macs = self._macs_by_owner_chain[own].get(ch_id, 0)
            exp_macs = int(cm["expected_macs"])
            if got_macs != exp_macs:
              fail(
                f"incomplete_or_excess_chain_macs: owner={own} chain={ch_id} "
                f"authenticated MACs {got_macs} != policy expected {exp_macs}"
              )

    return JoinSummary(
      locked_run=self.locked_run,
      edges_streamed=self._edges_streamed,
      task_key_by_owner=dict(self.task_key_by_owner),
      seed_counts_by_owner=dict(self._seed_counts),
      macs_by_owner_chain={o: Counter(c) for o, c in self._macs_by_owner_chain.items()},
      vrf_macs_by_owner_chain={o: Counter(c) for o, c in self._vrf_macs_by_owner_chain.items()},
      preload_macs_by_owner_chain={o: Counter(c) for o, c in self._preload_macs_by_owner_chain.items()},
      vrf_mac_total_by_owner=dict(self._vrf_total),
      preload_mac_total_by_owner=dict(self._preload_total),
      observed_banks_by_inst={i: set(s) for i, s in self._observed_banks.items()},
      observed_groups_by_inst_chain={k: set(v) for k, v in self._observed_groups.items()},
      max_group_gen=dict(self._max_group_gen),
      chain_open_edge=dict(self._chain_open_edge),
      first_l_edge_by_inst_chain=dict(self._first_l_edge),
      operand_release_edge=dict(self._operand_release_edge),
      last_mac_edge_by_chain=dict(self._last_mac_edge),
      end_retire_edge=dict(self._end_retire_edge),
      diag_zero_cancel_by_inst=dict(self._diag_zero_cancel),
      stall_hist_by_inst={i: Counter(c) for i, c in self._stall_hist.items()},
      l_beats_total=self._l_beats_total,
      m_beats_total=self._m_beats_total,
      d_beats_total=self._d_beats_total,
      e2_parents_total=self._e2_parents_total,
      vme_rt_returns_total=self._vme_rt_total,
      vme_drain_returns_total=self._vme_drain_total,
    )
