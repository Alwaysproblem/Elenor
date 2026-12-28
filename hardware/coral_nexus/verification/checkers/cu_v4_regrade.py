"""V4-09: Independent O(1)-memory streaming regrader for cn_cu_v4_onetile/v1 captures.

Never trusts report.json as an oracle, never materializes edges.jsonl, retirements.jsonl, or
§6 probe streams into full lists, and never returns PASS without a caller-supplied independent
oracle. Separates dual-slot verification from per-owner actual executed slot attribution and
tracks multi-generation owners keyed by full 64-bit (ctx_slot, ctx_generation).
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  _line,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected, same_json
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  V4_PROBE_STREAMS,
  W1_TILE_GLOBAL_KINDS,
  _check_native_base_header,
  iter_v4_probe_stream,
  verify_preserved_rvv_streams,
)
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.cosim import abi, wire
from pipeline_validator.cosim.cu_capture import V4_PRESERVED_RVV_FILES, evidence_digests_v4, file_sha256
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_tasks import check_reservation, check_task_events
from pipeline_validator.cosim.native_cu import BOUNDARY_SCHEMA
from pipeline_validator.cosim.native_vme import grade_output
from pipeline_validator.cosim.native_vme_dual import VTFMM_MASK, VTFMM_MATCH
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, project_v4_source_locks
from pipeline_validator.package.cu_progress import V4_VERSION, report_digest

V4_REPORT_SCHEMA = "cn_cu_v4_report/v1"
_RETIRE_LINE_LIMIT = 4096
_BOUNDARY_MAX_BYTES = 64 << 20
_OWNER_TASK_KEY_FIELDS = (
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)
_RETIRE_IDX = {name: i for i, name in enumerate(abi.CN_RETIRE_WORD_NAMES)}
_REQUIRED_W1_TILE_KINDS = frozenset(
  {"tile_g2t_ctrl", "tile_t2g_ctrl", "tile_retire", "tile_prog_residency"}
)
_REQUIRED_W1_GROUP_KINDS = frozenset({"group_plan", "group_admit", "group_retire"})
_PRE_ADMIT_W1_KINDS = frozenset({"group_plan", "group_rollback"})
_FRAME_CPU_BASE = 0x10000
_MAX_FRAME_BYTES = 31744


def _build_slot_source_lock_meta(policy: dict[str, Any]) -> dict[str, Any]:
  """Project per-slot canonical V4 source locks and allowed sides from setup_policy."""
  if not all(k in policy for k in ("actions", "events", "views", "chains", "values", "chain_inputs")):
    return {
      "locks": [],
      "chains": [],
      "frame_bytes": int(policy.get("frame_bytes", 4096)),
      "has_preload": False,
    }
  locks = project_v4_source_locks(policy)
  views = policy.get("views", [])
  actions = policy.get("actions", [])
  chains = policy.get("chains", [])
  chain_inputs = policy.get("chain_inputs", [])
  sides_by_lock: dict[int, set[str]] = defaultdict(set)
  lock_index: dict[tuple[int, int, int, int, int, int], int] = {}
  chain_lock_id: dict[tuple[int, str], int] = {}
  next_lid = 0
  for c_idx, ch in enumerate(chains):
    if ch["source"] == "vrf":
      continue
    ci = chain_inputs[c_idx]
    for side, side_label, dim, src_key in (
      ("a", "A", int(ch["m"]), "a_src"),
      ("b", "B", int(ch["n"]), "b_src"),
    ):
      kind = 0 if ci[src_key] == "external" else 1
      ref = int(ch[f"{side}_ref"])
      v_idx = int(ch[f"{side}_view"])
      f_off = int(views[v_idx]["offset"]) + int(ch[f"{side}_offset"])
      span_len = (int(ch["k"]) - 1) * int(ch[f"{side}_stride"]) + 2 * dim
      key = (kind, ref, v_idx, f_off, span_len, int(ci[side]))
      if key not in lock_index:
        lock_index[key] = next_lid
        next_lid += 1
      lid = lock_index[key]
      sides_by_lock[lid].add(side_label)
      chain_lock_id[(c_idx, side)] = lid
  lock_entries: list[dict[str, Any]] = []
  for lid, lk in enumerate(locks):
    kind = int(lk["producer_kind"])
    ref = int(lk["producer_ref"])
    entry: dict[str, Any] = {
      "id": lid,
      "producer_kind": "local_frame" if kind == 1 else "external_move",
      "producer_ref": ref,
      "frame_offset": int(lk["frame_offset"]),
      "byte_length": int(lk["byte_length"]),
      "expected_reads": int(lk["expected_reads"]),
      "allowed_sides": frozenset(sides_by_lock.get(lid, set())),
    }
    if kind == 1:
      wv = views[ref]
      entry["writer_pc_begin"] = int(wv["pc_begin"])
      entry["writer_pc_end"] = int(wv["pc_end"])
    else:
      entry["move_event"] = int(actions[ref]["event"])
    lock_entries.append(entry)
  chain_entries: list[dict[str, Any]] = []
  for c_idx, ch in enumerate(chains):
    ce: dict[str, Any] = {
      "chain": c_idx,
      "source": str(ch["source"]),
      "first_group": int(ch["first_group"]) if ch["source"] == "preload" else 0,
      "k": int(ch["k"]),
      "slice_k": int(ch["slice_k"]) if ch["source"] == "preload" else 0,
    }
    if ch["source"] == "preload":
      for side, dim in (("a", int(ch["m"])), ("b", int(ch["n"]))):
        v_idx = int(ch[f"{side}_view"])
        ce[f"{side}_base"] = int(views[v_idx]["offset"]) + int(ch[f"{side}_offset"])
        ce[f"{side}_stride"] = int(ch[f"{side}_stride"])
        ce[f"{side}_bytes"] = 2 * dim
        ce[f"{side}_source_lock"] = chain_lock_id[(c_idx, side)]
        ce[f"load_{side}_begin"] = int(ch[f"load_{side}_begin"])
        ce[f"load_{side}_end"] = int(ch[f"load_{side}_end"])
    chain_entries.append(ce)
  return {
    "locks": lock_entries,
    "chains": chain_entries,
    "frame_bytes": int(policy["frame_bytes"]),
    "has_preload": any(ch["source"] == "preload" for ch in chains),
  }


class _V4SourceLockStreamVerifier:
  """O(1)-memory streaming verifier for V4-11 external/local source locks & ordinary VLE bypass."""

  def __init__(
    self,
    *,
    slot_meta: Mapping[str, dict[str, Any]],
    slot_by_owner: Mapping[tuple[int, int], str],
    slot_elf: Mapping[str, tuple[bytes, int]],
    inbound_moves: Mapping[tuple[int, int], dict[int, dict[str, int]]],
    wait_releases: Mapping[tuple[int, int], dict[int, int]],
    instances: int = 1,
  ) -> None:
    self._slot_meta = slot_meta
    self._slot_by_owner = slot_by_owner
    self._slot_elf = slot_elf
    self._inbound_moves = inbound_moves
    self._wait_releases = wait_releases
    self._instances = instances
    self._frame_gen: dict[tuple[int, int], int] = {}
    self._loc_valid: dict[tuple[int, int], bytearray] = {}
    self._loc_pc: dict[tuple[int, int], dict[int, int]] = {}
    self._pending_scalar_wr: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
    self._pending_vec_wr: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
    self._vec_rsp_counts: Counter[str] = Counter()
    self._fill_counts: Counter[str] = Counter()
    self._fill_counts_per_lock: Counter[tuple[tuple[int, int], int]] = Counter()
    self._close_counts: Counter[tuple[tuple[int, int], int]] = Counter()
    self._n1_pending_groups: dict[tuple[tuple[int, int], int, str], deque[dict[int, tuple[int, int]]]] = (
      defaultdict(deque)
    )
    self._n1_groups_by_owner_chain: dict[tuple[tuple[int, int], int], list[int]] = defaultdict(list)
    self._l_write_counts: Counter[str] = Counter()
    self._last_reader_closes = 0
    self._seen_vec_locks: dict[tuple[int, int], set[tuple[str, int, int, str]]] = defaultdict(set)
    self._seen_fill_locks: dict[tuple[int, int], set[tuple[str, int, int, str]]] = defaultdict(set)
    self._move_clobber_idx: dict[tuple[int, int], int] = defaultdict(int)
    self._sorted_moves: dict[tuple[int, int], list[tuple[int, int, int]]] = {
      owner: sorted((m["submit_edge"], m["frame_offset"], m["byte_length"]) for m in moves.values())
      for owner, moves in inbound_moves.items()
    }

  def _ensure_shadow(self, owner: tuple[int, int], frame_gen: int) -> None:
    if self._frame_gen.get(owner) != frame_gen:
      self._frame_gen[owner] = frame_gen
      fbytes = min(self._slot_meta[self._slot_by_owner[owner]]["frame_bytes"], _MAX_FRAME_BYTES)
      self._loc_valid[owner] = bytearray(fbytes)
      self._loc_pc[owner] = {}
      stale = [k for k in self._pending_scalar_wr if k[0] == owner]
      for k in stale:
        del self._pending_scalar_wr[k]
      stale_v = [k for k in self._pending_vec_wr if k[0] == owner]
      for k in stale_v:
        del self._pending_vec_wr[k]

  def _apply_moves_up_to(self, owner: tuple[int, int], edge: int) -> None:
    moves = self._sorted_moves.get(owner)
    if not moves:
      return
    idx = self._move_clobber_idx[owner]
    lv = self._loc_valid[owner]
    lpc = self._loc_pc[owner]
    n = len(lv)
    while idx < len(moves) and moves[idx][0] <= edge:
      _se, foff, blen = moves[idx]
      lo = max(0, foff)
      hi = min(n, foff + blen)
      for b in range(lo, hi):
        lv[b] = 0
        lpc.pop(b, None)
      idx += 1
    self._move_clobber_idx[owner] = idx

  def observe_w4_row(self, owner: tuple[int, int], row: dict[str, Any]) -> None:
    edge = int(row["edge"])
    fgen = _parse_hex_u64(row["frame_generation"], "w4_payload.frame_generation")
    self._ensure_shadow(owner, fgen)
    self._apply_moves_up_to(owner, edge)
    pkind = str(row["path_kind"])
    lv = self._loc_valid[owner]
    lpc = self._loc_pc[owner]
    n = len(lv)
    slot = self._slot_by_owner[owner]
    _text, text_base = self._slot_elf[slot]

    if pkind == "scalar_req":
      ben = int(str(row["byte_enable"]), 16)
      if ben != 0:
        req_id = int(str(row["req_id"]), 16)
        self._pending_scalar_wr[(owner, req_id)] = (int(row["addr"]), ben)
      return

    if pkind == "scalar_rsp":
      if int(row["visible"]) == 1:
        req_id = int(str(row["req_id"]), 16)
        info = self._pending_scalar_wr.pop((owner, req_id), None)
        if info is not None:
          addr, ben = info
          rel_pc = int(row["addr"]) - text_base
          for b in range(4):
            if (ben >> b) & 1:
              off = (addr + b) - _FRAME_CPU_BASE
              if 0 <= off < n:
                lv[off] = 1
                lpc[off] = rel_pc
      return

    if pkind == "vec_req":
      ben = int(str(row["byte_enable"]), 16)
      if ben != 0:
        req_id = int(str(row["req_id"]), 16)
        self._pending_vec_wr[(owner, req_id)] = (int(row["addr"]), ben)
      return

    if pkind == "vec_rsp":
      if int(row["visible"]) == 1:
        req_id = int(str(row["req_id"]), 16)
        vinfo = self._pending_vec_wr.pop((owner, req_id), None)
        if vinfo is not None:
          addr, bmask = vinfo
        else:
          addr = int(row["addr"])
          bmask = int(str(row["byte_mask"]), 16)
        # Note: w4_payload vec_rsp carries data address (not vector-store PC); RTL
        # cu_v4_operand_ingress independently enforces v_vis_pc_i against writer_pc_begin/end.
        for b in range(32):
          if (bmask >> b) & 1:
            off = (addr + b) - _FRAME_CPU_BASE
            if 0 <= off < n:
              lv[off] = 1
              lpc.pop(off, None)
        return
      if "producer_kind" not in row:
        if self._slot_meta[slot]["has_preload"]:
          fail(f"w4_payload vec_rsp at edge {edge}: missing V4-11 source-lock provenance fields")
        return
      prod = str(row["producer_kind"])
      self._vec_rsp_counts[prod] += 1
      if prod == "bypass":
        return
      slock = int(row["source_lock_id"])
      mtxn = int(str(row["move_txn"]), 16)
      pside = str(row["preload_side"])
      locks = self._slot_meta[slot]["locks"]
      if not 0 <= slock < len(locks):
        fail(f"w4_payload vec_rsp at edge {edge}: source_lock_id {slock} out of range for slot {slot}")
      lk = locks[slock]
      if lk["producer_kind"] != prod:
        fail(f"w4_payload vec_rsp at edge {edge}: lock {slock} declared {lk['producer_kind']}, got {prod}")
      if pside not in lk["allowed_sides"]:
        fail(f"w4_payload vec_rsp at edge {edge}: lock {slock} unexpected side {pside}")
      addr = int(row["addr"])
      bmask = int(str(row["byte_mask"]), 16)
      lo = _FRAME_CPU_BASE + lk["frame_offset"]
      hi = lo + lk["byte_length"]
      for b in range(32):
        if (bmask >> b) & 1:
          ba = addr + b
          if not lo <= ba < hi:
            fail(
              f"w4_payload vec_rsp at edge {edge}: byte 0x{ba:x} outside lock {slock} [0x{lo:x}, 0x{hi:x})"
            )
      if prod == "external_move":
        mv = self._inbound_moves.get(owner, {}).get(mtxn)
        if mv is None:
          fail(f"w4_payload vec_rsp at edge {edge}: external_move txn 0x{mtxn:x} absent from mfe_w6")
        if mv["submit_edge"] >= edge:
          fail(f"w4_payload vec_rsp at edge {edge}: external_move txn 0x{mtxn:x} used before submit")
        term_key = mv["terminal_id"]
        wait_edge = self._wait_releases.get(owner, {}).get(term_key)
        if wait_edge is None or wait_edge >= edge:
          fail(
            f"w4_payload vec_rsp at edge {edge}: lock {slock} external_move txn 0x{mtxn:x} "
            f"missing prior exact wait_release for key 0x{term_key:x}"
          )
      else:
        if mtxn != 0:
          fail(f"w4_payload vec_rsp at edge {edge}: local_frame forged move_txn 0x{mtxn:x}")
        w_beg, w_end = lk["writer_pc_begin"], lk["writer_pc_end"]
        for b in range(32):
          if (bmask >> b) & 1:
            off = (addr + b) - _FRAME_CPU_BASE
            if not (0 <= off < n and lv[off] == 1):
              fail(
                f"w4_payload vec_rsp at edge {edge}: local_frame lock {slock} "
                f"byte off={off} lacks local provenance"
              )
            if off in lpc and not w_beg <= lpc[off] < w_end:
              fail(
                f"w4_payload vec_rsp at edge {edge}: local_frame lock {slock} byte off={off} "
                f"written by foreign PC 0x{lpc[off]:x} outside [0x{w_beg:x}, 0x{w_end:x})"
              )
      if int(row["last_reader_close"]) == 1:
        self._last_reader_closes += 1
        self._close_counts[(owner, slock)] += 1
      self._seen_vec_locks[owner].add((prod, slock, mtxn, pside))
      if self._instances == 1:
        # Derive exact (chain, slice_index, expected_group) from w4_payload row offset & PC.
        pc_raw = row.get("pc")
        v_rel_pc: int | None = (
          _parse_hex_u64(pc_raw, "w4_payload.pc") - text_base if pc_raw is not None else None
        )
        side_l = pside.lower()
        first_byte = (bmask & -bmask).bit_length() - 1 if bmask else 0
        row_off = (addr + first_byte) - _FRAME_CPU_BASE
        cand_by_chain: dict[int, tuple[int, int]] = {}
        for ce in self._slot_meta[slot].get("chains", []):
          if ce["source"] != "preload":
            continue
          if ce.get(f"{side_l}_source_lock") != slock:
            continue
          if v_rel_pc is not None and not (
            ce[f"load_{side_l}_begin"] <= v_rel_pc < ce[f"load_{side_l}_end"]
          ):
            continue
          base = ce[f"{side_l}_base"]
          stride = ce[f"{side_l}_stride"]
          offset_in_span = row_off - base
          if offset_in_span >= 0 and stride > 0:
            k_idx = offset_in_span // stride
            in_row = offset_in_span % stride
            if 0 <= k_idx < ce["k"] and in_row < ce[f"{side_l}_bytes"]:
              sidx = k_idx // ce["slice_k"]
              exp_grp = (ce["first_group"] + sidx) & 1
              cand_by_chain[int(ce["chain"])] = (sidx, exp_grp)
        if not cand_by_chain:
          fail(
            f"w4_payload N=1 vec_rsp at edge {edge}: unable to map lock {slock} side {pside} "
            f"row_off={row_off} to any declared preload chain"
          )
        self._n1_pending_groups[(owner, slock, pside)].append(cand_by_chain)

  def observe_stall_row(self, owner: tuple[int, int], row: dict[str, Any]) -> None:
    sdk = str(row["source_delivery_kind"])
    if sdk not in ("preload_fill", "preload_l_write"):
      return
    slot = self._slot_by_owner[owner]
    locks = self._slot_meta[slot]["locks"]
    if "producer_kind" not in row:
      if locks:
        fail(
          f"stall_and_am {sdk} at edge {row.get('edge')}: missing producer_kind "
          f"for slot {slot} declaring {len(locks)} source_lock(s)"
        )
      return
    edge = int(row["edge"])
    prod = str(row["producer_kind"])
    slock = int(row["source_lock_id"])
    mtxn = int(str(row["move_txn"]), 16)
    pside = str(row["preload_side"])
    if not 0 <= slock < len(locks):
      fail(f"stall_and_am {sdk} at edge {edge}: source_lock_id {slock} out of range for slot {slot}")
    lk = locks[slock]
    if lk["producer_kind"] != prod:
      fail(f"stall_and_am {sdk} at edge {edge}: lock {slock} declared {lk['producer_kind']}, got {prod}")
    if pside not in lk["allowed_sides"]:
      fail(f"stall_and_am {sdk} at edge {edge}: lock {slock} unexpected side {pside}")
    if prod == "local_frame":
      if mtxn != 0:
        fail(f"stall_and_am {sdk} at edge {edge}: local_frame forged move_txn 0x{mtxn:x}")
    else:
      if mtxn not in self._inbound_moves.get(owner, {}):
        fail(f"stall_and_am {sdk} at edge {edge}: external_move txn 0x{mtxn:x} absent from mfe_w6")
    if sdk == "preload_fill":
      self._fill_counts[prod] += 1
      self._fill_counts_per_lock[(owner, slock)] += 1
      self._seen_fill_locks[owner].add((prod, slock, mtxn, pside))
      if self._instances == 1 and row.get("operand_group") is not None:
        got_grp = int(row["operand_group"])
        got_ch_raw = row.get("chain")
        q = self._n1_pending_groups.get((owner, slock, pside))
        if not q:
          fail(
            f"stall_and_am N=1 preload_fill at edge {edge}: unmatched lock {slock} side {pside} "
            f"(no pending w4_payload vec_rsp group expectation)"
          )
        cand_by_chain = q.popleft()
        if got_ch_raw is None or int(got_ch_raw) not in cand_by_chain:
          fail(
            f"stall_and_am N=1 preload_fill at edge {edge}: chain {got_ch_raw} not in "
            f"expected candidates {sorted(cand_by_chain)} for lock {slock} side {pside}"
          )
        ch_id = int(got_ch_raw)
        sidx, exp_grp = cand_by_chain[ch_id]
        if got_grp != exp_grp:
          fail(
            f"stall_and_am N=1 preload_fill at edge {edge}: chain {ch_id} slice {sidx} "
            f"operand_group {got_grp} != expected {exp_grp}"
          )
        obs = self._n1_groups_by_owner_chain[(owner, ch_id)]
        if not obs or obs[-1] != got_grp:
          obs.append(got_grp)
    else:
      self._l_write_counts[prod] += 1

  def finalize(self) -> dict[str, Any]:
    for owner, fill_set in self._seen_fill_locks.items():
      vec_set = self._seen_vec_locks.get(owner, set())
      unmatched = fill_set - vec_set
      if unmatched:
        fail(f"owner {owner}: preload_fill provenance {sorted(unmatched)} missing from w4_payload vec_rsp")
    for (owner, slock), cnt in self._fill_counts_per_lock.items():
      slot = self._slot_by_owner[owner]
      exp_reads = int(self._slot_meta[slot]["locks"][slock]["expected_reads"])
      close_cnt = self._close_counts.get((owner, slock), 0)
      if close_cnt > 0:
        if cnt != close_cnt * exp_reads:
          fail(
            f"owner {owner} lock {slock}: closed {close_cnt}x with preload_fill count {cnt} != "
            f"{close_cnt} * expected_reads ({exp_reads})"
          )
      elif cnt > exp_reads:
        fail(f"owner {owner} lock {slock}: preload_fill count {cnt} exceeds expected_reads {exp_reads}")
    out: dict[str, Any] = {
      "vec_rsp_by_producer": dict(sorted(self._vec_rsp_counts.items())),
      "preload_fill_by_producer": dict(sorted(self._fill_counts.items())),
      "preload_l_write_by_producer": dict(sorted(self._l_write_counts.items())),
      "last_reader_closes": self._last_reader_closes,
      "verified_locks_by_owner": {
        f"ctx{c}_gen{g}": sorted(
          {f"{prod}:lock{slock}:{pside}:txn0x{mtxn:x}" for prod, slock, mtxn, pside in locks}
        )
        for (c, g), locks in sorted(self._seen_vec_locks.items())
      },
    }
    if self._n1_groups_by_owner_chain:
      out["n1_observed_groups"] = {
        f"ctx{c}_gen{g}_c{ch}": list(gs)
        for ((c, g), ch), gs in sorted(self._n1_groups_by_owner_chain.items())
      }
    return out


def _read_strict_object(path: Path) -> dict[str, Any]:
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing artifact: {path}")
  try:
    doc = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, UnicodeDecodeError, PackageError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("INCOMPLETE", f"expected JSON object in {path}")
  return doc


def _extract_manifest_and_nonce(path: Path, expected_mode: str) -> tuple[dict[str, Any], str]:
  doc = _read_strict_object(path)
  if doc.get("mode") != expected_mode:
    raise CaptureError("input_error", f"{path}: expected mode {expected_mode!r}")
  nonce = doc.get("nonce")
  if (
    type(nonce) is not str
    or len(nonce) != 32
    or not nonce.strip("0")
    or any(c not in "0123456789abcdef" for c in nonce)
  ):
    raise CaptureError("input_error", f"{path}: invalid 32-hex nonce")
  identity = {k: v for k, v in doc.items() if k not in ("mode", "nonce", "admissions")}
  return identity, nonce


def _parse_hex_u64(value: Any, field: str) -> int:
  if type(value) is not str or not value.startswith("0x"):
    raise CaptureError("INCOMPLETE", f"{field}: expected 0x hex string")
  try:
    parsed = int(value, 16)
  except ValueError as exc:
    raise CaptureError("INCOMPLETE", f"{field}: invalid hex value") from exc
  if not 0 <= parsed < (1 << 64):
    raise CaptureError("INCOMPLETE", f"{field}: out of uint64 range")
  return parsed


def _probe_owner_pair(owner_obj: Any, field: str) -> tuple[int, int]:
  if not isinstance(owner_obj, dict):
    raise CaptureError("INCOMPLETE", f"{field}: missing owner object")
  ctx = uint(owner_obj, "ctx_slot", 1)
  gen = _parse_hex_u64(owner_obj.get("ctx_generation"), f"{field}.ctx_generation")
  return ctx, gen


def _probe_task_key_tuple(owner_obj: Any, field: str) -> tuple[int, ...]:
  if not isinstance(owner_obj, dict) or not isinstance(tk := owner_obj.get("task_key"), dict):
    raise CaptureError("INCOMPLETE", f"{field}: missing task_key")
  return tuple(_parse_hex_u64(tk.get(k), f"{field}.task_key.{k}") for k in _OWNER_TASK_KEY_FIELDS)


def _admission_task_key_tuple(owner_obj: dict[str, Any]) -> tuple[int, ...]:
  tk = owner_obj["task_key"]
  return tuple(uint(tk, k, 64) for k in _OWNER_TASK_KEY_FIELDS)


def _check_boundary_pair(
  normal: Path, passive: Path, *, last_edge: int, expected_admissions: int
) -> dict[str, Any]:
  """Authenticate normal & passive boundary.json equality modulo session plus internal invariants."""
  journals: list[dict[str, Any]] = []
  for directory in (normal, passive):
    path = directory / "boundary.json"
    if not path.is_file():
      raise CaptureError("INCOMPLETE", f"missing boundary journal: {path}")
    if path.stat().st_size > _BOUNDARY_MAX_BYTES:
      raise CaptureError("INCOMPLETE", f"{path}: boundary byte overflow")
    journal = _read_strict_object(path)
    session = journal.pop("session", None)
    expected_session = file_sha256(directory / "manifest.json")
    if journal.get("schema") != BOUNDARY_SCHEMA or session != expected_session:
      raise CaptureError("input_error", f"{path}: wrong boundary schema or session digest")
    if uint(journal, "last_edge", 32) != last_edge:
      raise CaptureError("INCOMPLETE", f"{path}: boundary last_edge differs from posedge_count")
    journals.append(journal)
  if canonical(journals[0]) != canonical(journals[1]):
    fail("passive observation changed boundary.json")

  journal = journals[1]
  messages = journal.get("messages")
  routes = journal.get("routes")
  tickets = journal.get("tickets")
  reply_queue = journal.get("reply_queue")
  if (
    not isinstance(messages, list)
    or not isinstance(routes, list)
    or not isinstance(tickets, list)
    or not isinstance(reply_queue, list)
  ):
    raise CaptureError("INCOMPLETE", "malformed boundary.json arrays")
  if len(routes) < expected_admissions:
    raise CaptureError("INCOMPLETE", "boundary.json missing Grid routes for admitted Tasks")

  sequence: dict[tuple[int, int], int] = defaultdict(int)
  link_end: dict[tuple[int, int], int] = defaultdict(int)
  previous = 0
  beats = 0
  for row in messages:
    if not isinstance(row, dict):
      raise CaptureError("INCOMPLETE", "malformed boundary message entry")
    name = row.get("type")
    if type(name) is not str or name not in wire.MSG_INDEX:
      raise CaptureError("INCOMPLETE", f"unknown boundary message type {name!r}")
    spec = wire.MESSAGES[wire.MSG_INDEX[name]]
    link = (spec["channel"], spec["dir"])
    edge = uint(row, "edge", 32)
    if uint(row, "seq", 64) != sequence[link]:
      raise CaptureError("INCOMPLETE", f"boundary sequence gap on {name}")
    if not previous <= edge <= last_edge or edge <= link_end[link]:
      fail(f"misordered P1 beats on {name}")
    previous = edge
    sequence[link] += 1
    body = row.get("body", [])
    if not isinstance(body, list):
      raise CaptureError("INCOMPLETE", f"malformed boundary body on {name}")
    if body and name not in ("MEM_REQ", "MEM_RSP", "PROGRAM_READ_RESP"):
      fail(f"payload on header-only {name}")
    beats += 1 + len(body)
    for beat_item in body:
      if not isinstance(beat_item, list) or len(beat_item) != 2:
        raise CaptureError("INCOMPLETE", f"malformed boundary body beat on {name}")
      body_edge, data = beat_item
      if type(body_edge) is not int or not edge < body_edge <= last_edge or type(data) is not str:
        fail(f"invalid {name} accepted body beat")
      edge = body_edge
    link_end[link] = edge
  if beats != uint(journal, "beat_count", 64):
    raise CaptureError("INCOMPLETE", "boundary.json beat_count mismatch")
  return journal


def _iter_retirements_stream(path: Path) -> Iterator[tuple[int, int, int, tuple[int, ...]]]:
  """Strictly stream retirements.jsonl line-by-line in O(1) memory with bounded readline."""
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing retirements stream: {path}")
  try:
    with path.open("rb") as fp:
      while True:
        peek = fp.peek(1)
        if not peek:
          return
        row, _ = _line(fp, _RETIRE_LINE_LIMIT)
        tile = uint(row, "tile")
        lane = uint(row, "lane", 4)
        edge = uint(row, "edge_ordinal", 32)
        words = row.get("words")
        if (
          type(words) is not list
          or len(words) != len(abi.CN_RETIRE_WORD_NAMES)
          or any(type(w) is not int or not 0 <= w < (1 << 32) for w in words)
        ):
          fail(f"{path}: invalid retirement words")
        yield tile, lane, edge, tuple(words)
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"unreadable or truncated retirements stream {path}: {exc}") from exc


def _stream_retire_and_uce_lockstep(
  retire_path: Path,
  uce_path: Path,
  *,
  uce_bounds: dict[str, int],
  run: str,
  instances: int,
  first_edge: int,
  last_edge: int,
  expected_retires: int,
  owners: dict[tuple[int, int], dict[str, Any]],
  owners_lo32: dict[tuple[int, int], tuple[int, int]],
  owners_lo16: dict[tuple[int, int], tuple[int, int]],
  slot_by_owner: dict[tuple[int, int], str],
  slot_elf: dict[str, tuple[bytes, int]],
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Stream passive/retirements.jsonl and probe/uce_issue.jsonl in O(1) lockstep per edge.

  Drains both streams completely to EOF/trailer and checks truncation (count < expected ->
  INCOMPLETE) before raising FAIL on any parity mismatch.
  """
  retire_iter = _iter_retirements_stream(retire_path)
  uce_iter = iter_v4_probe_stream(
    uce_path,
    stream="uce_issue",
    request_bounds=uce_bounds,
    run=run,
    instances=instances,
    last_edge=last_edge,
  )

  retire_digest = hashlib.sha256()
  retire_count = 0
  per_owner_retires: dict[tuple[int, int], dict[str, int]] = {}
  prev_edge_by_owner: dict[tuple[int, int], int] = {}

  # Track retirement stream grouped by current edge (at most 16 records per edge).
  next_ret = next(retire_iter, None)

  def pull_retire_edge(target_edge: int) -> Counter[tuple[int, int, int, int, int]]:
    nonlocal next_ret, retire_count
    bucket: Counter[tuple[int, int, int, int, int]] = Counter()
    while next_ret is not None and next_ret[2] == target_edge:
      tile, _lane, edge, words = next_ret
      ctx = words[_RETIRE_IDX["ctx_slot"]]
      gen32 = words[_RETIRE_IDX["ctx_generation"]]
      op_seq = words[_RETIRE_IDX["op_seq"]]
      subop_id = words[_RETIRE_IDX["subop_id"]]
      pc = words[_RETIRE_IDX["pc"]]
      insn = words[_RETIRE_IDX["instruction"]]
      trap = words[_RETIRE_IDX["trap"]]
      owner = owners_lo32.get((ctx, gen32))
      if tile != 0 or trap != 0 or owner is None or not first_edge <= edge <= last_edge:
        fail("retirement record does not belong to an admitted owner or trapped unexpectedly")
      if edge < prev_edge_by_owner.get(owner, 0):
        fail("non-monotonic retirement edge for owner")
      prev_edge_by_owner[owner] = edge
      slot = slot_by_owner[owner]
      text, text_base = slot_elf[slot]
      offset = pc - text_base
      if offset < 0 or offset + 4 > len(text) or offset % 4 != 0:
        fail(f"ctx{ctx} gen {owner[1]}: retired PC 0x{pc:x} outside slot {slot} .text")
      if struct.unpack_from("<I", text, offset)[0] != insn:
        fail(f"ctx{ctx} gen {owner[1]}: retired word 0x{insn:08x} differs from slot {slot} ELF at 0x{pc:x}")
      retire_digest.update(struct.pack("<7I", tile, ctx, gen32, op_seq, subop_id, pc, insn))
      retire_count += 1
      st = per_owner_retires.setdefault(
        owner,
        {
          "count": 0,
          "vtfmm": 0,
          "first_edge": edge,
          "last_edge": edge,
          "min_op_seq": op_seq,
          "max_op_seq": op_seq,
        },
      )
      st["count"] += 1
      st["vtfmm"] += int((insn & VTFMM_MASK) == VTFMM_MATCH)
      st["first_edge"] = min(st["first_edge"], edge)
      st["last_edge"] = max(st["last_edge"], edge)
      st["min_op_seq"] = min(st["min_op_seq"], op_seq)
      st["max_op_seq"] = max(st["max_op_seq"], op_seq)
      bucket[(ctx, gen32, op_seq, pc, insn)] += 1
      next_ret = next(retire_iter, None)
    return bucket

  uce_records = 0
  uce_kinds: Counter[str] = Counter()
  cur_uce_edge: int | None = None
  cur_uce_retires: Counter[tuple[int, int, int, int, int]] = Counter()
  deferred_fail: str | None = None
  expected_tk_by_owner = {
    pair: (uint(adm["owner"], "tile_id", 16), _admission_task_key_tuple(adm["owner"]))
    for pair, adm in owners.items()
  }
  issued_ops: dict[tuple[tuple[int, int], int], tuple[int, int, int]] = {}
  retired_ops: set[tuple[tuple[int, int], int]] = set()
  e2_by_op: dict[tuple[tuple[int, int], int], tuple[int, int | None]] = {}
  prev_issue_op_seq: dict[tuple[int, int], int] = {}

  def flush_uce_edge(edge: int) -> None:
    nonlocal deferred_fail
    # Any retirements strictly earlier than `edge` had zero uce_issue retires -> parity mismatch.
    while next_ret is not None and next_ret[2] < edge:
      early_edge = next_ret[2]
      early_bucket = pull_retire_edge(early_edge)
      if early_bucket and deferred_fail is None:
        deferred_fail = f"retirements.jsonl has records at edge {early_edge} absent from uce_issue.jsonl"
    arch_bucket = pull_retire_edge(edge)
    if arch_bucket != cur_uce_retires and deferred_fail is None:
      deferred_fail = (
        f"uce_issue retire mismatch at edge {edge}: uce={dict(cur_uce_retires)} arch={dict(arch_bucket)}"
      )

  for row in uce_iter:
    uce_records += 1
    stage = str(row["stage"])
    uce_kinds[stage] += 1
    row_owner = row["owner"]
    ctx, raw_gen = _probe_owner_pair(row_owner, "uce_issue.owner")
    owner: tuple[int, int] | None = (ctx, raw_gen) if (ctx, raw_gen) in owners else None
    if owner is None and stage == "retire" and raw_gen < (1 << 32):
      owner = owners_lo32.get((ctx, raw_gen))
    if owner is None and stage == "return" and raw_gen < (1 << 16):
      owner = owners_lo16.get((ctx, raw_gen))
    if owner is None:
      if deferred_fail is None:
        deferred_fail = f"uce_issue {stage}: unowned (ctx={ctx}, gen={raw_gen})"
      continue
    # R05: Validate full owner identity (tile_id + all 5 task_key fields) on every stage.
    row_tile = uint(row_owner, "tile_id", 16)
    row_tk = _probe_task_key_tuple(row_owner, f"uce_issue.{stage}.owner")
    exp_tile, exp_tk = expected_tk_by_owner[owner]
    if (row_tile != exp_tile or row_tk != exp_tk) and deferred_fail is None:
      deferred_fail = (
        f"uce_issue {stage} owner task_key mismatch for ctx{owner[0]}_gen{owner[1]}: "
        f"got (tile={row_tile}, tk={row_tk}) != expected (tile={exp_tile}, tk={exp_tk})"
      )
    edge = int(row["edge"])
    if stage == "issue" and str(row.get("valid_ready", "")) == "11":
      pc_val = _parse_hex_u64(row["pc"], "uce_issue.issue.pc")
      insn_val = _parse_hex_u64(row["insn_word"], "uce_issue.issue.insn_word")
      op_seq = int(row["op_seq"])
      slot = slot_by_owner[owner]
      text, text_base = slot_elf[slot]
      offset = pc_val - text_base
      if (offset < 0 or offset + 4 > len(text) or offset % 4 != 0) and deferred_fail is None:
        deferred_fail = f"uce_issue issue PC 0x{pc_val:x} outside slot {slot} .text"
      elif (
        0 <= offset <= len(text) - 4
        and offset % 4 == 0
        and struct.unpack_from("<I", text, offset)[0] != insn_val
        and deferred_fail is None
      ):
        deferred_fail = (
          f"uce_issue issue word 0x{insn_val:08x} at 0x{pc_val:x} differs from slot {slot} ELF"
        )
      op_key = (owner, op_seq)
      prev_seq = prev_issue_op_seq.get(owner)
      if (op_key in issued_ops or (prev_seq is not None and op_seq <= prev_seq)) and deferred_fail is None:
        deferred_fail = (
          f"uce_issue duplicate or non-monotonic op_seq={op_seq} for ctx{owner[0]}_gen{owner[1]} "
          f"(prev={prev_seq})"
        )
      prev_issue_op_seq[owner] = op_seq
      issued_ops[op_key] = (edge, pc_val, insn_val)
    elif stage == "e2_accept" and row["pc"] is not None:
      pc_val = _parse_hex_u64(row["pc"], "uce_issue.pc")
      op_seq = int(row["op_seq"])
      slot = slot_by_owner[owner]
      text, text_base = slot_elf[slot]
      if not text_base <= pc_val < text_base + len(text):
        if deferred_fail is None:
          deferred_fail = f"uce_issue e2_accept PC 0x{pc_val:x} outside slot {slot} .text"
      iss = issued_ops.get((owner, op_seq))
      if iss is None or iss[0] > edge or iss[1] != pc_val:
        if deferred_fail is None:
          deferred_fail = (
            f"uce_issue e2_accept op_seq={op_seq} pc=0x{pc_val:x} lacks prior matching issue "
            f"for ctx{owner[0]}_gen{owner[1]} (iss={iss!r}, edge={edge})"
          )
      ptag = _parse_hex_u64(row["parent_tag"], "uce_issue.parent_tag") if row.get("parent_tag") else None
      e2_by_op[(owner, op_seq)] = (edge, ptag)
    elif stage == "return":
      op_seq = int(row["op_seq"])
      iss = issued_ops.get((owner, op_seq))
      if (iss is None or iss[0] > edge) and deferred_fail is None:
        deferred_fail = (
          f"uce_issue return op_seq={op_seq} at edge {edge} lacks prior matching issue "
          f"for ctx{owner[0]}_gen{owner[1]}"
        )
      e2_info = e2_by_op.get((owner, op_seq))
      ptag = _parse_hex_u64(row["parent_tag"], "uce_issue.parent_tag") if row.get("parent_tag") else None
      if e2_info is not None and deferred_fail is None:
        if e2_info[0] > edge or (ptag is not None and e2_info[1] is not None and ptag != e2_info[1]):
          deferred_fail = (
            f"uce_issue return op_seq={op_seq} parent_tag/edge mismatch vs e2_accept "
            f"(e2={e2_info!r}, ret_edge={edge}, ret_tag={ptag!r})"
          )
    elif stage == "retire" and edge >= first_edge:
      if cur_uce_edge is not None and edge != cur_uce_edge:
        flush_uce_edge(cur_uce_edge)
        cur_uce_retires = Counter()
      cur_uce_edge = edge
      pc_val = _parse_hex_u64(row["pc"], "uce_issue.pc")
      insn_val = _parse_hex_u64(row["insn_word"], "uce_issue.insn_word")
      op_seq = int(row["op_seq"])
      op_key = (owner, op_seq)
      iss = issued_ops.get(op_key)
      if (iss is None or iss[0] > edge or iss[1] != pc_val or iss[2] != insn_val) and deferred_fail is None:
        deferred_fail = (
          f"uce_issue retire op_seq={op_seq} pc=0x{pc_val:x} word=0x{insn_val:08x} lacks matching issue "
          f"for ctx{owner[0]}_gen{owner[1]} (iss={iss!r}, edge={edge})"
        )
      if op_key in retired_ops and deferred_fail is None:
        deferred_fail = f"uce_issue duplicate retire op_seq={op_seq} for ctx{owner[0]}_gen{owner[1]}"
      retired_ops.add(op_key)
      cur_uce_retires[(ctx, raw_gen & 0xFFFFFFFF, op_seq, pc_val, insn_val)] += 1

  # Both streams must drain completely before issuing any verdict.
  if cur_uce_edge is not None:
    flush_uce_edge(cur_uce_edge)
  while next_ret is not None:
    trailing_edge = next_ret[2]
    trailing_bucket = pull_retire_edge(trailing_edge)
    if trailing_bucket and deferred_fail is None:
      deferred_fail = f"retirements.jsonl has records at edge {trailing_edge} absent from uce_issue.jsonl"

  # Truncation check MUST precede parity FAIL so dropped final lines report INCOMPLETE.
  if retire_count < expected_retires:
    raise CaptureError(
      "INCOMPLETE", f"retirements.jsonl truncated: read {retire_count} records, expected {expected_retires}"
    )
  if retire_count > expected_retires:
    fail(f"retirements.jsonl has {retire_count} records, expected {expected_retires}")
  if deferred_fail is not None:
    fail(deferred_fail)
  if set(issued_ops) != retired_ops:
    unretired = len(set(issued_ops) - retired_ops)
    unissued = len(retired_ops - set(issued_ops))
    fail(f"uce_issue issue/retire op_seq parity mismatch: unretired={unretired}, unissued={unissued}")
  if set(per_owner_retires) != set(owners):
    fail("one or more admitted owners produced zero retirements")

  retire_summary = {
    "count": retire_count,
    "identity_sha256": retire_digest.hexdigest(),
    "by_owner": {f"ctx{c}_gen{g}": per_owner_retires[(c, g)] for c, g in sorted(per_owner_retires)},
  }
  uce_summary = {"records": uce_records, "kinds": dict(uce_kinds)}
  return retire_summary, uce_summary


