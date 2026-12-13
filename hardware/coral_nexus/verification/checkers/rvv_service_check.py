"""T011 Phase A: offline reader and bottleneck-attribution grader for cn_probe_rvv_service/v1."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

STREAM_SCHEMA = "cn_probe_rvv_service/v1"
_HEADER_KEYS = frozenset(("schema", "tile", "dp_lanes", "rs_lanes"))
_ROW_KEYS = frozenset(("edge", "o", "g", "e", "v", "t", "r", "p", "q", "u", "a"))
_TRAILER_KEYS = frozenset(("event", "records", "complete"))
_MAX_LANES = 16
_LINE_LIMIT = 4096


def _invalid(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  record = dict(pairs)
  if len(record) != len(pairs):
    _invalid("duplicate JSON key")
  return record


def _read_line(stream: BinaryIO) -> dict[str, Any] | None:
  raw = stream.readline(_LINE_LIMIT + 2)
  if not raw:
    return None
  if not raw.endswith(b"\n") or raw.endswith(b"\r\n") or len(raw) - 1 > _LINE_LIMIT:
    _invalid("truncated, CRLF, or oversized JSONL record")
  try:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
  except CaptureError:
    raise
  except (ValueError, RecursionError) as exc:
    raise CaptureError("INCOMPLETE", "malformed UTF-8 JSONL record") from exc
  if not isinstance(obj, dict):
    _invalid("JSONL record is not an object")
  return obj


def _uint(record: dict[str, Any], key: str, bits: int) -> int:
  value = record.get(key)
  if type(value) is not int or value < 0:
    _invalid(f"non-integer or negative {key}")
  if value >= (1 << bits):
    _invalid(f"{key} exceeds {bits}-bit width")
  return value


def _nibble_list(record: dict[str, Any], key: str, lanes: int) -> list[int]:
  items = record.get(key)
  if type(items) is not list or len(items) != lanes:
    _invalid(f"{key} length does not match rs_lanes ({lanes})")
  out: list[int] = []
  for idx, val in enumerate(items):
    if type(val) is not int or val < 0:
      _invalid(f"non-integer or negative {key}[{idx}]")
    if val >= 16:
      _invalid(f"{key}[{idx}] exceeds 4-bit width")
    out.append(val)
  return out


def _has_bipartite_match(popped: list[int], issued: list[int], t: list[int], r: list[int]) -> bool:
  """Bounded polynomial augmenting-path matching from popped RS lanes to issued units."""
  match = [-1] * len(issued)

  def _augment(lane: int, seen: list[bool]) -> bool:
    for idx, unit in enumerate(issued):
      if not seen[idx] and (t[lane] & r[unit]):
        seen[idx] = True
        if match[idx] == -1 or _augment(match[idx], seen):
          match[idx] = lane
          return True
    return False

  return all(_augment(lane, [False] * len(issued)) for lane in popped)


def read_service(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Read and strictly validate a cn_probe_rvv_service/v1 JSONL stream."""
  try:
    with path.open("rb") as stream:
      header = _read_line(stream)
      if header is None:
        _invalid("empty stream: missing header")
      unknown_hdr = set(header) - _HEADER_KEYS
      if unknown_hdr:
        _invalid(f"unknown header key(s): {sorted(unknown_hdr)}")
      if set(header) != _HEADER_KEYS:
        _invalid(f"missing header key(s): {sorted(_HEADER_KEYS - set(header))}")
      if header["schema"] != STREAM_SCHEMA:
        _invalid(f"wrong schema: {header['schema']!r}")
      for key in ("tile", "dp_lanes", "rs_lanes"):
        val = header[key]
        if type(val) is not int or val < 0:
          _invalid(f"non-integer or negative header {key}")
      dp_lanes: int = header["dp_lanes"]
      rs_lanes: int = header["rs_lanes"]
      if not 1 <= dp_lanes <= _MAX_LANES or not 1 <= rs_lanes <= _MAX_LANES:
        _invalid(f"dp_lanes and rs_lanes must be in 1..{_MAX_LANES}")

      rows: list[dict[str, Any]] = []
      trailer: dict[str, Any] | None = None
      expected_edge = 1

      while True:
        obj = _read_line(stream)
        if obj is None:
          break
        if trailer is not None:
          _invalid("row after trailer")
        if "event" in obj or "complete" in obj or "records" in obj:
          unknown_tr = set(obj) - _TRAILER_KEYS
          if unknown_tr:
            _invalid(f"unknown trailer key(s): {sorted(unknown_tr)}")
          if set(obj) != _TRAILER_KEYS:
            _invalid(f"missing trailer key(s): {sorted(_TRAILER_KEYS - set(obj))}")
          if obj["event"] != "end":
            _invalid(f"unexpected trailer event: {obj['event']!r}")
          if obj["complete"] is not True:
            _invalid("trailer complete is not true")
          if type(obj["records"]) is not int or obj["records"] < 0:
            _invalid("non-integer or negative trailer records")
          trailer = obj
          continue

        unknown_row = set(obj) - _ROW_KEYS
        if unknown_row:
          _invalid(f"unknown row key(s): {sorted(unknown_row)}")
        if set(obj) != _ROW_KEYS:
          _invalid(f"missing row key(s): {sorted(_ROW_KEYS - set(obj))}")

        edge = obj["edge"]
        if type(edge) is not int or edge < 0:
          _invalid("non-integer or negative edge")
        if edge != expected_edge:
          _invalid(f"non-contiguous edge: expected {expected_edge}, got {edge}")
        expected_edge += 1

        o = _uint(obj, "o", dp_lanes)
        g = _uint(obj, "g", 3 * dp_lanes)
        for lane in range(dp_lanes):
          if (g >> (3 * lane + 2)) & 1:
            if not ((o >> lane) & 1) or not ((g >> (3 * lane)) & 1) or not ((g >> (3 * lane + 1)) & 1):
              _invalid(f"g push on lane {lane} at edge {edge} without o, ROB-ready, and RS-ready")
        _uint(obj, "e", 1)
        v = _uint(obj, "v", rs_lanes)
        t = _nibble_list(obj, "t", rs_lanes)
        r = _nibble_list(obj, "r", rs_lanes)
        p = _uint(obj, "p", rs_lanes)
        q = _uint(obj, "q", rs_lanes)
        _uint(obj, "u", 2 * rs_lanes)
        _uint(obj, "a", rs_lanes)

        if p & ~v:
          _invalid(f"inconsistent pop mask p={p:#x} with valid mask v={v:#x} at edge {edge}")
        # A popped lane may fall over to the other unit, so its type only has to
        # be ready on one of them.
        ready = r[0]
        for unit in r[1:]:
          ready |= unit
        for lane in range(rs_lanes):
          if (p >> lane) & 1 and (t[lane] & ready) == 0:
            _invalid(f"pop of RS lane {lane} at edge {edge} with type {t[lane]:#x} ready on no unit")
        # Every popped RS lane must map to a distinct issued unit in q that is ready for its type.
        popped = [lane for lane in range(rs_lanes) if (p >> lane) & 1]
        issued = [unit for unit in range(rs_lanes) if (q >> unit) & 1]
        if len(issued) != len(popped):
          _invalid(f"issued units q={q:#x} differ in count from popped RS lanes p={p:#x} at edge {edge}")
        if popped and not _has_bipartite_match(popped, issued, t, r):
          _invalid(
            f"no compatible assignment from popped RS lanes p={p:#x} "
            f"to issued units q={q:#x} at edge {edge}"
          )
        rows.append(obj)

      if trailer is None:
        _invalid("missing trailer")
      if trailer["records"] != len(rows):
        _invalid(f"trailer records {trailer['records']} != row count {len(rows)}")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read stream: {exc}") from exc

  return header, rows


