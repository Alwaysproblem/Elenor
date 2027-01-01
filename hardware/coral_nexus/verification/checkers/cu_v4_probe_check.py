"""V4-08: Independent O(1)-memory strict checker for §6 read-only V4 probe side-streams."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, NoReturn, TypeGuard

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, _line
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract

_CONTROL_PROBE_YAML = Path(__file__).resolve().parents[2] / "protocol/cu_v4_control_and_probe.yaml"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_PREFIX_RE = re.compile(r"^0x[0-9a-f]+$")
_HEX_BYTES_RE = re.compile(r"^(?:[0-9a-f]{2})*$")
_CONTROL_LIMIT = 4096

W4_PATH_KINDS = frozenset(
  {
    "scalar_req",
    "scalar_rsp",
    "bank_write",
    "bank_read_issue",
    "bank_read_deliver",
    "store_visible",
    "vec_req",
    "vec_rsp",
    "pe_consume",
  }
)

W1_TILE_GLOBAL_KINDS = frozenset(
  {
    "tile_g2t_ctrl",
    "tile_t2g_ctrl",
    "tile_t2g_evt",
    "tile_prog_g2t",
    "tile_prog_t2g",
    "tile_prog_setup",
    "tile_prog_residency",
  }
)

W1_EVENT_KINDS = frozenset(
  {
    "tile_g2t_ctrl",
    "tile_t2g_ctrl",
    "tile_t2g_evt",
    "tile_prog_g2t",
    "tile_prog_t2g",
    "tile_prog_setup",
    "tile_prog_residency",
    "tile_phase_open",
    "tile_phase_release",
    "tile_matrix_last_use_commit",
    "tile_retire",
    "group_plan",
    "group_hold",
    "group_bind",
    "group_final",
    "group_queue",
    "group_admit",
    "group_last_use_receipt",
    "group_last_use_ack",
    "group_cancel",
    "group_retire",
    "group_rollback",
  }
)

STALL_DELIVERY_KINDS = frozenset(
  {
    "preload_fill",
    "preload_l_write",
    "preload_mac",
    "vrf_mac",
    "diag_zero_or_cancel",
    "am_drain",
    "stall_only",
  }
)

MFE_DIRECTIONS = frozenset({"inbound", "outbound", "control"})
V4_PRODUCER_KINDS = frozenset({"external_move", "local_frame", "bypass"})
_V4_PROVENANCE_FIELDS = ("producer_kind", "source_lock_id", "move_txn", "preload_side")


def _validate_v4_source_lock_fields(
  stream: str, row: dict[str, Any], *, allow_fields: bool, allow_bypass: bool
) -> None:
  present = [k for k in _V4_PROVENANCE_FIELDS if k in row]
  if not present:
    return
  if not allow_fields:
    _invalid(f"{stream}: unexpected source-lock provenance fields {present}")
  if len(present) != len(_V4_PROVENANCE_FIELDS):
    missing = [k for k in _V4_PROVENANCE_FIELDS if k not in row]
    _invalid(f"{stream}: incomplete source-lock provenance fields, missing {missing}")
  pkind = row["producer_kind"]
  if pkind not in V4_PRODUCER_KINDS or (pkind == "bypass" and not allow_bypass):
    _invalid(f"{stream}: invalid producer_kind {pkind!r}")
  slock = row["source_lock_id"]
  mtxn = row["move_txn"]
  pside = row["preload_side"]
  if pkind == "bypass":
    if slock is not None or mtxn is not None or pside is not None:
      _invalid(f"{stream}: bypass row must have null source_lock_id/move_txn/preload_side")
    if row.get("last_reader_close", 0) != 0:
      _invalid(f"{stream}: bypass row cannot set last_reader_close=1")
    return
  if not _is_int(slock) or not 0 <= slock < 32:
    _invalid(f"{stream}: source_lock_id must be int in [0, 31], got {slock!r}")
  if not _is_hex_str(mtxn):
    _invalid(f"{stream}: move_txn must be lossless 0x hex string, got {mtxn!r}")
  mtxn_val = int(mtxn, 16)
  if not 0 <= mtxn_val < (1 << 32):
    _invalid(f"{stream}: move_txn out of uint32 range: {mtxn!r}")
  if pkind == "local_frame" and mtxn_val != 0:
    _invalid(f"{stream}: local_frame cannot carry non-zero move_txn {mtxn!r}")
  if pside not in ("A", "B"):
    _invalid(f"{stream}: preload_side must be 'A' or 'B', got {pside!r}")


def load_v4_probe_contract(yaml_path: Path = _CONTROL_PROBE_YAML) -> dict[str, Any]:
  """Load the frozen §6 observation schema contract directly from cu_v4_control_and_probe.yaml."""
  doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
  s6 = doc["read_only_observation_streams_s6"]
  return {
    "native_base_header": str(s6["native_base_header"]),
    "side_stream_family": str(s6["side_stream_family"]),
    "edge_counter_bits": int(s6["common_rules"]["edge_counter_bits"]),
    "at_max_accepted": int(s6["common_rules"]["at_max_accepted"]),
    "overflow_verdict": str(s6["common_rules"]["overflow_or_truncation_verdict"]),
    "preserved_original_rvv_streams": list(s6["preserved_original_rvv_streams"]),
    "streams": dict(s6["streams"]),
  }


_CONTRACT = load_v4_probe_contract()
V4_PROBE_STREAMS: tuple[str, ...] = tuple(_CONTRACT["streams"].keys())


def _invalid(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _is_int(v: Any) -> TypeGuard[int]:
  return type(v) is int


def _is_hex_str(v: Any) -> bool:
  return isinstance(v, str) and bool(_HEX_PREFIX_RE.fullmatch(v))


def _v4_request_digest(run: str, stream: str, bounds: dict[str, int]) -> str:
  payload = {
    "max_edge_records": int(bounds["max_edge_records"]),
    "max_edges": int(bounds["max_edges"]),
    "max_row_bytes": int(bounds["max_row_bytes"]),
    "max_total_bytes": int(bounds["max_total_bytes"]),
    "run": run,
    "stream": stream,
  }
  return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("ascii")).hexdigest()


def _check_owner(owner: Any, *, allow_null: bool = False) -> None:
  if owner is None:
    if allow_null:
      return
    _invalid("null owner where non-null owner is required")
  if not isinstance(owner, dict):
    _invalid("owner must be an object")
  if set(owner.keys()) != {"tile_id", "ctx_slot", "ctx_generation", "task_key"}:
    _invalid(f"unexpected owner keys: {sorted(owner.keys())}")
  if not _is_int(owner["tile_id"]) or owner["tile_id"] < 0:
    _invalid("owner.tile_id must be a non-negative integer")
  if not _is_int(owner["ctx_slot"]) or owner["ctx_slot"] not in (0, 1):
    _invalid("owner.ctx_slot must be 0 or 1")
  if not _is_hex_str(owner["ctx_generation"]):
    _invalid("owner.ctx_generation must be a lossless 0x hex string")
  tk = owner["task_key"]
  req_tk = {"launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle"}
  if not isinstance(tk, dict) or set(tk.keys()) != req_tk:
    _invalid("owner.task_key missing required fields")
  for k in req_tk:
    if not _is_hex_str(tk[k]):
      _invalid(f"owner.task_key.{k} must be a lossless 0x hex string")


def _validate_stream_row(
  stream: str, row: dict[str, Any], *, instances: int, last_edge: int, prev_edge: int
) -> int:
  spec = _CONTRACT["streams"][stream]
  for field in spec["required_fields"]:
    if field not in row:
      _invalid(f"{stream}: missing required field {field!r}")

  edge = row["edge"]
  if edge is None:
    if stream != "w1_budget":
      _invalid(f"{stream}: edge cannot be null")
    if row["link_beat"] is not None:
      _invalid("w1_budget: edge=null requires link_beat=null")
    hc = row.get("host_cycle")
    if not _is_int(hc) or hc < 0:
      _invalid("w1_budget: edge=null requires non-negative integer host_cycle")
    next_prev_edge = prev_edge
  else:
    if not _is_int(edge) or edge < 1 or edge > last_edge:
      _invalid(f"{stream}: edge {edge!r} outside [1, {last_edge}]")
    if edge < prev_edge:
      _invalid(f"{stream}: non-monotonic edge {edge} < {prev_edge}")
    next_prev_edge = edge

  if stream == "w4_payload":
    _check_owner(row["owner"])
    if not _is_hex_str(row["frame_generation"]):
      _invalid("w4_payload: frame_generation must be lossless 0x hex")
    if row["path_kind"] not in W4_PATH_KINDS:
      _invalid(f"w4_payload: invalid path_kind {row['path_kind']!r}")
    if not _is_hex_str(row["req_id"]):
      _invalid("w4_payload: req_id must be lossless 0x hex")
    if row["bank"] is not None and (not _is_int(row["bank"]) or row["bank"] < 0):
      _invalid("w4_payload: bank must be null or non-negative int")
    if not _is_int(row["addr"]) or row["addr"] < 0:
      _invalid("w4_payload: addr must be non-negative int")
    if not _is_hex_str(row["byte_mask"]) or not _is_hex_str(row["byte_enable"]):
      _invalid("w4_payload: byte_mask/byte_enable must be lossless 0x hex")
    phex = row["payload_hex"]
    if not isinstance(phex, str) or not _HEX_BYTES_RE.fullmatch(phex):
      _invalid("w4_payload: payload_hex must be even-length lowercase hex")
    if not _is_int(row["resp_status"]) or row["resp_status"] < 0:
      _invalid("w4_payload: resp_status must be non-negative int")
    if row["visible"] not in (0, 1) or not _is_int(row["visible"]):
      _invalid("w4_payload: visible must be 0 or 1")
    if row["last_reader_close"] not in (0, 1) or not _is_int(row["last_reader_close"]):
      _invalid("w4_payload: last_reader_close must be 0 or 1")
    _validate_v4_source_lock_fields(
      "w4_payload", row, allow_fields=(row["path_kind"] == "vec_rsp"), allow_bypass=True
    )

  elif stream == "w1_budget":
    if row["event_kind"] not in W1_EVENT_KINDS:
      _invalid(f"w1_budget: invalid event_kind {row['event_kind']!r}")
    _check_owner(row["owner"], allow_null=(row["event_kind"] in W1_TILE_GLOBAL_KINDS))
    if row["link_beat"] is not None and (not _is_int(row["link_beat"]) or row["link_beat"] < 0):
      _invalid("w1_budget: link_beat must be null or non-negative int")
    for hk in ("program_epoch", "ticket_key", "phase_grant_mask"):
      if not _is_hex_str(row[hk]):
        _invalid(f"w1_budget: {hk} must be lossless 0x hex")
    for nk in ("reserved_pairs", "free_pairs", "reserved_terminals", "free_terminals"):
      if not _is_int(row[nk]) or row[nk] < 0:
        _invalid(f"w1_budget: {nk} must be non-negative int")
    if row["reserved_pairs"] + row["free_pairs"] != instances:
      _invalid(
        "w1_budget: pair conservation violated "
        f"({row['reserved_pairs']} + {row['free_pairs']} != {instances})"
      )
    if row["reserved_terminals"] + row["free_terminals"] != 2 * instances + 8:
      _invalid(
        f"w1_budget: terminal conservation violated "
        f"({row['reserved_terminals']} + {row['free_terminals']} != {2 * instances + 8})"
      )
    if row["last_use_locked"] not in (0, 1) or not _is_int(row["last_use_locked"]):
      _invalid("w1_budget: last_use_locked must be 0 or 1")

  elif stream == "stall_and_am":
    if not _is_int(row["instance"]) or not 0 <= row["instance"] < instances:
      _invalid(f"stall_and_am: invalid instance {row['instance']!r}")
    allow_null = row["source_delivery_kind"] == "am_drain"
    _check_owner(row["owner"], allow_null=allow_null)
    if row["source_delivery_kind"] not in STALL_DELIVERY_KINDS:
      _invalid(f"stall_and_am: invalid source_delivery_kind {row['source_delivery_kind']!r}")
    for nullable_int in ("chain", "bank", "operand_group", "k_cursor", "drain_row"):
      v = row[nullable_int]
      if v is not None and (not _is_int(v) or v < 0):
        _invalid(f"stall_and_am: {nullable_int} must be null or non-negative int")
    for hk in ("group_generation", "active_mask", "drain_word"):
      if not _is_hex_str(row[hk]):
        _invalid(f"stall_and_am: {hk} must be lossless 0x hex")
    eff = row["effective_work"]
    if not _is_int(eff) or eff < 0:
      _invalid("stall_and_am: effective_work must be non-negative int")
    if row["source_delivery_kind"] == "diag_zero_or_cancel" and eff != 0:
      _invalid("stall_and_am: diag_zero_or_cancel row cannot report effective_work > 0")
    if eff > 0 and int(row["active_mask"], 16) == 0:
      _invalid("stall_and_am: zero active_mask cannot report effective_work > 0")
    allowed_stalls = set(spec["stall_bit_names"])
    sbits = row["stall_bits"]
    if (
      not isinstance(sbits, list)
      or any(not isinstance(b, str) or b not in allowed_stalls for b in sbits)
      or len(set(sbits)) != len(sbits)
    ):
      _invalid("stall_and_am: stall_bits must be unique canonical stall names")
    _validate_v4_source_lock_fields(
      "stall_and_am",
      row,
      allow_fields=(row["source_delivery_kind"] in ("preload_fill", "preload_l_write")),
      allow_bypass=False,
    )
    sdk = row["source_delivery_kind"]
    if "parent_tag" in row:
      if sdk not in ("preload_mac", "vrf_mac", "diag_zero_or_cancel") or not _is_hex_str(row["parent_tag"]):
        _invalid(f"stall_and_am: invalid parent_tag {row['parent_tag']!r} on {sdk}")
    if "pe_strip" in row:
      if (
        sdk not in ("preload_mac", "vrf_mac", "diag_zero_or_cancel")
        or not _is_int(row["pe_strip"])
        or row["pe_strip"] < 0
      ):
        _invalid(f"stall_and_am: invalid pe_strip {row['pe_strip']!r} on {sdk}")
    for arr_k in ("pe_a", "pe_b"):
      if arr_k in row:
        vals = row[arr_k]
        if (
          sdk not in ("preload_mac", "vrf_mac", "diag_zero_or_cancel")
          or not isinstance(vals, list)
          or not vals
          or any(not _is_int(x) or not (0 <= x < (1 << 32)) for x in vals)
        ):
          _invalid(f"stall_and_am: invalid {arr_k} array on {sdk}")
    if "drain_txn" in row:
      if sdk != "am_drain" or not _is_hex_str(row["drain_txn"]):
        _invalid(f"stall_and_am: invalid drain_txn {row['drain_txn']!r} on {sdk}")
    if "l_word" in row:
      if sdk != "preload_l_write" or not _is_int(row["l_word"]) or not (0 <= row["l_word"] <= 7):
        _invalid(f"stall_and_am: invalid l_word {row['l_word']!r} on {sdk}")
    if "l_slice" in row:
      if sdk != "preload_l_write" or not _is_int(row["l_slice"]) or row["l_slice"] < 0:
        _invalid(f"stall_and_am: invalid l_slice {row['l_slice']!r} on {sdk}")
    if "l_incarnation" in row:
      if sdk != "preload_l_write" or not _is_hex_str(row["l_incarnation"]):
        _invalid(f"stall_and_am: invalid l_incarnation {row['l_incarnation']!r} on {sdk}")

  elif stream == "uce_issue":
    _check_owner(row["owner"])
    if not _is_int(row["lane"]) or row["lane"] < 0:
      _invalid("uce_issue: lane must be non-negative int")
    if row["stage"] not in set(spec["stages"]):
      _invalid(f"uce_issue: invalid stage {row['stage']!r}")
    if not _is_int(row["op_seq"]) or row["op_seq"] < 0:
      _invalid("uce_issue: op_seq must be non-negative int")
    for opt_hex in ("pc", "insn_word", "parent_tag"):
      if row[opt_hex] is not None and not _is_hex_str(row[opt_hex]):
        _invalid(f"uce_issue: {opt_hex} must be null or lossless 0x hex")
    if row["valid_ready"] not in ("10", "11"):
      _invalid(f"uce_issue: invalid valid_ready {row['valid_ready']!r}")

  elif stream == "mfe_w6":
    _check_owner(row["owner"])
    if not _is_int(row["selector"]) or row["selector"] < 0:
      _invalid("mfe_w6: selector must be non-negative int")
    if not _is_hex_str(row["txn_id"]) or not _is_hex_str(row["terminal_id"]):
      _invalid("mfe_w6: txn_id and terminal_id must be lossless 0x hex")
    if row["event_kind"] not in set(spec["event_kinds"]):
      _invalid(f"mfe_w6: invalid event_kind {row['event_kind']!r}")
    if row["direction"] not in MFE_DIRECTIONS:
      _invalid(f"mfe_w6: invalid direction {row['direction']!r}")
    for nk in ("frame_offset", "l2_offset", "byte_length", "w6_state"):
      if not _is_int(row[nk]) or row[nk] < 0:
        _invalid(f"mfe_w6: {nk} must be non-negative int")
    if row["remote_ack"] not in (0, 1) or not _is_int(row["remote_ack"]):
      _invalid("mfe_w6: remote_ack must be 0 or 1")
    if row["event_kind"] == "remote_write_ack" and (
      row["direction"] != "outbound" or row["remote_ack"] != 1
    ):
      _invalid("mfe_w6: remote_write_ack requires direction='outbound' and remote_ack=1")
    if row["direction"] == "inbound" and (
      row["remote_ack"] != 0 or row["event_kind"] == "remote_write_ack"
    ):
      _invalid("mfe_w6: inbound transfer cannot emit remote_write_ack or remote_ack=1")
    if row["remote_ack"] == 1 and (
      row["event_kind"] != "remote_write_ack" or row["direction"] != "outbound"
    ):
      _invalid("mfe_w6: remote_ack=1 is only legal on outbound remote_write_ack")
    if row["wait_event"] is not None and not _is_hex_str(row["wait_event"]):
      _invalid("mfe_w6: wait_event must be null or lossless 0x hex")

  return next_prev_edge


def iter_v4_probe_stream(
  path: Path, *, stream: str, request_bounds: dict[str, int], run: str, instances: int, last_edge: int
) -> Iterator[dict[str, Any]]:
  """Stream and strictly validate one §6 V4 probe JSONL file in O(1) memory."""
  if (
    stream not in _CONTRACT["streams"]
    or not isinstance(run, str)
    or not _HEX64_RE.fullmatch(run)
    or not _is_int(instances)
    or not 1 <= instances <= 4
    or not _is_int(last_edge)
    or last_edge < 0
  ):
    raise CaptureError("input_error", "invalid stream, run, instances, or last_edge")

  width = _CONTRACT["edge_counter_bits"]
  if last_edge > _CONTRACT["at_max_accepted"]:
    _invalid(f"{stream}: last_edge {last_edge} exceeds 32-bit saturating ceiling")

  if not isinstance(request_bounds, dict):
    _invalid(f"{stream}: missing capture bounds")
  req_keys = set(obs_contract.REQUIRED_REQUEST_FIELDS[1:])
  if set(request_bounds) - (req_keys | {"request_sha256"}) or not req_keys.issubset(set(request_bounds)):
    raise CaptureError("input_error", f"{stream}: invalid capture bounds fields")
  bounds: dict[str, int] = {}
  for k in req_keys:
    v = request_bounds[k]
    if not _is_int(v) or v <= 0 or v >= (1 << 64):
      _invalid(f"{stream}: bound {k} must be a positive uint64")
    bounds[k] = v

  if last_edge >= min(bounds["max_edges"], 1 << width):
    _invalid(f"{stream}: last_edge {last_edge} reaches or exceeds negotiated edge limit")

  expected_req_digest = _v4_request_digest(run, stream, bounds)
  if "request_sha256" in request_bounds and request_bounds["request_sha256"] != expected_req_digest:
    raise CaptureError("input_error", f"{stream}: probe request_sha256 mismatch")

  expected_header = {
    "schema": _CONTRACT["streams"][stream]["schema"],
    "family": _CONTRACT["side_stream_family"],
    "stream": stream,
    "run_identity_digest": run,
    "capture_request_digest": expected_req_digest,
    "tile": 0,
    "contexts": 2,
    "instances": instances,
  }
  expected_first_edge = 1 if last_edge > 0 else 0
  remaining = bounds["max_total_bytes"]
  expected_seq = 0
  prev_edge = 0

  try:
    with path.open("rb") as fp:
      header, _ = _line(fp, _CONTROL_LIMIT)
      if header != expected_header or any(
        type(header[k]) is not int for k in ("tile", "contexts", "instances")
      ):
        raise CaptureError("input_error", f"{stream}: header does not match independent contract")

      while True:
        row_limit = max(_CONTROL_LIMIT, min(bounds["max_row_bytes"], sys.maxsize - 2))
        row, size = _line(fp, row_limit)
        if "complete" in row or "overflow" in row:
          trailer = row
          break
        if size > bounds["max_row_bytes"] or size > remaining:
          _invalid(f"{stream}: row exceeds negotiated max_row_bytes or max_total_bytes")
        if expected_seq >= bounds["max_edge_records"]:
          _invalid(f"{stream}: row count exceeds negotiated max_edge_records")
        if not _is_int(row.get("seq")) or row["seq"] != expected_seq:
          _invalid(f"{stream}: non-contiguous seq (expected {expected_seq}, got {row.get('seq')!r})")
        row_run = row.get("run")
        if not isinstance(row_run, str) or not row_run:
          _invalid(f"{stream}: missing run attribution")
        if row_run != run:
          raise CaptureError("FAIL", f"{stream}: cross-run stitching")
        prev_edge = _validate_stream_row(
          stream, row, instances=instances, last_edge=last_edge, prev_edge=prev_edge
        )
        expected_seq += 1
        remaining -= size
        yield row

      if (
        set(trailer.keys()) != {"complete", "records", "first_edge", "last_edge", "overflow"}
        or trailer["complete"] is not True
        or trailer["overflow"] is not False
        or not _is_int(trailer["records"])
        or trailer["records"] != expected_seq
        or not _is_int(trailer["first_edge"])
        or trailer["first_edge"] != expected_first_edge
        or not _is_int(trailer["last_edge"])
        or trailer["last_edge"] != last_edge
        or fp.read(1)
      ):
        _invalid(f"{stream}: incomplete, overflowing, or inconsistent trailer or trailing bytes")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"{stream}: cannot read probe file: {exc}") from exc


def _stream_preserved_rvv_file(
  path: Path, *, expected_schema: str, last_edge: int, dense: bool, supply_run: str | None = None
) -> dict[str, Any]:
  row_count = 0
  prev_edge = 0
  try:
    with path.open("rb") as fp:
      header, _ = _line(fp, _CONTROL_LIMIT)
      if header.get("schema") != expected_schema:
        raise CaptureError("input_error", f"{path.name}: unexpected schema {header.get('schema')!r}")
      if expected_schema == "cn_probe_rvv_supply/v1" and supply_run is not None:
        if header.get("run") != supply_run:
          raise CaptureError("FAIL", f"{path.name}: supply run mismatch")
      while True:
        row, _ = _line(fp, 65536)
        if row.get("event") == "end":
          trailer = row
          break
        edge = row.get("edge")
        if not _is_int(edge) or edge < 1 or edge > last_edge:
          _invalid(f"{path.name}: edge {edge!r} outside [1, {last_edge}]")
        if dense:
          if edge != row_count + 1:
            _invalid(f"{path.name}: non-dense edge {edge} (expected {row_count + 1})")
        else:
          if edge < prev_edge:
            _invalid(f"{path.name}: non-monotonic edge {edge} < {prev_edge}")
        prev_edge = edge
        row_count += 1
      if (
        trailer.get("complete") is not True
        or not _is_int(trailer.get("records"))
        or trailer["records"] != row_count
        or fp.read(1)
      ):
        _invalid(f"{path.name}: incomplete trailer or trailing data")
      if dense and row_count != last_edge:
        _invalid(f"{path.name}: dense stream records {row_count} != last_edge {last_edge}")
      if "last_edge" in trailer and trailer["last_edge"] != last_edge:
        _invalid(f"{path.name}: trailer last_edge {trailer['last_edge']} != {last_edge}")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"{path.name}: cannot read preserved RVV stream: {exc}") from exc
  return {"schema": expected_schema, "records": row_count, "complete": True}


def verify_preserved_rvv_streams(
  probe_dir: Path, *, last_edge: int, supply_run: str | None = None
) -> dict[str, dict[str, Any]]:
  """O(1)-memory check of the 3 preserved original RVV streams under probe_dir."""
  results: dict[str, dict[str, Any]] = {}
  for entry in _CONTRACT["preserved_original_rvv_streams"]:
    schema = str(entry["schema"])
    rel = str(entry["file"])
    fname = Path(rel).name
    dense = schema in ("cn_probe_rvv_service/v1", "cn_probe_rvv_supply/v1")
    results[fname] = _stream_preserved_rvv_file(
      probe_dir / fname, expected_schema=schema, last_edge=last_edge, dense=dense, supply_run=supply_run
    )
  return results


def _check_native_base_header(edges_path: Path, expected_run: str, base_request: dict[str, Any]) -> None:
  try:
    with edges_path.open("rb") as fp:
      header, _ = _line(fp, _CONTROL_LIMIT)
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read edges.jsonl: {exc}") from exc
  if header.get("schema") != _CONTRACT["native_base_header"]:
    raise CaptureError(
      "input_error", f"edges.jsonl schema {header.get('schema')!r} != {_CONTRACT['native_base_header']!r}"
    )
  bounds = obs_contract.CaptureSession(expected_run).negotiate(base_request)
  expected_hdr = {
    "schema": _CONTRACT["native_base_header"],
    "run_identity_digest": expected_run,
    "capture_request_digest": bounds["request_sha256"],
  }
  if header != expected_hdr:
    raise CaptureError("input_error", "edges.jsonl header does not match passive request/run")


def _load_retire_tuples(retire_path: Path) -> Counter[tuple[int, int, int]]:
  counts: Counter[tuple[int, int, int]] = Counter()
  with retire_path.open("rb") as fp:
    for raw in fp:
      line = raw.strip()
      if not line:
        continue
      rec = json.loads(line.decode("utf-8"))
      edge = int(rec.get("edge_ordinal", rec.get("edge", 0)))
      words = rec.get("words")
      if isinstance(words, list) and len(words) >= 3:
        ctx = int(words[0])
        op_seq = int(words[2])
      else:
        ctx = int(rec.get("ctx_slot", 0))
        op_seq = int(rec.get("op_seq", 0))
      counts[(edge, ctx, op_seq)] += 1
  return counts


def verify_v4_probe_bundle(
  passive_dir: Path,
  *,
  instances: int,
  last_edge: int,
  first_edge: int = 1,
  check_rvv: bool = True,
  supply_run: str | None = None,
  return_slot_by_owner: Mapping[tuple[int, int], str] | None = None,
  return_slot_elf: Mapping[str, tuple[bytes, int]] | None = None,
  return_owners: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
  require_return_falu: bool = False,
) -> dict[str, Any]:
  """Verify native cn_cu_edges/v1 preservation, all 5 §6 streams, retire parity, and RVV streams.

  When `return_slot_by_owner` and `return_slot_elf` are supplied, runs `UceReturnStreamVerifier`
  in the exact same single pass over `uce_issue`, `w4_payload`, `stall_and_am`, `retirements`,
  MULTI `edges.jsonl`, and `rvv_falu_uop.jsonl` (when present or required).
  """
  base_req_path = passive_dir / "request.json"
  probe_dir = passive_dir / "probe"
  probe_req_path = probe_dir / "request.json"
  if not base_req_path.is_file() or not probe_req_path.is_file():
    _invalid("missing passive/request.json or passive/probe/request.json")

  base_req = json.loads(base_req_path.read_bytes().decode("utf-8"))
  if set(base_req.keys()) != set(obs_contract.REQUIRED_REQUEST_FIELDS):
    raise CaptureError(
      "input_error", "passive/request.json must keep exact 5 cn_cu_capture_request/v1 fields"
    )
  run = str(base_req["run"])
  _check_native_base_header(passive_dir / "edges.jsonl", run, base_req)

  probe_req = json.loads(probe_req_path.read_bytes().decode("utf-8"))
  if (
    not isinstance(probe_req, dict)
    or probe_req.get("schema") != "cn_cu_v4_probe_request/v1"
    or probe_req.get("run") != run
    or not isinstance(probe_req.get("streams"), dict)
    or set(probe_req["streams"].keys()) != set(V4_PROBE_STREAMS)
  ):
    raise CaptureError("input_error", "invalid passive/probe/request.json schema or stream set")

  if (return_slot_by_owner is None) != (return_slot_elf is None):
    raise CaptureError("input_error", "return_slot_by_owner and return_slot_elf must be supplied together")

  ret_verifier: Any = None
  ret_owners: Mapping[tuple[int, int], Mapping[str, Any]] | None = None
  ret_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  ret_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  ret_expected_tk: dict[tuple[int, int], tuple[int, tuple[int, ...]]] = {}
  if return_slot_by_owner is not None and return_slot_elf is not None:
    from hardware.coral_nexus.verification.checkers.cu_v4_return_check import (
      _RETIRE_IDX,
      MultisetCommitment,
      UceReturnStreamVerifier,
      _parse_hex_u64,
      authenticate_uce_row_owner,
      build_owner_lookup,
      load_owners_from_manifest,
      stream_edges_for_return_verifier,
    )
    from pipeline_validator.cosim import abi as _abi

    if return_owners is None:
      ret_owners, man_sha = load_owners_from_manifest(passive_dir)
      if man_sha != run:
        raise CaptureError("input_error", f"passive/manifest.json sha256 {man_sha} != probe run {run}")
    else:
      ret_owners = return_owners
    if not ret_owners:
      raise CaptureError("INCOMPLETE", f"{passive_dir}: empty admitted owners for return verification")
    for pair in ret_owners:
      sl = return_slot_by_owner.get(pair)
      if sl is None:
        raise CaptureError("INCOMPLETE", f"{passive_dir}: unmapped slot for admitted owner {pair}")
      if sl not in return_slot_elf:
        raise CaptureError("input_error", f"{passive_dir}: missing ELF for slot {sl!r} (owner {pair})")
    ret_lo32, ret_lo16, ret_expected_tk = build_owner_lookup(ret_owners)
    ret_verifier = UceReturnStreamVerifier(
      instances=instances,
      owners=ret_owners,
      slot_by_owner=return_slot_by_owner,
      slot_elf=return_slot_elf,
      cancelled_owners=None,
    )

  summary: dict[str, Any] = {
    "run": run,
    "instances": instances,
    "last_edge": last_edge,
    "native_base_header": _CONTRACT["native_base_header"],
    "streams": {},
  }
  uce_retires: Counter[tuple[int, int, int]] = Counter()

  # Stream `uce_issue` first when single-pass return verification is enabled so dynamic vec_lsu,
  # E2 MAC tags, and drain counts are populated before observing peer streams (`w4_payload`,
  # `stall_and_am`, `edges.jsonl`).
  stream_order: tuple[str, ...] = (
    ("uce_issue", *(s for s in V4_PROBE_STREAMS if s != "uce_issue"))
    if ret_verifier is not None
    else V4_PROBE_STREAMS
  )

  for stream in stream_order:
    s_bounds = probe_req["streams"][stream]
    kind_counts: Counter[str] = Counter()
    total = 0
    for row in iter_v4_probe_stream(
      probe_dir / f"{stream}.jsonl",
      stream=stream,
      request_bounds=s_bounds,
      run=run,
      instances=instances,
      last_edge=last_edge,
    ):
      total += 1
      if stream == "w4_payload":
        kind_counts[str(row["path_kind"])] += 1
        if ret_verifier is not None and ret_owners is not None:
          row_owner = row["owner"]
          w_ctx = int(row_owner["ctx_slot"])
          w_gen = _parse_hex_u64(row_owner.get("ctx_generation"), "w4_payload.owner.ctx_generation")
          resolved = (w_ctx, w_gen) if (w_ctx, w_gen) in ret_owners else ret_lo16.get((w_ctx, w_gen))
          if resolved is None:
            raise CaptureError("FAIL", f"w4_payload: unowned record (ctx={w_ctx}, gen={w_gen})")
          ret_verifier.observe_w4_row(resolved, row)
      elif stream == "w1_budget":
        kind_counts[str(row["event_kind"])] += 1
      elif stream == "stall_and_am":
        kind_counts[str(row["source_delivery_kind"])] += 1
        if ret_verifier is not None:
          ret_verifier.observe_stall_row(row)
      elif stream == "uce_issue":
        kind_counts[str(row["stage"])] += 1
        if row["stage"] == "retire" and int(row["edge"]) >= first_edge:
          uce_retires[(int(row["edge"]), int(row["owner"]["ctx_slot"]), int(row["op_seq"]))] += 1
        if ret_verifier is not None and ret_owners is not None:
          u_ow, u_err = authenticate_uce_row_owner(
            row,
            owners=ret_owners,
            owners_lo32=ret_lo32,
            owners_lo16=ret_lo16,
            expected_tk=ret_expected_tk,
          )
          if u_err is not None:
            ret_verifier._err(u_err)
          if u_ow is not None:
            ret_verifier.observe_uce_row(row, u_ow)
      elif stream == "mfe_w6":
        kind_counts[str(row["event_kind"])] += 1
    summary["streams"][stream] = {"records": total, "kinds": dict(kind_counts)}
    if stream == "uce_issue" and ret_verifier is not None:
      ret_verifier.finalize_uce()
      if ret_verifier.first_error is not None:
        raise CaptureError("FAIL", ret_verifier.first_error)

  retire_path = passive_dir / "retirements.jsonl"
  if ret_verifier is not None:
    if retire_path.is_symlink():
      raise CaptureError("input_error", f"symlink forbidden for retirements stream: {retire_path}")
    if not retire_path.is_file():
      raise CaptureError("INCOMPLETE", f"missing required retirements.jsonl: {retire_path}")
    arch_retires: Counter[tuple[int, int, int]] = Counter()
    ret_commit = MultisetCommitment()
    try:
      with retire_path.open("rb") as fp:
        for raw in fp:
          line = raw.strip()
          if not line:
            continue
          rec = json.loads(line.decode("utf-8"))
          tile = int(rec.get("tile", -1))
          edge = int(rec.get("edge_ordinal", rec.get("edge", -1)))
          words = rec.get("words")
          if (
            tile != 0
            or edge < 0
            or type(words) is not list
            or len(words) != len(_abi.CN_RETIRE_WORD_NAMES)
            or any(type(w) is not int or not 0 <= w < (1 << 32) for w in words)
          ):
            raise CaptureError("FAIL", f"{retire_path}: invalid retirement words")
          ctx = words[_RETIRE_IDX["ctx_slot"]]
          gen32 = words[_RETIRE_IDX["ctx_generation"]]
          op_seq = words[_RETIRE_IDX["op_seq"]]
          pc = words[_RETIRE_IDX["pc"]]
          insn = words[_RETIRE_IDX["instruction"]]
          trap = words[_RETIRE_IDX["trap"]]
          owner = ret_lo32.get((ctx, gen32))
          if trap != 0 or owner is None:
            raise CaptureError(
              "FAIL",
              f"{retire_path}: unowned or trapping retirement (ctx={ctx}, gen32={gen32}, trap={trap})",
            )
          arch_retires[(edge, ctx, op_seq)] += 1
          ret_commit.add(owner, edge, ctx, gen32, op_seq, pc, insn)
    except CaptureError:
      raise
    except (OSError, KeyError, TypeError, ValueError) as exc:
      raise CaptureError("INCOMPLETE", f"unreadable retirements stream {retire_path}: {exc}") from exc
    if ret_commit.count == 0:
      raise CaptureError("INCOMPLETE", f"{retire_path}: empty retirements stream")
    if uce_retires != arch_retires:
      raise CaptureError(
        "FAIL",
        f"uce_issue retire events ({sum(uce_retires.values())}) != "
        f"retirements.jsonl ({sum(arch_retires.values())})",
      )
    if not ret_commit.matches(ret_verifier._uce_all_retire):
      raise CaptureError(
        "FAIL",
        f"{retire_path} ({ret_commit.count} records) diverges from uce_issue.jsonl retirements "
        f"({ret_verifier._uce_all_retire.count})",
      )
    summary["retire_parity_count"] = sum(arch_retires.values())

    if instances > 1:
      stream_edges_for_return_verifier(
        passive_dir / "edges.jsonl",
        ret_verifier,
        passive_run=run,
        instances=instances,
        owners_lo16=ret_lo16,
      )
    falu_path = probe_dir / "rvv_falu_uop.jsonl"
    if falu_path.is_symlink():
      raise CaptureError("input_error", f"symlink forbidden for rvv_falu_uop.jsonl: {falu_path}")
    if falu_path.is_file():
      ret_verifier.stream_rvv_falu_returns(falu_path, owners_lo16=ret_lo16)
    elif require_return_falu:
      raise CaptureError("INCOMPLETE", f"missing required rvv_falu_uop.jsonl: {falu_path}")

    summary["return_evidence"] = ret_verifier.finalize_cross_streams(
      require_w4=True,
      require_edges=(instances > 1),
      require_stall=True,
    )
  elif retire_path.is_file():
    arch_retires = _load_retire_tuples(retire_path)
    if uce_retires != arch_retires:
      raise CaptureError(
        "FAIL",
        f"uce_issue retire events ({sum(uce_retires.values())}) != "
        f"retirements.jsonl ({sum(arch_retires.values())})",
      )
    summary["retire_parity_count"] = sum(arch_retires.values())

  if check_rvv:
    summary["preserved_rvv"] = verify_preserved_rvv_streams(
      probe_dir, last_edge=last_edge, supply_run=supply_run
    )
  return summary


def check_normal_vs_passive_non_interference(normal_dir: Path, passive_dir: Path) -> dict[str, Any]:
  """Prove zero functional/timing perturbation between normal and passive runs."""
  if (normal_dir / "probe").exists():
    raise CaptureError("FAIL", "normal run unexpectedly created a probe directory")

  norm_man = json.loads((normal_dir / "manifest.json").read_bytes().decode("utf-8"))
  pass_man = json.loads((passive_dir / "manifest.json").read_bytes().decode("utf-8"))
  if norm_man.pop("mode", None) != "normal" or pass_man.pop("mode", None) != "passive":
    raise CaptureError("input_error", "normal/passive manifest mode mismatch")
  norm_man.pop("nonce", None)
  pass_man.pop("nonce", None)
  if norm_man != pass_man:
    raise CaptureError("FAIL", "normal and passive manifests differ beyond mode/nonce")

  norm_win = json.loads((normal_dir / "window.json").read_bytes().decode("utf-8"))
  pass_win = json.loads((passive_dir / "window.json").read_bytes().decode("utf-8"))
  for key in (
    "status",
    "group_end_cycle",
    "first_edge",
    "closed",
    "incomplete",
    "flags",
    "outputs",
    "admissions",
  ):
    if norm_win.get(key) != pass_win.get(key):
      raise CaptureError("FAIL", f"normal vs passive window.{key} diverged")

  for out_name in norm_win.get("outputs", {}):
    nb = (normal_dir / f"{out_name}.bin").read_bytes()
    pb = (passive_dir / f"{out_name}.bin").read_bytes()
    if nb != pb:
      raise CaptureError("FAIL", f"normal vs passive output {out_name}.bin bytes diverged")

  n_ret = (normal_dir / "retirements.jsonl").read_bytes()
  p_ret = (passive_dir / "retirements.jsonl").read_bytes()
  if n_ret != p_ret:
    raise CaptureError("FAIL", "normal vs passive retirements.jsonl bytes diverged")

  n_svc = json.loads((normal_dir / "services.json").read_bytes().decode("utf-8"))
  p_svc = json.loads((passive_dir / "services.json").read_bytes().decode("utf-8"))
  if n_svc.get("posedge_count") != p_svc.get("posedge_count"):
    raise CaptureError("FAIL", "normal vs passive posedge_count diverged")

  return {
    "non_interference": True,
    "posedge_count": n_svc.get("posedge_count"),
    "group_end_cycle": norm_win.get("group_end_cycle"),
    "retire_bytes": len(n_ret),
    "outputs_checked": sorted(norm_win.get("outputs", {}).keys()),
  }


def check_at06_rvv_matrix_overlap(
  probe_dir: Path,
  *,
  expected_owner_ctx: int,
  flags_by_ctx: dict[int, int] | None = None,
  expected_flags_by_ctx: dict[int, int] | None = None,
  expect_overlap: bool = True,
) -> dict[str, Any]:
  """AT-06 checker: verify same-owner active RVV FALU uops overlap effective matrix MACs.

  Rejects cross-context-only overlap, serial post-op, zero-mask/cancelled PE accepts, and flag crosstalk.
  """
  if expected_flags_by_ctx is not None:
    if flags_by_ctx is None or dict(flags_by_ctx) != dict(expected_flags_by_ctx):
      raise CaptureError(
        "FAIL",
        f"AT-06 flag crosstalk or mismatch: observed={flags_by_ctx!r} expected={expected_flags_by_ctx!r}",
      )

  uop_path = probe_dir / "rvv_falu_uop.jsonl"
  stall_path = probe_dir / "stall_and_am.jsonl"
  if not uop_path.is_file() or not stall_path.is_file():
    _invalid("AT-06 requires both probe/rvv_falu_uop.jsonl and probe/stall_and_am.jsonl")

  # 1. Stream rvv_falu_uop.jsonl into strictly 1-to-1 paired active [issue, return] intervals (R15).
  # Pair on full uop identity (ctx_slot, ctx_generation, op_seq, rob_entry, uop_idx, uop_type) matching
  # rvv_at06_check.py:307-368: reject orphan returns, duplicate issues/returns, unreturned issues,
  # metadata/causal-edge mismatches, and exclude zero active_byte_mask uops from positive evidence.
  issue_by_key: dict[tuple[int, int, int, int, int, int], dict[str, int]] = {}
  matched_issue_keys: set[tuple[int, int, int, int, int, int]] = set()
  intervals_by_owner: dict[tuple[int, int], list[tuple[int, int]]] = {}
  issue_edges_by_owner: dict[tuple[int, int], set[int]] = {}
  zero_active_mask_uops = 0
  uop_complete = False
  with uop_path.open("rb") as fp:
    hdr, _ = _line(fp, _CONTROL_LIMIT)
    if hdr.get("schema") != "cn_probe_rvv_falu_uop/v1":
      raise CaptureError("input_error", "unexpected rvv_falu_uop.jsonl schema")
    while True:
      row, _ = _line(fp, 65536)
      ev = row.get("event")
      if ev == "end":
        if row.get("complete") is not True:
          _invalid("rvv_falu_uop.jsonl is incomplete")
        uop_complete = True
        break
      ctx = int(row["ctx_slot"])
      gen = int(row["ctx_generation"])
      gen16 = gen & 0xFFFF
      op_seq = int(row["op_seq"])
      rob = int(row["rob_entry"])
      uop_idx = int(row["uop_idx"])
      uop_type = int(row["uop_type"])
      unit = int(row["unit"])
      last_uop = int(row["last_uop"])
      sew = int(row["sew"])
      edge = int(row["edge"])
      abm = int(row["active_byte_mask"])
      key = (ctx, gen, op_seq, rob, uop_idx, uop_type)
      if ev == "issue":
        if key in issue_by_key:
          raise CaptureError("FAIL", f"AT-06: duplicate FALU issue uop identity {key} at edge {edge}")
        issue_by_key[key] = {
          "edge": edge,
          "unit": unit,
          "last_uop": last_uop,
          "sew": sew,
          "active_byte_mask": abm,
        }
      elif ev == "return":
        iss = issue_by_key.get(key)
        if iss is None or key in matched_issue_keys:
          raise CaptureError(
            "FAIL", f"AT-06: orphan or duplicate FALU return uop identity {key} at edge {edge}"
          )
        if (
          iss["unit"] != unit
          or iss["last_uop"] != last_uop
          or iss["sew"] != sew
          or iss["active_byte_mask"] != abm
          or not (iss["edge"] < edge)
        ):
          raise CaptureError("FAIL", f"AT-06: FALU issue/return metadata or causal edge mismatch for {key}")
        matched_issue_keys.add(key)
        if abm <= 0:
          zero_active_mask_uops += 1
          continue
        intervals_by_owner.setdefault((ctx, gen16), []).append((iss["edge"], edge))
        issue_edges_by_owner.setdefault((ctx, gen16), set()).add(iss["edge"])
  if not uop_complete:
    _invalid("rvv_falu_uop.jsonl missing complete trailer")
  if len(matched_issue_keys) != len(issue_by_key):
    raise CaptureError(
      "FAIL", f"AT-06: unreturned FALU issue uops ({len(issue_by_key) - len(matched_issue_keys)})"
    )

  # 2. Stream stall_and_am.jsonl and classify effective MAC edges.
  same_owner_overlaps: list[dict[str, Any]] = []
  cross_owner_overlaps: list[dict[str, Any]] = []
  by_owner_records: dict[str, int] = {}
  by_owner_edges: dict[str, set[int]] = {}
  by_owner_issue_same_edges: dict[str, set[int]] = {}
  effective_mac_edges = 0
  diag_zero_or_cancel = 0
  stall_complete = False
  with stall_path.open("rb") as fp:
    hdr, _ = _line(fp, _CONTROL_LIMIT)
    if hdr.get("schema") != _CONTRACT["streams"]["stall_and_am"]["schema"]:
      raise CaptureError("input_error", "unexpected stall_and_am.jsonl schema")
    while True:
      row, _ = _line(fp, 65536)
      if "complete" in row or "overflow" in row:
        if row.get("complete") is not True or row.get("overflow") is not False:
          _invalid("stall_and_am.jsonl is incomplete or overflowed")
        stall_complete = True
        break
      kind = row.get("source_delivery_kind")
      if kind == "diag_zero_or_cancel" or row.get("diag_zero_or_cancel") == 1:
        diag_zero_or_cancel += 1
        continue
      eff = row.get("effective_work", 0)
      if (
        kind not in ("preload_mac", "vrf_mac")
        or not _is_int(eff)
        or eff <= 0
        or int(str(row.get("active_mask", "0x0")), 16) == 0
      ):
        continue
      effective_mac_edges += 1
      owner = row.get("owner")
      if not isinstance(owner, dict):
        continue
      m_ctx = int(owner["ctx_slot"])
      m_gen16 = int(str(owner["ctx_generation"]), 16) & 0xFFFF
      m_edge = int(row["edge"])
      same_intervals = intervals_by_owner.get((m_ctx, m_gen16), ())
      if any(s <= m_edge <= e for s, e in same_intervals):
        okey = f"ctx{m_ctx}_gen{m_gen16}"
        by_owner_records[okey] = by_owner_records.get(okey, 0) + 1
        by_owner_edges.setdefault(okey, set()).add(m_edge)
        if m_edge in issue_edges_by_owner.get((m_ctx, m_gen16), set()):
          by_owner_issue_same_edges.setdefault(okey, set()).add(m_edge)
        if m_ctx == expected_owner_ctx:
          same_owner_overlaps.append(
            {
              "edge": m_edge,
              "ctx_slot": m_ctx,
              "ctx_generation_16": m_gen16,
              "instance": row["instance"],
              "effective_work": eff,
              "source_delivery_kind": kind,
            }
          )
      else:
        for (o_ctx, _o_gen), ivs in intervals_by_owner.items():
          if o_ctx != m_ctx and any(s <= m_edge <= e for s, e in ivs):
            cross_owner_overlaps.append({"edge": m_edge, "mac_ctx": m_ctx, "rvv_ctx": o_ctx})
            break
  if not stall_complete:
    _invalid("stall_and_am.jsonl missing complete trailer")

  if expect_overlap and not same_owner_overlaps:
    raise CaptureError(
      "FAIL",
      f"AT-06: zero same-owner RVV/matrix overlaps for ctx {expected_owner_ctx} "
      f"(effective_macs={effective_mac_edges}, cross_owner={len(cross_owner_overlaps)}, "
      f"diag_zero_or_cancel={diag_zero_or_cancel})",
    )
  if not expect_overlap and same_owner_overlaps:
    raise CaptureError(
      "FAIL", f"AT-06 negative control unexpectedly observed {len(same_owner_overlaps)} same-owner overlaps"
    )

  same_distinct_edges = sorted({int(x["edge"]) for x in same_owner_overlaps})
  cross_distinct_edges = sorted({int(x["edge"]) for x in cross_owner_overlaps})
  per_owner_summary = {
    okey: {
      "pe_records": by_owner_records[okey],
      "distinct_dut_edges": len(by_owner_edges.get(okey, set())),
      "issue_same_edge_count": len(by_owner_issue_same_edges.get(okey, set())),
    }
    for okey in sorted(by_owner_records)
  }
  return {
    "expected_owner_ctx": expected_owner_ctx,
    "expect_overlap": expect_overlap,
    "same_owner_overlap_count": len(same_owner_overlaps),
    "same_owner_distinct_edges": len(same_distinct_edges),
    "cross_owner_overlap_count": len(cross_owner_overlaps),
    "cross_owner_distinct_edges": len(cross_distinct_edges),
    "by_owner": per_owner_summary,
    "effective_mac_count": effective_mac_edges,
    "diag_zero_or_cancel_count": diag_zero_or_cancel,
    "zero_active_mask_uops": zero_active_mask_uops,
    "sample_overlap": same_owner_overlaps[0] if same_owner_overlaps else None,
  }