def _stream_edges_summary(
  passive: Path,
  window: dict[str, Any],
  *,
  instances: int,
  admitted_owner_keys: set[tuple[int, ...]],
  slot_meta: Mapping[str, dict[str, Any]] | None = None,
  slot_by_owner: Mapping[tuple[int, int], str] | None = None,
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]] | None = None,
) -> dict[str, Any]:
  """Consume passive/edges.jsonl to EOF in O(1) memory, grouping exactly N rows per DUT edge."""
  first_edge = uint(window, "first_edge", 32)
  last_edge = uint(window["status"]["0"], "posedge_count", 32)
  multi = instances > 1

  edge_count = 0
  row_count = 0
  compute_events = 0
  l_events = 0
  d_events = 0
  per_instance_compute = [0] * instances
  per_instance_l = [0] * instances
  per_instance_d = [0] * instances
  active_owner_edges: Counter[str] = Counter()

  # V4-12 MULTI per-instance rotating operand_group & cross-chain L/M/D tracking (O(1) memory).
  chain_open_edge: dict[tuple[tuple[int, int], int], int] = {}
  first_l_edge: dict[tuple[tuple[int, int], int, int], int] = {}
  max_group_gen: dict[tuple[tuple[int, int], int, int], int] = {}
  observed_groups: dict[tuple[tuple[int, int], int], set[int]] = defaultdict(set)
  tag_meta: dict[int, tuple[tuple[int, int], int, int, int]] = {}
  same_chain_lm_count = 0
  cross_chain_lm_count = 0
  triple_lmd_count = 0
  sample_triple_edges: list[dict[str, int]] = []
  sample_cross_lm_edges: list[dict[str, int]] = []

  def _resolve_owner_pair(ctx_val: int, raw_gen: int) -> tuple[int, int] | None:
    if slot_by_owner is None:
      return None
    if (ctx_val, raw_gen) in slot_by_owner:
      return (ctx_val, raw_gen)
    if owners_lo16 is not None and raw_gen < (1 << 16):
      return owners_lo16.get((ctx_val, raw_gen))
    return None

  def _check_v4_group(owner: tuple[int, int], ch: int, sidx: int, grp: int, where: str, edge: int) -> None:
    if slot_meta is None or slot_by_owner is None:
      return
    slot = slot_by_owner.get(owner)
    if slot is None:
      return
    chains_list = slot_meta[slot].get("chains", [])
    if not 0 <= ch < len(chains_list):
      fail(f"edges.jsonl {where} at edge {edge}: chain {ch} out of range for slot {slot}")
    ce = chains_list[ch]
    if ce["source"] == "preload":
      exp_grp = (int(ce["first_group"]) + sidx) & 1
      if grp != exp_grp:
        fail(
          f"edges.jsonl {where} at edge {edge}: owner {owner} chain {ch} slice {sidx} "
          f"operand_group {grp} != (first_group={ce['first_group']} + slice) mod 2 == {exp_grp}"
        )

  batch: list[dict[str, Any]] = []
  current_edge: int | None = None

  def process_batch(edge: int, rows: list[dict[str, Any]]) -> None:
    nonlocal edge_count, compute_events, l_events, d_events
    nonlocal same_chain_lm_count, cross_chain_lm_count, triple_lmd_count
    if len(rows) != instances:
      raise CaptureError(
        "INCOMPLETE", f"edges.jsonl edge {edge}: expected {instances} rows, got {len(rows)}"
      )
    edge_count += 1
    seen_inst = 0
    for row in rows:
      inst = uint(row, "instance", 4)
      seen_inst |= 1 << inst
      row_owner_pair: tuple[int, int] | None = None
      if row["owner"] is not None:
        ok = owner_key(row["owner"])
        if ok not in admitted_owner_keys:
          fail(f"edges.jsonl edge {edge} inst {inst}: unowned active lease")
        active_owner_edges[f"ctx{ok[1]}_gen{ok[2]}_inst{inst}"] += 1
        row_owner_pair = (ok[1], ok[2])
      if multi:
        conflict = row.get("conflict")
        if conflict is not False and not (type(conflict) is int and conflict == 0):
          fail(f"edges.jsonl edge {edge} inst {inst}: conflict flag set")
      for sub_field in ("entries", "transport", "terminal"):
        if sub_field in row:
          for item in events(row, sub_field):
            if isinstance(item.get("owner"), dict):
              ok = owner_key(item["owner"])
              if ok not in admitted_owner_keys:
                fail(f"edges.jsonl {sub_field} at edge {edge}: unowned record")
              if multi and sub_field in ("entries", "transport") and item.get("stage") == "chain_open":
                ch_o = uint(item, "logical_chain")
                chain_open_edge.setdefault(((ok[1], ok[2]), ch_o), edge)
      l_entries: list[tuple[tuple[int, int] | None, int, int, int]] = []
      if multi and "L" in row:
        l_list = events(row, "L")
        l_events += len(l_list)
        per_instance_l[inst] += len(l_list)
        for item in l_list:
          ch_l = uint(item, "block")
          grp_l = uint(item, "operand_group", 1)
          l_owner = _resolve_owner_pair(uint(item, "ctx_slot", 1), uint(item, "ctx_generation"))
          frag = item.get("fragment")
          sidx_l = uint(frag, "slice_index") if isinstance(frag, dict) else 0
          if l_owner is not None:
            _check_v4_group(l_owner, ch_l, sidx_l, grp_l, "L", edge)
            if isinstance(frag, dict):
              ggen = uint(frag, "group_generation")
              prev_gg = max_group_gen.get((l_owner, inst, grp_l), 0)
              if ggen < prev_gg:
                fail(
                  f"edges.jsonl L at edge {edge} inst {inst} group {grp_l}: "
                  f"group_generation regressed {ggen} < {prev_gg}"
                )
              max_group_gen[(l_owner, inst, grp_l)] = ggen
            first_l_edge.setdefault((l_owner, inst, ch_l), edge)
            observed_groups[(l_owner, ch_l)].add(grp_l)
          l_entries.append((l_owner, ch_l, sidx_l, grp_l))
      if multi and "operand" in row:
        for op in events(row, "operand"):
          stage = op.get("stage")
          if stage not in ("consume", "release", "hold"):
            continue
          frag = op.get("fragment")
          op_owner = _resolve_owner_pair(uint(op, "ctx_slot", 1), uint(op, "ctx_generation"))
          ch_op = uint(op, "block")
          grp_op = uint(op, "operand_group", 1)
          if isinstance(frag, dict) and op_owner is not None and stage in ("consume", "release"):
            sidx_op = uint(frag, "slice_index")
            _check_v4_group(op_owner, ch_op, sidx_op, grp_op, f"operand.{stage}", edge)
            tag_v = op.get("tag")
            if type(tag_v) is int:
              tag_meta[tag_v] = (op_owner, ch_op, sidx_op, grp_op)
      m_entries: list[tuple[tuple[int, int] | None, int, int, int]] = []
      for comp in events(row, "compute"):
        if comp.get("valid_lanes", 0) > 0:
          compute_events += 1
          per_instance_compute[inst] += 1
          if multi:
            tag_v = comp.get("tag")
            if type(tag_v) is int and tag_v in tag_meta:
              m_entries.append(tag_meta[tag_v])
            elif row_owner_pair is not None and comp.get("logical_chain") is not None:
              m_entries.append((row_owner_pair, uint(comp, "logical_chain"), 0, -1))
      d_chains: set[int] = set()
      if multi and "D" in row:
        d_list = events(row, "D")
        d_events += len(d_list)
        per_instance_d[inst] += len(d_list)
        for dr in d_list:
          if dr.get("logical_chain") is not None:
            d_chains.add(uint(dr, "logical_chain"))
      if multi and l_entries and m_entries:
        edge_same_lm = False
        edge_cross_lm = False
        edge_triple = False
        sample_cm: tuple[int, int, int] | None = None
        for l_own, l_ch, l_sl, l_g in l_entries:
          for m_own, m_ch, m_sl, m_g in m_entries:
            if l_own is not None and m_own is not None and l_own != m_own:
              continue
            if l_ch == m_ch and l_sl == m_sl + 1 and m_g >= 0 and l_g != m_g:
              edge_same_lm = True
            if l_ch != m_ch and (m_g < 0 or l_g != m_g):
              edge_cross_lm = True
              sample_cm = (l_ch, m_ch, l_g)
              if any(d_ch != m_ch and d_ch != l_ch for d_ch in d_chains):
                edge_triple = True
        if edge_same_lm:
          same_chain_lm_count += 1
        if edge_cross_lm:
          cross_chain_lm_count += 1
          if len(sample_cross_lm_edges) < 8 and sample_cm is not None:
            sample_cross_lm_edges.append(
              {
                "edge": edge,
                "instance": inst,
                "l_chain": sample_cm[0],
                "m_chain": sample_cm[1],
                "l_group": sample_cm[2],
              }
            )
        if edge_triple:
          triple_lmd_count += 1
          if len(sample_triple_edges) < 8 and sample_cm is not None:
            sample_triple_edges.append(
              {
                "edge": edge,
                "instance": inst,
                "l_chain": sample_cm[0],
                "m_chain": sample_cm[1],
                "l_group": sample_cm[2],
              }
            )
      for opt_field in ("phase_signal", "helper"):
        if opt_field in row and row[opt_field] is not None:
          val = row[opt_field]
          if not isinstance(val, dict):
            raise CaptureError("INCOMPLETE", f"malformed {opt_field} record at edge {edge}")
          if isinstance(val.get("owner"), dict):
            ok = owner_key(val["owner"])
            if ok not in admitted_owner_keys:
              fail(f"edges.jsonl {opt_field} at edge {edge}: unowned record")
    if seen_inst != (1 << instances) - 1:
      raise CaptureError("INCOMPLETE", f"edges.jsonl edge {edge}: incomplete instance mask {seen_inst:#x}")

  for row in iter_pair_rows(passive, window, instances=instances):
    row_count += 1
    edge = int(row["edge"])
    if current_edge is None:
      current_edge = edge
    elif edge != current_edge:
      process_batch(current_edge, batch)
      batch = []
      current_edge = edge
    batch.append(row)

  if batch and current_edge is not None:
    process_batch(current_edge, batch)

  expected_edges = last_edge - first_edge + 1
  if edge_count != expected_edges or row_count != expected_edges * instances:
    raise CaptureError(
      "INCOMPLETE", f"edges.jsonl window mismatch: edges={edge_count}/{expected_edges} rows={row_count}"
    )

  early_preload_before_open = sorted(
    f"ctx{own[0]}_gen{own[1]}_inst{inst}_c{ch}"
    for (own, inst, ch), l_ed in first_l_edge.items()
    if (own, ch) in chain_open_edge and l_ed < chain_open_edge[(own, ch)]
  )
  return {
    "first_edge": first_edge,
    "last_edge": last_edge,
    "edges": edge_count,
    "rows": row_count,
    "compute_events": compute_events,
    "l_events": l_events if multi else None,
    "d_events": d_events if multi else None,
    "per_instance_compute": per_instance_compute,
    "per_instance_l": per_instance_l if multi else None,
    "per_instance_d": per_instance_d if multi else None,
    "active_owner_edges": dict(sorted(active_owner_edges.items())),
    "operand_groups": {
      "observed_groups_by_owner_chain": {
        f"ctx{own[0]}_gen{own[1]}_c{ch}": sorted(gs) for (own, ch), gs in sorted(observed_groups.items())
      },
      "max_group_generation": {
        f"ctx{own[0]}_gen{own[1]}_inst{inst}_g{grp}": gg
        for (own, inst, grp), gg in sorted(max_group_gen.items())
      },
      "early_preload_before_open": early_preload_before_open,
      "same_chain_lm_edges": same_chain_lm_count,
      "cross_chain_lm_edges": cross_chain_lm_count,
      "triple_lmd_edges": triple_lmd_count,
      "sample_cross_lm": sample_cross_lm_edges,
      "sample_triple_lmd": sample_triple_edges,
    }
    if multi
    else None,
  }


