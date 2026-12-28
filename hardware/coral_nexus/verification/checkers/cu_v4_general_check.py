"""V4-17: Independent streaming general-model verifier for cn_cu_setup_policy/v4 runs.

Wraps `cu_v4_regrade.regrade_v4_directory` / `regrade_v4_pair` and enforces strict V4-17 physical
invariants from raw §6 passive probe streams (`mfe_w6.jsonl`, `stall_and_am.jsonl`, `edges.jsonl`,
`uce_issue.jsonl`, `w4_payload.jsonl`) without ever trusting `report.json` or hardcoding kernel names:

1. Outbound `mfe_w6`: `sum(outbound submit bytes) == sum(outbound remote_write_ack bytes) ==
   sum(declared final output bytes)` and ZERO outbound submits targeting any intermediate/scratch
   Frame offset.
2. Per-`(owner, chain)` MAC accounting (NOTE-1 + R3-NOTE-1):
   - Every MAC row in `stall_and_am.jsonl` has `diag_zero_or_cancel == 0` and exact
     `int(active_mask, 16).bit_count() == 2 * int(effective_work)`.
   - `preload_mac` is verified per `(owner, chain)` directly from `stall_and_am.jsonl`.
   - Multi-chain `vrf_mac` on `v4_n4` (where `cu_operand_store.sv:521` wires `mac_block_i = 0`)
     is attributed per `(owner, chain)` by joining `edges.jsonl` (`compute.tag`, `valid_lanes`)
     -> `uce_issue.jsonl` (`e2_accept.parent_tag` -> absolute `pc` minus executed slot `text_base`)
     -> sealed `policy["operations"]`, filtered by `policy["chains"][c]["source"]`, and cross-checked
     for exact sum equality against `stall_and_am.jsonl`.
3. PRELOAD source-lock per-side attribution (`external_move:lock*` vs `local_frame:lock*`),
   `last_reader_closes`, and ordinary `vle16.v` bypass counts.
4. Seed count & reused bank verification, dynamic 2-order shared-PC/per-access edge ordering,
   and delayed-last-reader WAR `bank_read_issue -> bank_read_deliver -> bank_write` correlation.
"""

from __future__ import annotations

import functools
import json
import struct
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import (
  _FRAME_CPU_BASE,
  _probe_owner_pair,
  _read_strict_object,
  regrade_v4_pair,
)
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.run import CosimInputError

_HEX_PREFIX = "0x"
_OP_V2_JSON = Path(__file__).resolve().parents[2] / "protocol/cu_operation_known_vectors_v2.json"


@functools.lru_cache(maxsize=1)
def _selector_csr_addr() -> int:
  doc = json.loads(_OP_V2_JSON.read_text(encoding="utf-8"))
  return int(doc["address"])


def _parse_int_or_hex(val: Any, label: str) -> int:
  if type(val) is int:
    return val
  if isinstance(val, str) and val.startswith(_HEX_PREFIX):
    return int(val, 16)
  fail(f"{label}: expected int or 0x hex string, got {val!r}")