def _any_unit_result_valid(row: dict[str, Any], rs_lanes: int) -> bool:
  u: int = row["u"]
  return any((u >> (2 * unit)) & 1 for unit in range(rs_lanes))


def attribute(rows: list[dict[str, Any]], header: dict[str, Any]) -> dict[str, Any]:
  """Compute windowed attribution counts/ratios over [first o!=0 .. last u valid],
  with full-trace uop conservation and full-trace return grants/transfers."""
  dp_lanes: int = header["dp_lanes"]
  rs_lanes: int = header["rs_lanes"]

  first_idx: int | None = None
  last_idx: int | None = None
  for idx, row in enumerate(rows):
    if first_idx is None and row["o"] != 0:
      first_idx = idx
    if _any_unit_result_valid(row, rs_lanes):
      last_idx = idx

  if first_idx is None or last_idx is None or first_idx > last_idx:
    _invalid("empty attribution window")

  window_edges = last_idx - first_idx + 1
  first_edge: int = rows[first_idx]["edge"]
  last_edge: int = rows[last_idx]["edge"]

  offers = 0
  fires = 0
  offer_cycles = 0
  rob_wait_cycles = 0
  rs_wait_cycles = 0
  issue_histogram = [0] * (rs_lanes + 1)
  rob_not_ready_cycles = 0
  rs_le_one_cycles = 0

  pops = [0] * rs_lanes
  head_wait_cycles = 0
  tail_ready_cycles = 0
  rs_empty_cycles = 0
  issue_cycles = 0

  valid_cycles = [0] * rs_lanes
  blocked_cycles = [0] * rs_lanes
  units_idle_with_work = 0

  # Full-trace uop conservation ledger (cold, cleanly drained trace).
  total_fires = 0
  total_issues = 0
  total_unit_issues = [0] * rs_lanes
  total_transfers = [0] * rs_lanes
  total_grants = [0] * rs_lanes
  last_grant_edge: int | None = None
  blocked_pending = [False] * rs_lanes

  for idx, row in enumerate(rows):
    edge: int = row["edge"]
    o: int = row["o"]
    g: int = row["g"]
    v: int = row["v"]
    t: list[int] = row["t"]
    r: list[int] = row["r"]
    p: int = row["p"]
    q: int = row["q"]
    u: int = row["u"]
    a: int = row["a"]

    edge_fires = 0
    for lane in range(dp_lanes):
      if (g >> (3 * lane + 2)) & 1:
        edge_fires += 1
    total_fires += edge_fires
    total_issues += q.bit_count()
    if total_issues > total_fires:
      _invalid(f"issue q count ({total_issues}) exceeds dispatch fires ({total_fires}) at edge {edge}")

    in_window = first_idx <= idx <= last_idx
    for unit in range(rs_lanes):
      issued_unit = (q >> unit) & 1
      if issued_unit:
        total_unit_issues[unit] += 1
      res_vld = (u >> (2 * unit)) & 1
      res_rdy = (u >> (2 * unit + 1)) & 1
      if res_vld:
        if total_unit_issues[unit] <= total_transfers[unit]:
          _invalid(f"return valid u without outstanding issue q on unit {unit} at edge {edge}")
        if res_rdy:
          total_transfers[unit] += 1
          blocked_pending[unit] = False
        else:
          blocked_pending[unit] = True
      if (a >> unit) & 1:
        total_grants[unit] += 1
        last_grant_edge = edge
      if total_grants[unit] > total_transfers[unit]:
        _invalid(
          f"return grant a count ({total_grants[unit]}) exceeds return transfer u count "
          f"({total_transfers[unit]}) on unit {unit} at edge {edge}"
        )
      if in_window:
        if issued_unit:
          pops[unit] += 1
        if res_vld:
          valid_cycles[unit] += 1
          if not res_rdy:
            blocked_cycles[unit] += 1

    if not in_window:
      continue

    if o != 0:
      offer_cycles += 1
      offers += o.bit_count()
      rob_wait = False
      rs_wait = False
      for lane in range(dp_lanes):
        if (o >> lane) & 1:
          if not ((g >> (3 * lane)) & 1):
            rob_wait = True
          if not ((g >> (3 * lane + 1)) & 1):
            rs_wait = True
      if rob_wait:
        rob_wait_cycles += 1
      if rs_wait:
        rs_wait_cycles += 1
    if not (g & 1):
      rob_not_ready_cycles += 1
    if row["e"]:
      rs_le_one_cycles += 1
    issue_histogram[q.bit_count()] += 1
    fires += edge_fires

    if v == 0:
      rs_empty_cycles += 1
    if q != 0:
      issue_cycles += 1
    elif v != 0:
      units_idle_with_work += 1

    if (v & 1) and not (p & 1):
      head_wait_cycles += 1
      if rs_lanes > 1 and (v & 2):
        head_ready = any(t[0] & r[unit] for unit in range(rs_lanes))
        tail_ready = any(t[1] & r[unit] for unit in range(rs_lanes))
        if not head_ready and tail_ready:
          tail_ready_cycles += 1

  if total_fires == 0:
    _invalid("zero dispatch fires at end of trace")
  if total_issues != total_fires:
    _invalid(f"unmatched dispatch fires ({total_fires}) vs issue q ({total_issues}) at end")
  for unit in range(rs_lanes):
    if total_transfers[unit] != total_unit_issues[unit]:
      _invalid(
        f"unmatched issue q ({total_unit_issues[unit]}) vs return transfer u "
        f"({total_transfers[unit]}) on unit {unit} at end"
      )
    if total_grants[unit] != total_transfers[unit]:
      _invalid(
        f"unmatched return transfer u ({total_transfers[unit]}) vs grant a "
        f"({total_grants[unit]}) on unit {unit} at end"
      )
    if blocked_pending[unit]:
      _invalid(f"unresolved blocked return valid u on unit {unit} at end")

  return {
    "schema": STREAM_SCHEMA,
    "tile": header["tile"],
    "dp_lanes": dp_lanes,
    "rs_lanes": rs_lanes,
    "first_edge": first_edge,
    "last_edge": last_edge,
    "window_edges": window_edges,
    "dispatch": {
      "offers": offers,
      "fires": fires,
      "offer_cycles": offer_cycles,
      "rob_wait_cycles": rob_wait_cycles,
      "rs_wait_cycles": rs_wait_cycles,
      "rob_not_ready_cycles": rob_not_ready_cycles,
    },
    "issue": {
      "pops": pops,
      "head_wait_cycles": head_wait_cycles,
      "tail_ready_cycles": tail_ready_cycles,
      "rs_empty_cycles": rs_empty_cycles,
      "issue_cycles": issue_cycles,
      "issue_histogram": issue_histogram,
      "rs_le_one_cycles": rs_le_one_cycles,
    },
    "return": {
      "valid_cycles": valid_cycles,
      "blocked_cycles": blocked_cycles,
      "transfers": total_transfers,
      "grants": total_grants,
      "last_grant_edge": last_grant_edge,
      "units_idle_with_work": units_idle_with_work,
    },
    "ratios": {
      "issue_cycle_ratio": issue_cycles / window_edges,
      "rs_empty_ratio": rs_empty_cycles / window_edges,
      "head_wait_ratio": head_wait_cycles / window_edges,
      "tail_ready_of_head_wait_ratio": (tail_ready_cycles / head_wait_cycles) if head_wait_cycles else 0.0,
      "units_idle_with_work_ratio": units_idle_with_work / window_edges,
      # Conditioned on work being present, so short bursts between loads do not
      # read as an assignment or return loss.
      "work_cycles": window_edges - rs_empty_cycles,
      "dispatch_accept_ratio": (fires / offers) if offers else 0.0,
      "issue_when_work_ratio": (issue_cycles / (window_edges - rs_empty_cycles))
      if window_edges != rs_empty_cycles
      else 0.0,
      "head_wait_when_work_ratio": (head_wait_cycles / (window_edges - rs_empty_cycles))
      if window_edges != rs_empty_cycles
      else 0.0,
      "return_blocked_ratio": (sum(blocked_cycles) / sum(valid_cycles)) if sum(valid_cycles) else 0.0,
      "unit_busy_ratio": sum(valid_cycles) / (rs_lanes * window_edges),
    },
  }


def summarize(path: Path) -> dict[str, Any]:
  """Header plus attribution of one stream; any framing fault raises CaptureError."""
  header, rows = read_service(path)
  return {"records": len(rows), **attribute(rows, header)}


if __name__ == "__main__":
  import argparse

  cli = argparse.ArgumentParser(
    description="Attribute RVV FALU service of a cn_probe_rvv_service/v1 stream."
  )
  cli.add_argument("stream", type=Path)
  print(json.dumps(summarize(cli.parse_args().stream), indent=2, sort_keys=True))