def regrade_v4_pair(
  launch: V4Launch,
  dest: Path,
  *,
  oracle: Callable[[Mapping[str, bytes]], Mapping[Any, CuExpected]] | None = None,
  expected_slots_by_owner: Mapping[tuple[int, int], str] | None = None,
  verify_published: bool = False,
) -> dict[str, Any]:
  """Regrade one raw cn_cu_v4_onetile/v1 normal/passive pair in strict O(1) memory."""
  normal, passive = dest / "normal", dest / "passive"
  program = launch.program
  plan = launch.plan
  instances = int(program.target["capabilities"]["physical_instance_count"])

  # 1. Authenticate both slots' v4 policy & v7 progress proofs and input hashes.
  for slot in ("A", "B"):
    pkg = program.release.packages[slot]
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    if policy.get("schema") != V4_SCHEMA:
      raise CaptureError("input_error", f"slot {slot}: expected {V4_SCHEMA}")
    audit = launch.progress_by_slot.get(slot)
    if (
      not isinstance(audit, dict)
      or audit.get("version") != V4_VERSION
      or report_digest(audit) != kernel["cu_progress"]["sha256"]
    ):
      raise CaptureError("input_error", f"slot {slot}: unverified v7 progress proof")
  expected_inputs = {name: hashlib.sha256(data).hexdigest() for name, data in launch.inputs.items()}
  if expected_inputs != launch.identity["inputs_sha256"]:
    raise CaptureError("input_error", "input bytes changed since launch resolution")

  # 2. Authenticate manifests, distinct nonces, zero normal/probe, and streaming pair window.
  if (normal / "probe").exists():
    fail("normal run unexpectedly created a probe directory")
  norm_id, norm_nonce = _extract_manifest_and_nonce(normal / "manifest.json", "normal")
  pass_id, pass_nonce = _extract_manifest_and_nonce(passive / "manifest.json", "passive")
  if (
    norm_nonce == pass_nonce
    or not same_json(norm_id, launch.identity)
    or not same_json(pass_id, launch.identity)
  ):
    raise CaptureError(
      "input_error", "normal/passive manifest differs from independently resolved v4 launch"
    )

  window = read_pair_window(normal, passive)
  services = _read_strict_object(normal / "services.json")
  if not same_json(services, _read_strict_object(passive / "services.json")):
    fail("passive observation changed the service transcript")

  try:
    status = window["status"]["0"]
    first_edge = uint(window, "first_edge", 32)
    last_edge = uint(status, "posedge_count", 32)
    pending_fields = (
      "accepted_but_unreturned_credit",
      "staged_pending",
      "message_seq_gap_seen",
      "proto_err",
      "fatal_code",
    )
    if (
      first_edge != 1
      or any(uint(status, k) for k in pending_fields)
      or uint(status, "setup_total") != 2
      or uint(status, "setup_committed") != 2
      or services.get("residual_pending") != []
      or services.get("unclosed") != []
    ):
      raise CaptureError("INCOMPLETE", "unclosed services, link credit, setup or native endpoint")
    # §6.2.1 baseline purity: forbid debug/injected runs substituting for baseline.
    if (
      "injection" in services
      or "debug" in services
      or services.get("delays") != []
      or services.get("withheld") != 0
      or services.get("faults") != []
      or uint(services, "cycles", 64) != uint(window, "group_end_cycle", 64)
      or uint(services, "posedge_count", 32) != last_edge
    ):
      fail("perturbed, faulted, or inconsistent v4 completion window")
    if uint(services, "cycles", 64) > plan.max_cycles:
      raise CaptureError("INCOMPLETE", "cycle budget exceeded")

    # 3. Verify boundary.json parity & internal wire integrity.
    admissions_list = window["admissions"]
    boundary = _check_boundary_pair(
      normal, passive, last_edge=last_edge, expected_admissions=len(admissions_list)
    )

    # 4. Verify negotiated capture bounds match plan.capture exactly and check native edges header.
    passive_run = file_sha256(passive / "manifest.json")
    base_req = _read_strict_object(passive / "request.json")
    if set(base_req.keys()) != set(obs_contract.REQUIRED_REQUEST_FIELDS):
      raise CaptureError(
        "input_error", "passive/request.json must keep exact 5 cn_cu_capture_request/v1 fields"
      )
    if (
      base_req["run"] != passive_run
      or {k: base_req[k] for k in obs_contract.REQUIRED_REQUEST_FIELDS[1:]} != plan.edge_limits
    ):
      raise CaptureError(
        "input_error", "passive/request.json bounds or run differ from scenario capture plan"
      )
    _check_native_base_header(passive / "edges.jsonl", passive_run, base_req)

    probe_dir = passive / "probe"
    probe_req = _read_strict_object(probe_dir / "request.json")
    if (
      probe_req.get("schema") != "cn_cu_v4_probe_request/v1"
      or probe_req.get("run") != passive_run
      or not isinstance(probe_req.get("streams"), dict)
      or set(probe_req["streams"].keys()) != set(V4_PROBE_STREAMS)
    ):
      raise CaptureError("input_error", "invalid passive/probe/request.json schema or stream set")
    for s_name in V4_PROBE_STREAMS:
      s_req = probe_req["streams"][s_name]
      if (
        not isinstance(s_req, dict)
        or {k: s_req.get(k) for k in obs_contract.REQUIRED_REQUEST_FIELDS[1:]} != plan.probe_limits[s_name]
      ):
        raise CaptureError("input_error", f"probe/request.json.{s_name} differs from scenario capture plan")

    if not plan.include_rvv:
      for rvv_name in V4_PRESERVED_RVV_FILES:
        if (probe_dir / rvv_name).exists():
          fail(f"unexpected preserved RVV probe file when include_rvv=false: {rvv_name}")

    # 5. Build multi-gen owner table (full 64-bit ctx_generation) and cryptographically resolve actual slot.
    owners: dict[tuple[int, int], dict[str, Any]] = {}
    owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
    owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
    admitted_owner_keys: set[tuple[int, ...]] = set()
    admitted_task_keys: set[tuple[int, ...]] = set()
    for adm in admissions_list:
      ow = adm["owner"]
      ok = owner_key(ow)
      ctx = uint(ow, "ctx_slot", 1)
      gen = uint(ow, "ctx_generation", 64)
      pair = (ctx, gen)
      if pair in owners:
        fail(f"duplicate admitted owner ({ctx}, {gen})")
      owners[pair] = adm
      admitted_owner_keys.add(ok)
      admitted_task_keys.add(_admission_task_key_tuple(ow))
      k32 = (ctx, gen & 0xFFFFFFFF)
      if k32 in owners_lo32:
        raise CaptureError("input_error", f"ambiguous 32-bit ctx_generation alias on ctx {ctx}")
      owners_lo32[k32] = pair
      k16 = (ctx, gen & 0xFFFF)
      if k16 in owners_lo16:
        raise CaptureError("input_error", f"ambiguous 16-bit ctx_generation alias on ctx {ctx}")
      owners_lo16[k16] = pair

    proj_by_slot = {"A": program.projections[0], "B": program.projections[1]}
    slot_by_sig: dict[tuple[int, int, str, int, int, int], str] = {}
    slot_elf: dict[str, tuple[bytes, int]] = {}
    slot_pairs: dict[str, int] = {}
    slot_out_sizes: dict[str, dict[str, int]] = {}
    slot_lock_meta: dict[str, dict[str, Any]] = {}
    for slot in ("A", "B"):
      proj = proj_by_slot[slot]
      setup = proj.identity
      pkg = program.release.packages[slot]
      (kernel,) = pkg.view["binding_manifest"]["kernels"]
      sig = (
        setup.program_id,
        setup.program_version,
        setup.package_hash.hex(),
        setup.slot_address,
        setup.program_epoch,
        setup.text_bytes,
      )
      slot_by_sig[sig] = slot
      slot_elf[slot] = (pkg.text, setup.text_base)
      slot_pairs[slot] = int(kernel["setup_policy"]["task_pairs"])
      slot_out_sizes[slot] = {
        b["name"]: int(b["byte_length"]) for b in kernel["setup_policy"]["bindings"] if b["access"] == "w"
      }
      slot_lock_meta[slot] = _build_slot_source_lock_meta(kernel["setup_policy"])

    # Reconcile private_l2, capacity, program pins, boundary tickets, and task_events.
    private_l2 = services["private_l2"]
    authorized_l2 = {
      (
        uint(a["owner"], "ctx_slot", 1),
        uint(a["owner"], "ctx_generation", 64),
        uint(b, "binding_id", 64),
        uint(b, "binding_generation", 64),
      )
      for a in admissions_list
      for b in a["bindings"]
    }
    observed_l2 = {
      (
        uint(b, "ctx_slot", 1),
        uint(b, "ctx_generation", 64),
        uint(b, "binding_id", 64),
        uint(b, "generation", 64),
      )
      for b in private_l2
    }
    if (
      len(private_l2) != len(authorized_l2)
      or len({b["backing_id"] for b in private_l2 if b.get("backing_id") and b.get("allocation_id")})
      != len(private_l2)
      or observed_l2 != authorized_l2
    ):
      fail("missing or aliased private L2 backing")

    capacity = services["capacity"]
    live_snaps = capacity["admitted"]
    closed_snap = capacity["closed"]
    rolled_back = capacity.get("rolled_back", [])
    if (
      len(live_snaps) != len(admissions_list)
      or closed_snap["holders"]
      or closed_snap["used_pairs"]
      or closed_snap["used_terminals"]
      or closed_snap["reserves"] != len(admissions_list) + len(rolled_back)
      or closed_snap["releases"] != len(admissions_list) + len(rolled_back)
    ):
      fail("incomplete W1 capacity closure")

    prog_svc = services["program"]
    prog_refs = prog_svc["admitted"]
    if len(prog_refs) != len(admissions_list) or uint(prog_svc, "releases") != len(admissions_list):
      fail("incomplete PROGRAM reference closure")

    # Index boundary accepted tickets by task_key for independent cross-check.
    boundary_tickets_by_tk: dict[tuple[int, ...], dict[str, Any]] = {}
    for tk_row in boundary["tickets"]:
      if "accepted_edge" in tk_row and isinstance(tk_row.get("task_key"), dict):
        tkey = tuple(uint(tk_row["task_key"], k, 64) for k in _OWNER_TASK_KEY_FIELDS)
        boundary_tickets_by_tk[tkey] = tk_row

    slot_by_owner: dict[tuple[int, int], str] = {}
    owner_meta: dict[str, dict[str, Any]] = {}
    for adm, snap, pref in zip(admissions_list, live_snaps, prog_refs, strict=True):
      ow = adm["owner"]
      ctx = uint(ow, "ctx_slot", 1)
      gen = uint(ow, "ctx_generation", 64)
      pair = (ctx, gen)
      if pref["owner"] != ow:
        fail("PROGRAM pin owner differs from admitted Task")
      holders = [h for h in snap["holders"] if h["owner"] == ow and h.get("state") == "accepted"]
      if len(holders) != 1:
        fail("missing accepted W1 holder for admitted owner")
      holder = holders[0]
      sig = (
        uint(holder, "program_id", 64),
        uint(holder, "version", 64),
        str(holder["package_hash"]),
        uint(pref, "slot_address", 64),
        uint(holder, "program_epoch", 64),
        uint(pref, "bytes_served", 64),
      )
      resolved_slot = slot_by_sig.get(sig)
      if resolved_slot is None:
        fail(
          f"owner ({ctx}, {gen}): admitted PROGRAM identity matches neither Loader-verified slot A nor B"
        )
      if (
        uint(pref, "epoch", 64) != proj_by_slot[resolved_slot].identity.program_epoch
        or ("program_id" in pref and uint(pref, "program_id", 64) != sig[0])
        or ("package_hash" in pref and pref["package_hash"] != sig[2])
        or ("slot" in pref and pref["slot"] != resolved_slot)
      ):
        fail(f"owner ({ctx}, {gen}): PROGRAM pin disagrees with W1 holder")
      check_reservation(
        snap,
        ow,
        proj_by_slot[resolved_slot].identity,
        program.target,
        slot_pairs[resolved_slot],
        uint(holder, "txn_id", 64),
      )
      tkey = _admission_task_key_tuple(ow)
      btk = boundary_tickets_by_tk.get(tkey)
      if btk is None or (
        uint(btk, "program_id", 64),
        uint(btk, "version", 64),
        str(btk.get("package_hash")),
        uint(btk, "slot", 64),
        uint(btk, "epoch", 64),
      ) != (sig[0], sig[1], sig[2], sig[3], sig[4]):
        fail(f"owner ({ctx}, {gen}): boundary.json accepted ticket disagrees with slot {resolved_slot}")
      slot_by_owner[pair] = resolved_slot
      owner_meta[f"ctx{ctx}_gen{gen}"] = {
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "slot": resolved_slot,
        "program_id": sig[0],
        "program_version": sig[1],
        "package_hash": sig[2],
        "slot_address": sig[3],
        "program_epoch": sig[4],
        "text_bytes": sig[5],
        "text_sha256": proj_by_slot[resolved_slot].identity.text_sha256.hex(),
      }

    # Enforce expected slot mapping (single-gen V4Plan vs explicit multi-gen expected_slots_by_owner).
    if expected_slots_by_owner is None:
      if len(owners) != len(plan.pins) or {c for c, _ in owners} != set(plan.pins):
        fail("admitted owners differ from scheduled single-generation pins")
      for (ctx, gen), actual_slot in slot_by_owner.items():
        if actual_slot != plan.slots_by_context[ctx]:
          fail(
            f"ctx{ctx} gen {gen}: executed slot {actual_slot!r} != planned {plan.slots_by_context[ctx]!r}"
          )
    else:
      if set(owners) != set(expected_slots_by_owner):
        fail("admitted multi-generation owners differ from expected_slots_by_owner")
      for pair, actual_slot in slot_by_owner.items():
        if actual_slot != expected_slots_by_owner[pair]:
          fail(f"owner {pair}: executed slot {actual_slot!r} != expected {expected_slots_by_owner[pair]!r}")

    check_task_events(services["task_events"], owners)

    executed_slots_set = sorted(set(slot_by_owner.values()))
    unexecuted_slots = [s for s in ("A", "B") if s not in executed_slots_set]
    by_ctx_slots: dict[str, list[str]] = defaultdict(list)
    for (ctx, _gen), slot in sorted(slot_by_owner.items()):
      by_ctx_slots[f"ctx{ctx}"].append(slot)
    executed_slots_report: dict[str, Any] = {
      "by_owner": owner_meta,
      "by_context": {k: v[0] if len(v) == 1 else v for k, v in sorted(by_ctx_slots.items())},
      "executed_slots_set": executed_slots_set,
      "unexecuted_slots": unexecuted_slots,
      "distinct_slots_executed": len(executed_slots_set) == 2,
    }

    # 6. O(1)-memory streaming retirements.jsonl + lockstep probe/uce_issue.jsonl check.
    expected_retires = uint(status, "retire_records", 64)
    if uint(services, "retirements", 64) != expected_retires:
      fail("services.json retirements count differs from DUT status.retire_records")
    retire_summary, uce_summary = _stream_retire_and_uce_lockstep(
      passive / "retirements.jsonl",
      probe_dir / "uce_issue.jsonl",
      uce_bounds=probe_req["streams"]["uce_issue"],
      run=passive_run,
      instances=instances,
      first_edge=first_edge,
      last_edge=last_edge,
      expected_retires=expected_retires,
      owners=owners,
      owners_lo32=owners_lo32,
      owners_lo16=owners_lo16,
      slot_by_owner=slot_by_owner,
      slot_elf=slot_elf,
    )
    if services.get("retirement_identity_sha256") != retire_summary["identity_sha256"]:
      fail("retirement_identity_sha256 differs from streamed retirements.jsonl")

    # 7. O(1)-memory streaming passive/edges.jsonl (grouped N rows per edge).
    edges_summary = _stream_edges_summary(
      passive,
      window,
      instances=instances,
      admitted_owner_keys=admitted_owner_keys,
      slot_meta=slot_lock_meta,
      slot_by_owner=slot_by_owner,
      owners_lo16=owners_lo16,
    )

    # 8. O(1)-memory streaming remaining 4 §6 probe streams + optional 3 preserved RVV streams.
    probe_streams_summary: dict[str, Any] = {"uce_issue": uce_summary}

    # 8a. mfe_w6 FIRST (records real inbound MOVEs & wait releases for O(1) source-lock checks +
    #     strict per-(ctx_slot, ctx_generation) outbound remote_write_ack byte accounting).
    mfe_kinds: Counter[str] = Counter()
    mfe_records = 0
    outbound_ack_bytes_by_owner: dict[tuple[int, int], int] = dict.fromkeys(owners, 0)
    inbound_moves_by_owner: dict[tuple[int, int], dict[int, dict[str, int]]] = defaultdict(dict)
    wait_releases_by_owner: dict[tuple[int, int], dict[int, int]] = defaultdict(dict)
    for row in iter_v4_probe_stream(
      probe_dir / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=probe_req["streams"]["mfe_w6"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      mfe_records += 1
      ev_kind = str(row["event_kind"])
      mfe_kinds[ev_kind] += 1
      pair = _probe_owner_pair(row["owner"], "mfe_w6.owner")
      if pair not in owners:
        fail(f"mfe_w6: unowned record {pair}")
      if ev_kind == "submit" and row["direction"] == "inbound":
        txn_id = int(str(row["txn_id"]), 16)
        inbound_moves_by_owner[pair][txn_id] = {
          "submit_edge": int(row["edge"]),
          "frame_offset": int(row["frame_offset"]),
          "byte_length": int(row["byte_length"]),
          "terminal_id": int(str(row["terminal_id"]), 16),
        }
      elif ev_kind == "wait_release" and int(row["w6_state"]) == 1 and row["wait_event"] is not None:
        wev_packed = int(str(row["wait_event"]), 16)
        cur_w = wait_releases_by_owner[pair].get(wev_packed)
        if cur_w is None or int(row["edge"]) < cur_w:
          wait_releases_by_owner[pair][wev_packed] = int(row["edge"])
      elif ev_kind == "remote_write_ack" and row["direction"] == "outbound" and row["remote_ack"] == 1:
        outbound_ack_bytes_by_owner[pair] += int(row["byte_length"])
    for pair, got_bytes in outbound_ack_bytes_by_owner.items():
      expected_out_bytes = sum(slot_out_sizes[slot_by_owner[pair]].values())
      if got_bytes != expected_out_bytes:
        fail(
          f"mfe_w6 owner {pair}: outbound remote_write_ack {got_bytes}B != expected {expected_out_bytes}B"
        )
    probe_streams_summary["mfe_w6"] = {
      "records": mfe_records,
      "kinds": dict(mfe_kinds),
      "outbound_ack_bytes_by_owner": {
        f"ctx{c}_gen{g}": outbound_ack_bytes_by_owner[(c, g)]
        for c, g in sorted(outbound_ack_bytes_by_owner)
      },
    }

    source_lock_verifier = _V4SourceLockStreamVerifier(
      slot_meta=slot_lock_meta,
      slot_by_owner=slot_by_owner,
      slot_elf=slot_elf,
      inbound_moves=inbound_moves_by_owner,
      wait_releases=wait_releases_by_owner,
      instances=instances,
    )

    # 8b. w4_payload (with O(1) streaming V4-11 source-lock & ordinary-VLE provenance verification)
    w4_kinds: Counter[str] = Counter()
    w4_records = 0
    for row in iter_v4_probe_stream(
      probe_dir / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=probe_req["streams"]["w4_payload"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      w4_records += 1
      ctx, raw_gen = _probe_owner_pair(row["owner"], "w4_payload.owner")
      resolved_w4: tuple[int, int] | None = (ctx, raw_gen) if (ctx, raw_gen) in owners else None
      if resolved_w4 is None and raw_gen < (1 << 16):
        resolved_w4 = owners_lo16.get((ctx, raw_gen))
      if resolved_w4 is None:
        fail(f"w4_payload: unowned record (ctx={ctx}, gen={raw_gen})")
      w4_kinds[str(row["path_kind"])] += 1
      source_lock_verifier.observe_w4_row(resolved_w4, row)
    probe_streams_summary["w4_payload"] = {"records": w4_records, "kinds": dict(w4_kinds)}

    # 8c. w1_budget
    rolled_back_tks = {
      tuple(uint(rb["task_key"], k, 64) for k in _OWNER_TASK_KEY_FIELDS)
      for rb in rolled_back
      if isinstance(rb, dict) and isinstance(rb.get("task_key"), dict)
    }
    w1_kinds: Counter[str] = Counter()
    w1_records = 0
    for row in iter_v4_probe_stream(
      probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=probe_req["streams"]["w1_budget"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      w1_records += 1
      ev_kind = str(row["event_kind"])
      w1_kinds[ev_kind] += 1
      if ev_kind in W1_TILE_GLOBAL_KINDS:
        continue
      if ev_kind in _PRE_ADMIT_W1_KINDS:
        tk_tup = _probe_task_key_tuple(row["owner"], f"w1_budget.{ev_kind}")
        if tk_tup not in admitted_task_keys and tk_tup not in rolled_back_tks:
          fail(f"w1_budget {ev_kind}: unowned task_key")
      else:
        pair = _probe_owner_pair(row["owner"], f"w1_budget.{ev_kind}")
        if pair not in owners:
          fail(f"w1_budget {ev_kind}: unowned owner {pair}")
    missing_w1 = (_REQUIRED_W1_TILE_KINDS | _REQUIRED_W1_GROUP_KINDS) - set(w1_kinds)
    if missing_w1:
      fail(f"w1_budget missing required real Tile/Group events: {sorted(missing_w1)}")
    probe_streams_summary["w1_budget"] = {"records": w1_records, "kinds": dict(w1_kinds)}

    # 8d. stall_and_am (uniform N=1..4 L/M/D, concurrent MAC/MD/LMD tracking, & source-lock cross-check)
    stall_kinds: Counter[str] = Counter()
    stall_records = 0
    per_owner_lmd: dict[str, dict[str, int]] = {}
    observed_banks_by_owner_inst: dict[str, set[int]] = {}
    same_edge_md_by_instance: dict[str, int] = {str(i): 0 for i in range(instances)}
    same_edge_lmd_by_instance: dict[str, int] = {str(i): 0 for i in range(instances)}
    cur_edge: int | None = None
    cur_mac_instances: set[int] = set()
    cur_edge_l: dict[int, list[tuple[tuple[int, int], int | None, int | None]]] = defaultdict(list)
    cur_edge_m: dict[int, list[tuple[tuple[int, int], str, int | None, int | None, int | None]]] = (
      defaultdict(list)
    )
    cur_edge_d: dict[int, list[tuple[tuple[int, int], int | None, int | None]]] = defaultdict(list)
    max_same_edge_mac_instances = 0
    four_mac_edges = 0

    def flush_stall_edge() -> None:
      nonlocal max_same_edge_mac_instances, four_mac_edges
      cnt = len(cur_mac_instances)
      if cnt > max_same_edge_mac_instances:
        max_same_edge_mac_instances = cnt
      if cnt == 4:
        four_mac_edges += 1
      for inst_idx in set(cur_edge_m) & set(cur_edge_d):
        md_hit = False
        lmd_hit = False
        ls = cur_edge_l.get(inst_idx, [])
        for m_own, m_sdk, m_ch, m_bk, m_grp in cur_edge_m[inst_idx]:
          if m_bk is None:
            continue
          for d_own, d_ch, d_bk in cur_edge_d[inst_idx]:
            if d_own != m_own or d_bk is None or d_bk == m_bk:
              continue
            if d_ch is not None and (m_ch is None or d_ch == m_ch):
              continue
            md_hit = True
            if ls and not lmd_hit:
              for l_own, l_ch, l_grp in ls:
                if l_own != m_own or l_ch is None or m_ch is None or l_ch == m_ch:
                  continue
                if d_ch is not None and l_ch == d_ch:
                  continue
                if m_sdk == "preload_mac" and (l_grp is None or m_grp is None or l_grp == m_grp):
                  continue
                lmd_hit = True
                break
        if md_hit:
          same_edge_md_by_instance[str(inst_idx)] = same_edge_md_by_instance.get(str(inst_idx), 0) + 1
        if lmd_hit:
          same_edge_lmd_by_instance[str(inst_idx)] = same_edge_lmd_by_instance.get(str(inst_idx), 0) + 1
      cur_mac_instances.clear()
      cur_edge_l.clear()
      cur_edge_m.clear()
      cur_edge_d.clear()

    for row in iter_v4_probe_stream(
      probe_dir / "stall_and_am.jsonl",
      stream="stall_and_am",
      request_bounds=probe_req["streams"]["stall_and_am"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      stall_records += 1
      edge = int(row["edge"])
      if cur_edge is not None and edge != cur_edge:
        flush_stall_edge()
      cur_edge = edge
      sdk = str(row["source_delivery_kind"])
      stall_kinds[sdk] += 1
      owner_obj = row["owner"]
      resolved_owner: tuple[int, int] | None = None
      if owner_obj is not None:
        ctx, raw_gen = _probe_owner_pair(owner_obj, "stall_and_am.owner")
        if (ctx, raw_gen) in owners:
          resolved_owner = (ctx, raw_gen)
        elif raw_gen < (1 << 16) and (ctx, raw_gen) in owners_lo16:
          resolved_owner = owners_lo16[(ctx, raw_gen)]
        else:
          fail(f"stall_and_am: unowned record (ctx={ctx}, gen={raw_gen})")
      if resolved_owner is not None:
        source_lock_verifier.observe_stall_row(resolved_owner, row)
        inst = int(row["instance"])
        lmd_key = f"ctx{resolved_owner[0]}_gen{resolved_owner[1]}_inst{inst}"
        bucket = per_owner_lmd.setdefault(lmd_key, {"L": 0, "M": 0, "D": 0, "diag_zero_or_cancel": 0})
        row_ch = int(row["chain"]) if row.get("chain") is not None else None
        row_bk = int(row["bank"]) if row.get("bank") is not None else None
        row_grp = int(row["operand_group"]) if row.get("operand_group") is not None else None
        if sdk == "preload_l_write":
          bucket["L"] += 1
          cur_edge_l[inst].append((resolved_owner, row_ch, row_grp))
        elif sdk == "am_drain":
          bucket["D"] += 1
          if row_bk is not None:
            observed_banks_by_owner_inst.setdefault(lmd_key, set()).add(row_bk)
          cur_edge_d[inst].append((resolved_owner, row_ch, row_bk))
        elif sdk == "diag_zero_or_cancel" or row.get("diag_zero_or_cancel") == 1:
          bucket["diag_zero_or_cancel"] += 1
        elif (
          sdk in ("vrf_mac", "preload_mac")
          and int(row["effective_work"]) > 0
          and int(str(row["active_mask"]), 16) != 0
        ):
          bucket["M"] += 1
          if row_bk is not None:
            observed_banks_by_owner_inst.setdefault(lmd_key, set()).add(row_bk)
          cur_mac_instances.add(inst)
          cur_edge_m[inst].append((resolved_owner, sdk, row_ch, row_bk, row_grp))
    if cur_edge is not None:
      flush_stall_edge()
    probe_streams_summary["stall_and_am"] = {
      "records": stall_records,
      "kinds": dict(stall_kinds),
      "per_owner_instance_lmd": dict(sorted(per_owner_lmd.items())),
      "observed_banks_by_owner_instance": {
        k: sorted(v) for k, v in sorted(observed_banks_by_owner_inst.items())
      },
      "same_edge_md_by_instance": same_edge_md_by_instance,
      "same_edge_lmd_by_instance": same_edge_lmd_by_instance,
      "max_same_edge_mac_instances": max_same_edge_mac_instances,
      "four_mac_edges": four_mac_edges,
    }
    probe_streams_summary["source_locks"] = source_lock_verifier.finalize()

    preserved_rvv: dict[str, dict[str, Any]] | None = None
    if plan.include_rvv:
      preserved_rvv = verify_preserved_rvv_streams(probe_dir, last_edge=last_edge, supply_run=pass_nonce)

    # 9. Verify outputs (multi-gen safe labels) and 64-bit multi-gen flags bijection.
    gens_per_ctx: Counter[int] = Counter(ctx for ctx, _ in owners)
    is_multigen = any(cnt > 1 for cnt in gens_per_ctx.values())
    expected_outputs: dict[str, tuple[tuple[int, int], str, int]] = {}
    for pair in sorted(owners):
      ctx, gen = pair
      slot = slot_by_owner[pair]
      for local_name, size in slot_out_sizes[slot].items():
        label = f"ctx{ctx}_gen{gen}_{local_name}" if gens_per_ctx[ctx] > 1 else f"ctx{ctx}_{local_name}"
        expected_outputs[label] = (pair, local_name, size)
    if set(expected_outputs) != set(window["outputs"]):
      fail(f"output labels {sorted(window['outputs'])} differ from expected {sorted(expected_outputs)}")
    for label, (_, _, size) in expected_outputs.items():
      out_path = passive / f"{label}.bin"
      if not out_path.is_file() or out_path.stat().st_size != size:
        fail(f"output {label}.bin missing or size != {size}")

    flags_by_owner: dict[tuple[int, int], tuple[int, int]] = {}
    for row in window["flags"]:
      ctx = uint(row, "ctx_slot", 1)
      gen = uint(row, "ctx_generation", 64)
      pair = (ctx, gen)
      if pair in flags_by_owner or pair not in owners:
        fail(f"flag snapshot for {pair} is duplicate or unowned")
      flags_by_owner[pair] = (uint(row, "vme", 5), uint(row, "rvv", 5))
    if len(flags_by_owner) != len(owners):
      raise CaptureError("INCOMPLETE", "missing terminal flag snapshot for one or more owners")

    evidence_sha256 = evidence_digests_v4(
      dest, include_rvv=plan.include_rvv, include_boundary=True, output_names=sorted(expected_outputs)
    )
  except CaptureError:
    raise
  except (KeyError, IndexError, OSError, TypeError, ValueError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed v4 evidence: {exc}") from exc

  # 10. Optional caller-supplied external oracle grading.
  if oracle is not None:
    raw_expected = oracle(MappingProxyType(launch.inputs))
    if not isinstance(raw_expected, Mapping) or not raw_expected:
      raise CaptureError("input_error", "oracle must return a nonempty mapping of CuExpected")
    keys = list(raw_expected.keys())
    all_int = all(type(k) is int for k in keys)
    all_pair = all(
      isinstance(k, tuple) and len(k) == 2 and type(k[0]) is int and type(k[1]) is int for k in keys
    )
    if not (all_int or all_pair):
      raise CaptureError("input_error", "oracle keys must be uniformly int or (ctx_slot, ctx_generation)")
    if is_multigen and not all_pair:
      raise CaptureError(
        "input_error", "multi-generation window requires (ctx_slot, ctx_generation) oracle keys"
      )
    if all_int:
      if set(keys) != {ctx for ctx, _ in owners}:
        fail("oracle Context keys differ from admitted owners")
      expected_by_owner = {pair: raw_expected[pair[0]] for pair in owners}
    else:
      if set(keys) != set(owners):
        fail("oracle (ctx_slot, ctx_generation) keys differ from admitted owners")
      expected_by_owner = {pair: raw_expected[pair] for pair in owners}

    for pair, exp in expected_by_owner.items():
      if not isinstance(exp, CuExpected):
        raise CaptureError("input_error", f"owner {pair}: expected CuExpected oracle entry")
      want_flags = (exp.vme_flags, exp.rvv_flags)
      if any(type(f) is not int or not 0 <= f < 32 for f in want_flags):
        raise CaptureError("input_error", f"owner {pair}: invalid oracle flags {want_flags!r}")
      slot = slot_by_owner[pair]
      if set(exp.outputs) != set(slot_out_sizes[slot]):
        fail(f"owner {pair}: oracle output names differ from sealed bindings")
    for label, (pair, local_name, _size) in expected_outputs.items():
      exp = expected_by_owner[pair]
      data = exp.outputs[local_name]
      if not isinstance(data, bytes):
        raise CaptureError("input_error", f"{label}: oracle output must be bytes")
      actual_bytes = (passive / f"{label}.bin").read_bytes()
      errs = grade_output(data, actual_bytes, (exp.vme_flags, exp.rvv_flags), flags_by_owner[pair])
      if errs:
        fail(f"{dest}: {label}: {errs[:3]}")

  grade = "NOT_EVALUATED" if oracle is None else "PASS"
  report: dict[str, Any] = {
    "schema": V4_REPORT_SCHEMA,
    "verdict": grade,
    "execution": "DONE",
    "numerics": grade,
    "performance": "NOT_EVALUATED",
    "oracle_evaluated": oracle is not None,
    "dual_slot_verification": launch.dual_slot_verification,
    "executed_slots": executed_slots_report,
    "non_interference": {
      "non_interference": True,
      "posedge_count": last_edge,
      "group_end_cycle": services["cycles"],
      "boundary_beat_count": boundary["beat_count"],
      "outputs_checked": sorted(expected_outputs),
    },
    "streaming_edges": edges_summary,
    "probe_bundle": {
      "run": passive_run,
      "instances": instances,
      "last_edge": last_edge,
      "native_base_header": "cn_cu_edges/v1",
      "streams": probe_streams_summary,
      "preserved_rvv": preserved_rvv,
    },
    "retirements": retire_summary,
    "outputs": window["outputs"],
    "flags": window["flags"],
    "admissions": window["admissions"],
    "cycles": services["cycles"],
    "posedge_count": last_edge,
    "evidence_sha256": evidence_sha256,
  }

  # 11. Optional published report consistency check (never trusts published verdict).
  if verify_published:
    published = _read_strict_object(dest / "report.json")
    if oracle is None:
      if (dest / "run_end.json").exists():
        fail("oracle-free capture unexpectedly carries a run_end.json PASS seal")
      if published.get("verdict") != "NOT_EVALUATED":
        fail(f"oracle-free published report has forbidden verdict {published.get('verdict')!r}")
    else:
      if published.get("verdict") not in ("NOT_EVALUATED", "PASS"):
        fail(f"published report verdict {published.get('verdict')!r} incompatible with PASS regrade")
    for field in (
      "schema",
      "execution",
      "dual_slot_verification",
      "executed_slots",
      "retirements",
      "outputs",
      "flags",
      "admissions",
      "cycles",
      "posedge_count",
      "evidence_sha256",
    ):
      if field not in published:
        raise CaptureError("INCOMPLETE", f"published report.json missing required field {field!r}")
      if not same_json(published[field], report[field]):
        fail(f"published report.json.{field} differs from independent streaming recomputation")

  return report


def regrade_v4_directory(
  scenario: Path,
  config: Path,
  library: Path,
  dest: Path,
  *,
  oracle: Callable[[Mapping[str, bytes]], Mapping[Any, CuExpected]] | None = None,
  expected_slots_by_owner: Mapping[tuple[int, int], str] | None = None,
) -> dict[str, Any]:
  """Offline read-only regrade of a captured cn_cu_v4_onetile/v1 directory without running the DUT."""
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
  return regrade_v4_pair(
    launch, dest, oracle=oracle, expected_slots_by_owner=expected_slots_by_owner, verify_published=True
  )