def _resolve_owner(
  owner_obj: Any,
  owners: set[tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  label: str,
) -> tuple[int, int]:
  if isinstance(owner_obj, Mapping) and type(owner_obj.get("ctx_generation")) is int:
    ctx_raw = owner_obj.get("ctx_slot")
    if type(ctx_raw) is not int or ctx_raw not in (0, 1):
      fail(f"{label}.ctx_slot: expected 0 or 1, got {ctx_raw!r}")
    ctx, raw_gen = int(ctx_raw), int(owner_obj["ctx_generation"])
  else:
    ctx, raw_gen = _probe_owner_pair(owner_obj, label)
  pair = (ctx, raw_gen)
  if pair in owners:
    return pair
  if raw_gen < (1 << 32) and (ctx, raw_gen) in owners_lo32:
    return owners_lo32[(ctx, raw_gen)]
  if raw_gen < (1 << 16) and (ctx, raw_gen) in owners_lo16:
    return owners_lo16[(ctx, raw_gen)]
  fail(f"{label}: unowned record (ctx={ctx}, gen={raw_gen})")


def _build_owner_maps(
  report: Mapping[str, Any],
) -> tuple[
  set[tuple[int, int]],
  dict[tuple[int, int], tuple[int, int]],
  dict[tuple[int, int], tuple[int, int]],
  dict[tuple[int, int], str],
]:
  owners: set[tuple[int, int]] = set()
  owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  slot_by_owner: dict[tuple[int, int], str] = {}
  by_owner = report["executed_slots"]["by_owner"]
  for adm in report["admissions"]:
    ow = adm["owner"]
    ctx = uint(ow, "ctx_slot", 1)
    gen = uint(ow, "ctx_generation", 64)
    pair = (ctx, gen)
    owners.add(pair)
    k32 = (ctx, gen & 0xFFFFFFFF)
    if k32 in owners_lo32:
      raise CaptureError("input_error", f"ambiguous 32-bit ctx_generation alias on ctx {ctx}")
    owners_lo32[k32] = pair
    k16 = (ctx, gen & 0xFFFF)
    if k16 in owners_lo16:
      raise CaptureError("input_error", f"ambiguous 16-bit ctx_generation alias on ctx {ctx}")
    owners_lo16[k16] = pair
    key = f"ctx{ctx}_gen{gen}"
    if key not in by_owner:
      fail(f"missing executed_slots.by_owner entry for {key}")
    slot_by_owner[pair] = str(by_owner[key]["slot"])
  return owners, owners_lo32, owners_lo16, slot_by_owner


def _slot_policies_and_bases(
  launch: V4Launch,
) -> tuple[dict[str, dict[str, Any]], dict[str, int], dict[str, bytes]]:
  policies: dict[str, dict[str, Any]] = {}
  text_bases: dict[str, int] = {}
  slot_text: dict[str, bytes] = {}
  proj_by_slot = {"A": launch.program.projections[0], "B": launch.program.projections[1]}
  for slot in ("A", "B"):
    pkg = launch.program.release.packages[slot]
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    policies[slot] = dict(kernel["setup_policy"])
    text_bases[slot] = int(proj_by_slot[slot].identity.text_base)
    slot_text[slot] = bytes(pkg.text)
  return policies, text_bases, slot_text


def _match_op_by_rel_pc(policy: Mapping[str, Any], rel_pc: int, step: str) -> dict[str, Any] | None:
  for op in policy.get("operations", []):
    if op.get("step") != step:
      continue
    if int(op["pc_begin"]) <= rel_pc < int(op["pc_end"]):
      return op
  return None


def _resolve_e2_op(
  policy: Mapping[str, Any], text: bytes | None, rel_pc: int, *, instances: int
) -> dict[str, Any] | None:
  """Resolve exact operation row for an `e2_accept` parent site.

  For `instances >= 2`, decode the immediately preceding `csrrwi x0, nexus.cu.chain.select, op_idx`
  instruction at `rel_pc - 4` in the executed slot ELF so interleaved multi-chain kernels with
  overlapping `[pc_begin, pc_end)` bounding boxes attribute every MAC/seed/drain to its exact
  operation row and chain. For `instances == 1` (no SELECT CSR; strictly disjoint spans), match by
  relative PC window.
  """
  ops = policy.get("operations", [])
  if not ops:
    return None
  if instances >= 2 and text is not None and 4 <= rel_pc <= len(text):
    prev_word = struct.unpack_from("<I", text, rel_pc - 4)[0]
    sel_pattern = (_selector_csr_addr() << 20) | (5 << 12) | 0x73
    if (prev_word & 0xFFF07FFF) == sel_pattern:
      op_idx = (prev_word >> 15) & 31
      if not 0 <= op_idx < len(ops):
        fail(f"rel_pc=0x{rel_pc:x}: preceding SELECT op_idx={op_idx} out of range (len={len(ops)})")
      op_row = ops[op_idx]
      if not (int(op_row["pc_begin"]) <= rel_pc < int(op_row["pc_end"])):
        fail(
          f"rel_pc=0x{rel_pc:x}: preceding SELECT op_idx={op_idx} span "
          f"[{op_row['pc_begin']}, {op_row['pc_end']}) does not contain parent"
        )
      return op_row
  for step in ("mac", "seed", "drain"):
    matches = [
      op for op in ops if op.get("step") == step and int(op["pc_begin"]) <= rel_pc < int(op["pc_end"])
    ]
    if len(matches) > 1:
      fail(
        f"rel_pc=0x{rel_pc:x}: ambiguous overlapping {step} spans ({len(matches)} matches) "
        f"without preceding SELECT CSR"
      )
    if len(matches) == 1:
      return matches[0]
  return None


def _verify_outbound_mfe(
  probe_dir: Path,
  probe_req: Mapping[str, Any],
  *,
  passive_run: str,
  instances: int,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  slot_by_owner: Mapping[tuple[int, int], str],
  policies: Mapping[str, dict[str, Any]],
  forbid_intermediate_l2_writes: bool,
) -> dict[str, Any]:
  declared_out_bytes: dict[tuple[int, int], int] = {}
  declared_out_spans: dict[tuple[int, int], list[tuple[int, int]]] = {}
  declared_out_action_ids: dict[tuple[int, int], set[int]] = {}
  for pair in owners:
    pol = policies[slot_by_owner[pair]]
    out_bindings = {
      idx: int(b["byte_length"]) for idx, b in enumerate(pol["bindings"]) if b["access"] == "w"
    }
    declared_out_bytes[pair] = sum(out_bindings.values())
    spans: list[tuple[int, int]] = []
    act_ids: set[int] = set()
    for a_idx, act in enumerate(pol["actions"]):
      if act["kind"] == "move" and act["direction"] == "frame_to_l2":
        act_ids.add(a_idx)
        foff = int(act["frame_offset"])
        blen = int(act["byte_length"])
        spans.append((foff, foff + blen))
    declared_out_spans[pair] = spans
    declared_out_action_ids[pair] = act_ids

  submit_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  ack_bytes: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  submit_count: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  submit_spans_seen: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)

  for row in iter_v4_probe_stream(
    probe_dir / "mfe_w6.jsonl",
    stream="mfe_w6",
    request_bounds=probe_req["streams"]["mfe_w6"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "mfe_w6.owner")
    ev_kind = str(row["event_kind"])
    direction = str(row["direction"])
    if ev_kind == "submit" and direction == "outbound":
      foff = int(row["frame_offset"])
      blen = int(row["byte_length"])
      submit_bytes[pair] += blen
      submit_count[pair] += 1
      submit_spans_seen[pair].append((foff, foff + blen))
      if forbid_intermediate_l2_writes:
        matched = any(lo <= foff and foff + blen <= hi for lo, hi in declared_out_spans[pair])
        if not matched:
          fail(
            f"mfe_w6 outbound submit owner {pair}: frame range [{foff}, {foff + blen}) "
            f"outside declared output spans {declared_out_spans[pair]} (intermediate L2 leakage)"
          )
    elif ev_kind == "remote_write_ack" and direction == "outbound" and int(row["remote_ack"]) == 1:
      ack_bytes[pair] += int(row["byte_length"])

  for pair in sorted(owners):
    exp = declared_out_bytes[pair]
    if submit_bytes[pair] != exp:
      fail(f"mfe_w6 owner {pair}: outbound submit bytes {submit_bytes[pair]} != declared output {exp}")
    if ack_bytes[pair] != exp:
      fail(
        f"mfe_w6 owner {pair}: outbound remote_write_ack bytes {ack_bytes[pair]} != declared output {exp}"
      )
    if submit_bytes[pair] != ack_bytes[pair]:
      fail(
        f"mfe_w6 owner {pair}: outbound submit bytes {submit_bytes[pair]} != ack bytes {ack_bytes[pair]}"
      )

  return {
    "outbound_submit_bytes_by_owner": {f"ctx{c}_gen{g}": submit_bytes[(c, g)] for c, g in sorted(owners)},
    "outbound_ack_bytes_by_owner": {f"ctx{c}_gen{g}": ack_bytes[(c, g)] for c, g in sorted(owners)},
    "outbound_submit_count_by_owner": {f"ctx{c}_gen{g}": submit_count[(c, g)] for c, g in sorted(owners)},
  }


def _verify_mac_and_seed_accounting(
  passive: Path,
  probe_dir: Path,
  probe_req: Mapping[str, Any],
  *,
  window: dict[str, Any],
  passive_run: str,
  instances: int,
  last_edge: int,
  owners: set[tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  slot_by_owner: Mapping[tuple[int, int], str],
  policies: Mapping[str, dict[str, Any]],
  text_bases: Mapping[str, int],
  slot_text: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
  # 1. Stream stall_and_am.jsonl: verify active_mask == 2 * effective_work & diag_zero_or_cancel == 0.
  stall_vrf_total: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  stall_vrf_by_chain: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  stall_preload_total: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  stall_preload_by_chain: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  diag_zero_count = 0

  for row in iter_v4_probe_stream(
    probe_dir / "stall_and_am.jsonl",
    stream="stall_and_am",
    request_bounds=probe_req["streams"]["stall_and_am"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    sdk = str(row["source_delivery_kind"])
    if sdk == "diag_zero_or_cancel" or int(row.get("diag_zero_or_cancel", 0)) != 0:
      diag_zero_count += 1
      fail(f"stall_and_am edge {row['edge']}: unexpected diag_zero_or_cancel record on clean run")
    if sdk not in ("vrf_mac", "preload_mac"):
      continue
    if row["owner"] is None:
      fail(f"stall_and_am {sdk} edge {row['edge']}: missing owner")
    pair = _resolve_owner(row["owner"], owners, owners_lo32, owners_lo16, "stall_and_am.owner")
    eff = int(row["effective_work"])
    mask_int = int(str(row["active_mask"]), 16)
    mask_bits = mask_int.bit_count()
    if eff <= 0 or mask_int == 0:
      fail(
        f"stall_and_am {sdk} edge {row['edge']}: "
        f"zero effective_work={eff} or active_mask={row['active_mask']}"
      )
    if mask_bits != 2 * eff:
      fail(
        f"stall_and_am {sdk} edge {row['edge']}: "
        f"active_mask bit_count {mask_bits} != 2 * effective_work {eff}"
      )
    ch = row.get("chain")
    if type(ch) is not int:
      fail(f"stall_and_am {sdk} edge {row['edge']}: missing integer chain")
    if sdk == "vrf_mac":
      stall_vrf_total[pair] += eff
      stall_vrf_by_chain[pair][ch] += eff
    else:
      stall_preload_total[pair] += eff
      stall_preload_by_chain[pair][ch] += eff

  # 2. Stream uce_issue.jsonl (e2_accept): map (owner, parent_tag) -> (rel_pc, kind, chain)
  #    and count VTZERO seed accepts per owner.
  tag_to_mac_chain: dict[tuple[tuple[int, int], int], int] = {}
  opseq_to_mac_chain: dict[tuple[tuple[int, int], int], int] = {}
  seed_count_by_owner: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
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
    pol = policies[slot]
    abs_pc = _parse_int_or_hex(row["pc"], "uce_issue.pc")
    rel_pc = abs_pc - text_bases[slot]
    ptag_raw = row.get("parent_tag")
    op_row = _resolve_e2_op(
      pol, slot_text[slot] if slot_text is not None else None, rel_pc, instances=instances
    )
    if op_row is not None and op_row.get("step") == "mac":
      if ptag_raw is None:
        fail(f"uce_issue e2_accept owner {pair} rel_pc=0x{rel_pc:x}: missing parent_tag on MAC op")
      ptag = _parse_int_or_hex(ptag_raw, "uce_issue.parent_tag")
      ch_id = int(op_row["chain"])
      tag_to_mac_chain[(pair, ptag)] = ch_id
      if "op_seq" in row and row["op_seq"] is not None:
        opseq_to_mac_chain[(pair, int(row["op_seq"]))] = ch_id
    elif op_row is not None and op_row.get("step") == "seed":
      seed_count_by_owner[pair] += 1

  # 3. Stream edges.jsonl compute events: join (owner, compute.tag) -> chain, split by chain source,
  #    and cross-check exact sum equality against stall_and_am.jsonl!
  joined_chain_macs: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  joined_vrf_sum: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
  joined_vrf_by_chain: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}
  joined_preload_by_chain: dict[tuple[int, int], Counter[int]] = {p: Counter() for p in owners}

  for row in iter_pair_rows(passive, window, instances=instances):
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
      tag_val = comp.get("tag")
      matched_owner: tuple[int, int] | None = None
      if type(tag_val) is int:
        if row_owner is not None and (row_owner, tag_val) in tag_to_mac_chain:
          matched_owner = row_owner
        else:
          # Fallback: tag encodes ctx_slot in its low owner bits; find unique owner with matching tag.
          cands = [p for p in owners if (p, tag_val) in tag_to_mac_chain]
          if len(cands) == 1:
            matched_owner = cands[0]
          elif row_owner is not None:
            fail(
              f"edges.jsonl edge {row['edge']}: compute tag 0x{tag_val:x} for owner {row_owner} "
              f"not found in uce_issue e2_accept MAC tags"
            )
          else:
            fail(f"edges.jsonl edge {row['edge']}: compute tag 0x{tag_val:x} matched {len(cands)} owners")
        ch = tag_to_mac_chain[(matched_owner, tag_val)]
      elif instances == 1 and type(comp.get("op_seq")) is int:
        opseq_val = int(comp["op_seq"])
        comp_owner: tuple[int, int] | None = row_owner
        if "ctx_slot" in comp and "ctx_generation" in comp:
          comp_owner = _resolve_owner(comp, owners, owners_lo32, owners_lo16, "edges.compute")
        if comp_owner is not None and (comp_owner, opseq_val) in opseq_to_mac_chain:
          matched_owner = comp_owner
        else:
          cands = [p for p in owners if (p, opseq_val) in opseq_to_mac_chain]
          if len(cands) == 1:
            matched_owner = cands[0]
          else:
            fail(
              f"edges.jsonl edge {row['edge']}: N=1 compute op_seq={opseq_val} owner={comp_owner} "
              f"not found in uce_issue e2_accept MAC op_seqs"
            )
        ch = opseq_to_mac_chain[(matched_owner, opseq_val)]
        if "logical_chain" in comp and comp["logical_chain"] is not None:
          if int(comp["logical_chain"]) != ch:
            fail(
              f"edges.jsonl edge {row['edge']}: N=1 compute logical_chain {comp['logical_chain']} != "
              f"uce_issue chain {ch}"
            )
      else:
        fail(f"edges.jsonl edge {row['edge']}: compute event missing integer tag")
      joined_chain_macs[matched_owner][ch] += vlanes
      ch_src = str(policies[slot_by_owner[matched_owner]]["chains"][ch]["source"])
      if ch_src == "vrf":
        joined_vrf_sum[matched_owner] += vlanes
        joined_vrf_by_chain[matched_owner][ch] += vlanes
      else:
        joined_preload_by_chain[matched_owner][ch] += vlanes

  # Cross-check edges+uce_issue sums against stall_and_am.jsonl (R18: per-chain VRF & PRELOAD parity!)
  for pair in sorted(owners):
    if joined_vrf_sum[pair] != stall_vrf_total[pair]:
      fail(
        f"owner {pair}: joined edges+uce_issue vrf_mac sum {joined_vrf_sum[pair]} != "
        f"stall_and_am vrf_mac total {stall_vrf_total[pair]}"
      )
    if dict(joined_vrf_by_chain[pair]) != dict(stall_vrf_by_chain[pair]):
      fail(
        f"owner {pair}: joined vrf_mac per-chain {dict(joined_vrf_by_chain[pair])} != "
        f"stall_and_am vrf_mac per-chain {dict(stall_vrf_by_chain[pair])}"
      )
    if dict(joined_preload_by_chain[pair]) != dict(stall_preload_by_chain[pair]):
      fail(
        f"owner {pair}: joined preload_mac per-chain {dict(joined_preload_by_chain[pair])} != "
        f"stall_and_am preload_mac per-chain {dict(stall_preload_by_chain[pair])}"
      )
    if sum(stall_preload_by_chain[pair].values()) != stall_preload_total[pair]:
      fail(f"owner {pair}: stall_and_am preload_mac sum mismatch")

  return {
    "diag_zero_or_cancel": diag_zero_count,
    "per_owner_chain_macs": {
      f"ctx{c}_gen{g}": {str(ch): cnt for ch, cnt in sorted(joined_chain_macs[(c, g)].items())}
      for c, g in sorted(owners)
    },
    "per_owner_vrf_mac_total": {f"ctx{c}_gen{g}": stall_vrf_total[(c, g)] for c, g in sorted(owners)},
    "per_owner_preload_mac_total": {
      f"ctx{c}_gen{g}": stall_preload_total[(c, g)] for c, g in sorted(owners)
    },
    "seed_count_by_owner": {f"ctx{c}_gen{g}": seed_count_by_owner[(c, g)] for c, g in sorted(owners)},
    "_raw_chain_macs": joined_chain_macs,
    "_raw_seed_counts": seed_count_by_owner,
  }


def _verify_preload_source_locks(
  report: Mapping[str, Any],
  owners: set[tuple[int, int]],
  expected_preload_specs_by_owner: Mapping[tuple[int, int], Mapping[str, Any]],
) -> None:
  sl = report["probe_bundle"]["streams"].get("source_locks")
  if not isinstance(sl, dict):
    fail("missing probe_bundle.streams.source_locks summary")
  fill_by_prod = sl.get("preload_fill_by_producer", {})
  lwrite_by_prod = sl.get("preload_l_write_by_producer", {})
  vec_rsp_by_prod = sl.get("vec_rsp_by_producer", {})
  verified_by_owner = sl.get("verified_locks_by_owner", {})
  last_closes = int(sl.get("last_reader_closes", 0))

  total_expected_locks = 0
  expected_kinds_global: set[str] = set()
  require_bypass = False

  for pair, spec in expected_preload_specs_by_owner.items():
    if pair not in owners:
      fail(f"expected_preload_specs_by_owner references unknown owner {pair}")
    key = f"ctx{pair[0]}_gen{pair[1]}"
    observed_entries = list(verified_by_owner.get(key, []))
    # Each entry has format "<producer_kind>:lock<id>:<side>:txn0x<hex>"
    obs_by_side: dict[str, set[str]] = defaultdict(set)
    obs_locks: set[int] = set()
    for ent in observed_entries:
      parts = ent.split(":")
      if len(parts) != 4:
        fail(f"source_locks malformed verified entry {ent!r}")
      pkind, lock_tok, side, _txn = parts
      obs_by_side[side].add(pkind)
      obs_locks.add(int(lock_tok.removeprefix("lock")))
      expected_kinds_global.add(pkind)

    exp_sides = spec.get("sides", {})
    for side, want_kinds in exp_sides.items():
      want_set = {want_kinds} if isinstance(want_kinds, str) else set(want_kinds)
      got_set = obs_by_side.get(side, set())
      if got_set != want_set:
        fail(
          f"owner {pair} PRELOAD side {side}: observed producers {sorted(got_set)} != "
          f"expected {sorted(want_set)} (entries={observed_entries})"
        )
    if "expected_locks" in spec:
      want_locks = int(spec["expected_locks"])
      if len(obs_locks) != want_locks:
        fail(f"owner {pair}: observed lock count {len(obs_locks)} != expected {want_locks}")
      total_expected_locks += want_locks
    else:
      total_expected_locks += len(obs_locks)
    if spec.get("expect_ordinary_vle_bypass", False):
      require_bypass = True

  if last_closes != total_expected_locks:
    fail(f"source_locks.last_reader_closes={last_closes} != expected_locks={total_expected_locks}")
  for pkind in expected_kinds_global:
    if int(fill_by_prod.get(pkind, 0)) <= 0:
      fail(f"source_locks.preload_fill_by_producer[{pkind!r}] must be > 0, got {fill_by_prod}")
    if int(lwrite_by_prod.get(pkind, 0)) <= 0:
      fail(f"source_locks.preload_l_write_by_producer[{pkind!r}] must be > 0, got {lwrite_by_prod}")
  if require_bypass and int(vec_rsp_by_prod.get("bypass", 0)) <= 0:
    fail(f"source_locks.vec_rsp_by_producer['bypass'] must be > 0, got {vec_rsp_by_prod}")


def _verify_expected_chain_macs(
  raw_chain_macs: Mapping[tuple[int, int], Counter[int]],
  expected_chain_macs_by_owner: Mapping[tuple[int, int], Mapping[int, int]],
  owners: set[tuple[int, int]],
) -> None:
  if set(expected_chain_macs_by_owner) != owners:
    fail(
      f"expected_chain_macs_by_owner keys {sorted(expected_chain_macs_by_owner)} != "
      f"admitted owners {sorted(owners)}"
    )
  for pair, want_map in expected_chain_macs_by_owner.items():
    got_map = dict(raw_chain_macs[pair])
    want_clean = {int(ch): int(cnt) for ch, cnt in want_map.items() if int(cnt) > 0}
    if got_map != want_clean:
      fail(f"owner {pair}: hardware per-chain MACs {got_map} != expected {want_clean}")


def check_v4_general_run(
  scenario: Path,
  config: Path,
  library: Path,
  dest: Path,
  *,
  oracle: Callable[[Mapping[str, bytes]], Mapping[Any, CuExpected]],
  expected_chain_macs_by_owner: Mapping[tuple[int, int], Mapping[int, int]] | None = None,
  expected_preload_specs_by_owner: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
  expected_slots_by_owner: Mapping[tuple[int, int], str] | None = None,
  expected_seed_count_by_owner: Mapping[tuple[int, int], int] | None = None,
  expected_reused_banks_by_owner: Mapping[tuple[int, int], set[int]] | None = None,
  forbid_intermediate_l2_writes: bool = True,
) -> dict[str, Any]:
  """Run full V4-17 independent streaming check on a captured `cn_cu_v4_onetile/v1` directory."""
  if not scenario.is_file():
    raise CaptureError("INCOMPLETE", f"missing scenario: {scenario}")
  try:
    doc = yaml.load(scenario.read_bytes(), Loader=_StrictHwYamlLoader)
  except (OSError, ValueError, yaml.YAMLError) as exc:
    raise CaptureError("input_error", f"invalid scenario {scenario}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("input_error", f"expected scenario mapping in {scenario}")
  try:
    launch = prepare_v4_launch(doc, scenario, config, library, mask=1)
  except CosimInputError as exc:
    raise CaptureError("input_error", str(exc)) from exc

  return check_v4_general_pair(
    launch,
    dest,
    oracle=oracle,
    expected_chain_macs_by_owner=expected_chain_macs_by_owner,
    expected_preload_specs_by_owner=expected_preload_specs_by_owner,
    expected_slots_by_owner=expected_slots_by_owner,
    expected_seed_count_by_owner=expected_seed_count_by_owner,
    expected_reused_banks_by_owner=expected_reused_banks_by_owner,
    forbid_intermediate_l2_writes=forbid_intermediate_l2_writes,
    verify_published=True,
  )


def check_v4_general_pair(
  launch: V4Launch,
  dest: Path,
  *,
  oracle: Callable[[Mapping[str, bytes]], Mapping[Any, CuExpected]],
  expected_chain_macs_by_owner: Mapping[tuple[int, int], Mapping[int, int]] | None = None,
  expected_preload_specs_by_owner: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
  expected_slots_by_owner: Mapping[tuple[int, int], str] | None = None,
  expected_seed_count_by_owner: Mapping[tuple[int, int], int] | None = None,
  expected_reused_banks_by_owner: Mapping[tuple[int, int], set[int]] | None = None,
  forbid_intermediate_l2_writes: bool = True,
  verify_published: bool = True,
) -> dict[str, Any]:
  """Run full V4-17 independent streaming check on a `V4Launch` + capture directory."""
  report = regrade_v4_pair(
    launch,
    dest,
    oracle=oracle,
    expected_slots_by_owner=expected_slots_by_owner,
    verify_published=verify_published,
  )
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

  mfe_summary = _verify_outbound_mfe(
    probe_dir,
    probe_req,
    passive_run=passive_run,
    instances=instances,
    last_edge=last_edge,
    owners=owners,
    owners_lo32=owners_lo32,
    owners_lo16=owners_lo16,
    slot_by_owner=slot_by_owner,
    policies=policies,
    forbid_intermediate_l2_writes=forbid_intermediate_l2_writes,
  )

  mac_summary = _verify_mac_and_seed_accounting(
    passive,
    probe_dir,
    probe_req,
    window=window,
    passive_run=passive_run,
    instances=instances,
    last_edge=last_edge,
    owners=owners,
    owners_lo32=owners_lo32,
    owners_lo16=owners_lo16,
    slot_by_owner=slot_by_owner,
    policies=policies,
    text_bases=text_bases,
    slot_text=slot_text,
  )

  raw_chain_macs: dict[tuple[int, int], Counter[int]] = mac_summary.pop("_raw_chain_macs")
  raw_seed_counts: dict[tuple[int, int], int] = mac_summary.pop("_raw_seed_counts")

  if expected_chain_macs_by_owner is not None:
    _verify_expected_chain_macs(raw_chain_macs, expected_chain_macs_by_owner, owners)

  if expected_seed_count_by_owner is not None:
    for pair, want_seeds in expected_seed_count_by_owner.items():
      if pair not in owners:
        fail(f"expected_seed_count_by_owner references unknown owner {pair}")
      if raw_seed_counts[pair] != int(want_seeds):
        fail(f"owner {pair}: seed E2 count {raw_seed_counts[pair]} != expected {want_seeds}")

  if expected_reused_banks_by_owner is not None:
    obs_banks = report["probe_bundle"]["streams"]["stall_and_am"]["observed_banks_by_owner_instance"]
    for pair, want_banks in expected_reused_banks_by_owner.items():
      prefix = f"ctx{pair[0]}_gen{pair[1]}_inst"
      found: set[int] = set()
      for k, blist in obs_banks.items():
        if k.startswith(prefix):
          found.update(int(b) for b in blist)
      want_set = set(want_banks)
      if found != want_set:
        fail(f"owner {pair}: observed banks {sorted(found)} != expected exact banks {sorted(want_set)}")

  if expected_preload_specs_by_owner is not None:
    _verify_preload_source_locks(report, owners, expected_preload_specs_by_owner)

  report["general_check"] = {"outbound_mfe": mfe_summary, "mac_accounting": mac_summary}
  return report


def _load_probe_context(
  passive_dir: Path,
  *,
  last_edge: int | None = None,
  instances: int | None = None,
  run_id: str | None = None,
) -> tuple[Path, dict[str, Any], str, int, int]:
  probe_dir = passive_dir / "probe" if (passive_dir / "probe").is_dir() else passive_dir
  req_path = probe_dir / "probe_request.json"
  if not req_path.is_file():
    req_path = probe_dir / "request.json"
  probe_req = _read_strict_object(req_path)
  resolved_run = run_id if run_id is not None else str(probe_req["run"])
  if instances is not None:
    resolved_inst = instances
  elif "instances" in probe_req:
    resolved_inst = int(probe_req["instances"])
  else:
    # Read instances from first header line of w4_payload.jsonl if omitted from probe_request.json
    import json

    hdr_line = (probe_dir / "w4_payload.jsonl").read_text(encoding="utf-8").splitlines()[0]
    resolved_inst = int(json.loads(hdr_line)["instances"])
  if last_edge is None:
    window = read_pair_window(passive_dir.parent / "normal", passive_dir)
    last_edge = int(window["status"]["0"]["posedge_count"])
  return probe_dir, probe_req, resolved_run, resolved_inst, last_edge


def inspect_dyn2order_accesses(
  passive_dir: Path,
  slot_text_base: int,
  p_range: tuple[int, int],
  q_range: tuple[int, int],
  *,
  yp_range: tuple[int, int] | None = None,
  yq_range: tuple[int, int] | None = None,
  last_edge: int | None = None,
) -> dict[str, Any]:
  """Join `w4_payload.jsonl` (`req_id >> 8 == op_seq`, `addr`) with `uce_issue.jsonl` (`op_seq -> pc`).

  Returns relative load/store PCs and min/max DUT edges for `P`/`YP` vs `Q`/`YQ`.
  """
  probe_dir, probe_req, run_id, instances, resolved_last_edge = _load_probe_context(
    passive_dir, last_edge=last_edge
  )

  op_seq_to_rel_pc: dict[int, int] = {}
  for row in iter_v4_probe_stream(
    probe_dir / "uce_issue.jsonl",
    stream="uce_issue",
    request_bounds=probe_req["streams"]["uce_issue"],
    run=run_id,
    instances=instances,
    last_edge=resolved_last_edge,
  ):
    if str(row["stage"]) != "issue":
      continue
    op_seq = _parse_int_or_hex(row["op_seq"], "uce_issue.op_seq")
    abs_pc = _parse_int_or_hex(row["pc"], "uce_issue.pc")
    op_seq_to_rel_pc[op_seq] = abs_pc - slot_text_base

  p_load_pcs: set[int] = set()
  q_load_pcs: set[int] = set()
  p_store_pcs: set[int] = set()
  q_store_pcs: set[int] = set()
  p_edges: list[int] = []
  q_edges: list[int] = []

  def _in_range(off: int, rng: tuple[int, int] | None) -> bool:
    return rng is not None and rng[0] <= off < rng[1]

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=run_id,
    instances=instances,
    last_edge=resolved_last_edge,
  ):
    pkind = str(row["path_kind"])
    if pkind != "vec_req":
      continue
    addr = int(row["addr"])
    if addr < _FRAME_CPU_BASE:
      continue
    foff = addr - _FRAME_CPU_BASE
    req_id = _parse_int_or_hex(row["req_id"], "w4_payload.req_id")
    op_seq = req_id >> 8
    rel_pc = op_seq_to_rel_pc.get(op_seq)
    if rel_pc is None:
      continue
    is_write = int(str(row["byte_enable"]), 16) != 0
    edge = int(row["edge"])
    if not is_write:
      if _in_range(foff, p_range):
        p_load_pcs.add(rel_pc)
        p_edges.append(edge)
      elif _in_range(foff, q_range):
        q_load_pcs.add(rel_pc)
        q_edges.append(edge)
    else:
      if _in_range(foff, yp_range or p_range):
        p_store_pcs.add(rel_pc)
        p_edges.append(edge)
      elif _in_range(foff, yq_range or q_range):
        q_store_pcs.add(rel_pc)
        q_edges.append(edge)

  return {
    "p_load_pcs": sorted(p_load_pcs),
    "q_load_pcs": sorted(q_load_pcs),
    "p_store_pcs": sorted(p_store_pcs),
    "q_store_pcs": sorted(q_store_pcs),
    "p_min_edge": min(p_edges) if p_edges else None,
    "p_max_edge": max(p_edges) if p_edges else None,
    "q_min_edge": min(q_edges) if q_edges else None,
    "q_max_edge": max(q_edges) if q_edges else None,
    "p_access_count": len(p_edges),
    "q_access_count": len(q_edges),
  }


def verify_delayed_last_reader_war(
  passive_dir: Path,
  frame_offset: int,
  *,
  byte_length: int = 16,
  target_read_op_seq: int | None = None,
  last_edge: int | None = None,
) -> dict[str, Any]:
  """Correlate `bank_read_issue` -> `bank_read_deliver` -> post-read `bank_write` on a physical line.

  Per R3-NOTE-3 and cu_probe_inc.svh:968-989 / cn_v4_probe.inc:349-386:
  - `bank_read_issue` and `bank_write` emit 16-bit physical SPM line addresses (`paddr`), while
    `vec_req` emits CPU addresses (`0x10000 + frame_offset`) with `op_seq = req_id >> 8` matching
    `bank_read_issue` `(req_id >> 16)`.
  - Correlating by `target_read_op_seq` (or the first `vec_req` read at `0x10000 + frame_offset`)
    discovers the exact physical SPM line `addr` and checks that every post-read `bank_write`
    overlapping that line's `byte_mask` occurs strictly AFTER the reader's `bank_read_deliver`.
  """
  probe_dir, probe_req, run_id, instances, resolved_last_edge = _load_probe_context(
    passive_dir, last_edge=last_edge
  )

  cpu_lo = _FRAME_CPU_BASE + (frame_offset & ~0x1F)
  cpu_hi = _FRAME_CPU_BASE + ((frame_offset + byte_length - 1) & ~0x1F)
  resolved_op_seq = target_read_op_seq
  read_issue_by_req: dict[int, int] = {}
  read_deliver_by_req: dict[int, int] = {}
  target_phys_lines: set[int] = set()
  target_byte_mask: int = 0
  post_write_vec_req_edges: list[tuple[int, int]] = []  # (edge, op_seq)

  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=run_id,
    instances=instances,
    last_edge=resolved_last_edge,
  ):
    pkind = str(row["path_kind"])
    edge = int(row["edge"])
    addr = int(row["addr"])
    req_id = _parse_int_or_hex(row["req_id"], "w4_payload.req_id")
    bmask = _parse_int_or_hex(row["byte_mask"], "w4_payload.byte_mask")
    ben = _parse_int_or_hex(row["byte_enable"], "w4_payload.byte_enable")
    if pkind == "vec_req" and cpu_lo <= addr <= cpu_hi:
      if ben == 0 and resolved_op_seq is None:
        resolved_op_seq = req_id >> 8
      elif ben != 0 and resolved_op_seq is not None and (req_id >> 8) > resolved_op_seq:
        post_write_vec_req_edges.append((edge, req_id >> 8))
    elif pkind == "bank_read_issue" and resolved_op_seq is not None and (req_id >> 16) == resolved_op_seq:
      read_issue_by_req[req_id] = edge
      target_phys_lines.add(addr & ~0x1F)
      target_byte_mask |= bmask
    elif pkind == "bank_read_deliver" and req_id in read_issue_by_req:
      read_deliver_by_req[req_id] = edge

  if not read_issue_by_req or not target_phys_lines:
    fail(f"no bank_read_issue observed for Frame offset {frame_offset} (op_seq={resolved_op_seq})")
  if set(read_deliver_by_req) != set(read_issue_by_req):
    fail("one or more target bank_read_issue beats never observed bank_read_deliver")

  first_read_issue = min(read_issue_by_req.values())
  last_read_issue = max(read_issue_by_req.values())
  last_read_deliver = max(read_deliver_by_req.values())

  # Second pass to filter writes at exact target_phys_lines overlapping target_byte_mask
  matching_writes: list[tuple[int, int]] = []  # (edge, op_seq)
  for row in iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=run_id,
    instances=instances,
    last_edge=resolved_last_edge,
  ):
    if str(row["path_kind"]) == "bank_write":
      addr = int(row["addr"])
      bmask = _parse_int_or_hex(row["byte_mask"], "w4_payload.byte_mask")
      if (addr & ~0x1F) in target_phys_lines and (bmask & target_byte_mask) != 0:
        req_id = _parse_int_or_hex(row["req_id"], "w4_payload.req_id")
        matching_writes.append((int(row["edge"]), req_id >> 16))

  post_read_write_pairs = [(e, s) for e, s in matching_writes if e >= first_read_issue]
  if not post_read_write_pairs:
    fail(
      f"no post-read bank_write observed at phys_lines={sorted(target_phys_lines)} "
      f"(Frame offset {frame_offset}) after read issue edge {first_read_issue} "
      f"(all writes={[e for e, _ in matching_writes]})"
    )
  earliest_post_write, earliest_post_write_op_seq = min(post_read_write_pairs, key=lambda t: t[0])
  if earliest_post_write <= last_read_deliver:
    fail(
      f"WAR violation: post-read bank_write at edge {earliest_post_write} <= "
      f"last bank_read_deliver at edge {last_read_deliver}"
    )

  # Optional UCE issue edge for the post-read overwrite op_seq (proves real in-flight WAR race).
  earliest_post_write_issue: int | None = None
  uce_path = probe_dir / "uce_issue.jsonl"
  if uce_path.is_file() and "uce_issue" in probe_req.get("streams", {}):
    for row in iter_v4_probe_stream(
      uce_path,
      stream="uce_issue",
      request_bounds=probe_req["streams"]["uce_issue"],
      run=run_id,
      instances=instances,
      last_edge=resolved_last_edge,
    ):
      if str(row["stage"]) == "issue" and int(row["op_seq"]) == earliest_post_write_op_seq:
        earliest_post_write_issue = int(row["edge"])
        break

  post_write_vec_req_for_op = [e for e, s in post_write_vec_req_edges if s == earliest_post_write_op_seq]
  return {
    "target_read_op_seq": resolved_op_seq,
    "target_phys_lines": sorted(target_phys_lines),
    "read_beat_count": len(read_issue_by_req),
    "first_read_issue_edge": first_read_issue,
    "last_read_issue_edge": last_read_issue,
    "last_read_deliver_edge": last_read_deliver,
    "earliest_post_read_write_op_seq": earliest_post_write_op_seq,
    "earliest_post_read_write_issue_edge": earliest_post_write_issue,
    "earliest_post_read_vec_req_edge": (
      min(post_write_vec_req_for_op) if post_write_vec_req_for_op else None
    ),
    "earliest_post_read_write_edge": earliest_post_write,
    "all_post_read_write_edges": [e for e, _ in post_read_write_pairs],
  }


__all__ = [
  "check_v4_general_pair",
  "check_v4_general_run",
  "inspect_dyn2order_accesses",
  "verify_delayed_last_reader_war",
]
