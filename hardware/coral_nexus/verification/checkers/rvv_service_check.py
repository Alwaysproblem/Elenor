"""T011 Phase A: offline reader and bottleneck-attribution grader for cn_probe_rvv_service/v1."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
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


def _validate_lanes(header: dict[str, Any]) -> tuple[int, int]:
  if header.get("schema") != STREAM_SCHEMA:
    _invalid(f"wrong schema: {header.get('schema')!r}")
  for key in ("tile", "dp_lanes", "rs_lanes"):
    if key not in header:
      _invalid(f"missing header key: {key}")
    val = header[key]
    if type(val) is not int or val < 0:
      _invalid(f"non-integer or negative header {key}")
  dp_lanes: int = header["dp_lanes"]
  rs_lanes: int = header["rs_lanes"]
  if not 1 <= dp_lanes <= _MAX_LANES or not 1 <= rs_lanes <= _MAX_LANES:
    _invalid(f"dp_lanes and rs_lanes must be in 1..{_MAX_LANES}")
  return dp_lanes, rs_lanes


def _validate_dispatch_pushes(o: int, g: int, dp_lanes: int, edge: int) -> None:
  for lane in range(dp_lanes):
    if (g >> (3 * lane + 2)) & 1:
      if not ((o >> lane) & 1) or not ((g >> (3 * lane)) & 1) or not ((g >> (3 * lane + 1)) & 1):
        _invalid(f"g push on lane {lane} at edge {edge} without o, ROB-ready, and RS-ready")


class _HandshakeLedger:
  """Single-definition per-lane/unit handshake accumulator for selected edges."""

  def __init__(self, dp_lanes: int, rs_lanes: int) -> None:
    self.dp_lanes = dp_lanes
    self.rs_lanes = rs_lanes
    self.valid_mask = sum(1 << (2 * k) for k in range(rs_lanes))
    self.edges = 0
    self.dispatch_stall_edges = 0
    self.rob_wait_edges = 0
    self.rs_wait_edges = 0
    self.head_wait_edges = 0
    self.return_blocked_edges = 0
    self.offer_lanes = [0] * dp_lanes
    self.push_lanes = [0] * dp_lanes
    self.rs_pops = [0] * rs_lanes
    self.unit_issues = [0] * rs_lanes
    self.unit_transfers = [0] * rs_lanes
    self.unit_grants = [0] * rs_lanes
    self.unit_blocked = [0] * rs_lanes
    self.issue_histogram = [0] * (rs_lanes + 1)

  def observe(self, o: int, g: int, v: int, p: int, q: int, u: int, a: int) -> None:
    self.edges += 1
    self.issue_histogram[q.bit_count()] += 1
    if o != 0:
      dispatch_stall = False
      rob_wait = False
      rs_wait = False
      for lane in range(self.dp_lanes):
        if (o >> lane) & 1:
          self.offer_lanes[lane] += 1
          if (g >> (3 * lane + 2)) & 1:
            self.push_lanes[lane] += 1
          else:
            dispatch_stall = True
          if not ((g >> (3 * lane)) & 1):
            rob_wait = True
          if not ((g >> (3 * lane + 1)) & 1):
            rs_wait = True
      self.dispatch_stall_edges += dispatch_stall
      self.rob_wait_edges += rob_wait
      self.rs_wait_edges += rs_wait

    if (v & 1) and not (p & 1):
      self.head_wait_edges += 1

    # Ready alone is not a result. Most edges carry no uop or result-FIFO traffic.
    if not (p or q or a or u & self.valid_mask):
      return
    return_blocked = False
    for unit in range(self.rs_lanes):
      if (p >> unit) & 1:
        self.rs_pops[unit] += 1
      if (q >> unit) & 1:
        self.unit_issues[unit] += 1
      res_vld = (u >> (2 * unit)) & 1
      res_rdy = (u >> (2 * unit + 1)) & 1
      if res_vld:
        if res_rdy:
          self.unit_transfers[unit] += 1
        else:
          self.unit_blocked[unit] += 1
          return_blocked = True
      if (a >> unit) & 1:
        self.unit_grants[unit] += 1
    if return_blocked:
      self.return_blocked_edges += 1

  def as_dict(self) -> dict[str, Any]:
    return {
      "edges": self.edges,
      "dispatch_stall_edges": self.dispatch_stall_edges,
      "rob_wait_edges": self.rob_wait_edges,
      "rs_wait_edges": self.rs_wait_edges,
      "head_wait_edges": self.head_wait_edges,
      "return_blocked_edges": self.return_blocked_edges,
      "offer_lanes": self.offer_lanes,
      "push_lanes": self.push_lanes,
      "rs_pops": self.rs_pops,
      "unit_issues": self.unit_issues,
      "unit_transfers": self.unit_transfers,
      "unit_grants": self.unit_grants,
      "unit_blocked": self.unit_blocked,
      "issue_histogram": self.issue_histogram,
    }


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


def _iter_service(path: Path) -> Iterator[dict[str, Any]]:
  """Yield header and validated dense rows. Exhaust the iterator to check the trailer."""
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
      dp_lanes, rs_lanes = _validate_lanes(header)

      yield header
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
        _validate_dispatch_pushes(o, g, dp_lanes, edge)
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
        yield obj

      if trailer is None:
        _invalid("missing trailer")
      if trailer["records"] != expected_edge - 1:
        _invalid(f"trailer records {trailer['records']} != row count {expected_edge - 1}")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read stream: {exc}") from exc


def read_service(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Read and strictly validate a cn_probe_rvv_service/v1 JSONL stream."""
  rows = _iter_service(path)
  return next(rows), list(rows)


def handshake_counts(rows: Iterable[dict[str, Any]], header: dict[str, Any]) -> dict[str, Any]:
  """Count ordered subsets of read_service rows. A clipped interval need not drain."""
  dp_lanes, rs_lanes = _validate_lanes(header)
  ledger = _HandshakeLedger(dp_lanes, rs_lanes)
  prev_edge = 0
  for row in rows:
    try:
      edge = row["edge"]
      if edge <= prev_edge:
        _invalid(f"non-monotonic or duplicate edge: {edge} after {prev_edge}")
      prev_edge = edge
      ledger.observe(row["o"], row["g"], row["v"], row["p"], row["q"], row["u"], row["a"])
    except KeyError as exc:
      _invalid(f"missing handshake field: {exc}")
  return ledger.as_dict()


def attribute(rows: list[dict[str, Any]], header: dict[str, Any]) -> dict[str, Any]:
  """Compute windowed attribution counts/ratios over [first o!=0 .. last u valid],
  with full-trace uop conservation and full-trace return grants/transfers."""
  dp_lanes, rs_lanes = _validate_lanes(header)
  total = _HandshakeLedger(dp_lanes, rs_lanes)

  first_idx: int | None = None
  last_idx: int | None = None
  for idx, row in enumerate(rows):
    if first_idx is None and row["o"]:
      first_idx = idx
    if row["u"] & total.valid_mask:
      last_idx = idx

  if first_idx is None or last_idx is None or first_idx > last_idx:
    _invalid("empty attribution window")

  window_edges = last_idx - first_idx + 1
  first_edge = rows[first_idx]["edge"]
  last_edge = rows[last_idx]["edge"]

  offer_cycles = 0
  rob_not_ready_cycles = 0
  rs_le_one_cycles = 0
  tail_ready_cycles = 0
  rs_empty_cycles = 0
  issue_cycles = 0
  units_idle_with_work = 0

  # Full-trace uop conservation ledger (cold, cleanly drained trace) and windowed handshake ledger.
  win = _HandshakeLedger(dp_lanes, rs_lanes)
  last_grant_edge: int | None = None
  blocked_pending = [False] * rs_lanes

  for idx, row in enumerate(rows):
    edge = row["edge"]
    o, g, v, p, q, u, a = row["o"], row["g"], row["v"], row["p"], row["q"], row["u"], row["a"]
    total.observe(o, g, v, p, q, u, a)

    if q and sum(total.unit_issues) > sum(total.push_lanes):
      _invalid(f"issue q count exceeds dispatch fires at edge {edge}")

    if a:
      last_grant_edge = edge
    if a or (u & total.valid_mask):
      for unit in range(rs_lanes):
        result = (u >> (2 * unit)) & 3
        if result & 1:
          # The transfer, if any, is already in this edge's ledger.
          prior_transfers = total.unit_transfers[unit] - (result == 3)
          if total.unit_issues[unit] <= prior_transfers:
            _invalid(f"return valid u without outstanding issue q on unit {unit} at edge {edge}")
          blocked_pending[unit] = result == 1
        if total.unit_grants[unit] > total.unit_transfers[unit]:
          _invalid(
            f"return grant a count ({total.unit_grants[unit]}) exceeds return transfer u count "
            f"({total.unit_transfers[unit]}) on unit {unit} at edge {edge}"
          )

    if not (first_idx <= idx <= last_idx):
      continue

    win.observe(o, g, v, p, q, u, a)
    if o != 0:
      offer_cycles += 1
    # v1 legacy statistic: lane 0 readiness, even on edges without an offer.
    if not (g & 1):
      rob_not_ready_cycles += 1
    if row["e"]:
      rs_le_one_cycles += 1

    if v == 0:
      rs_empty_cycles += 1
    if q != 0:
      issue_cycles += 1
    elif v != 0:
      units_idle_with_work += 1

    if (v & 1) and not (p & 1) and rs_lanes > 1 and (v & 2):
      t, r = row["t"], row["r"]
      head_ready = any(t[0] & r[unit] for unit in range(rs_lanes))
      tail_ready = any(t[1] & r[unit] for unit in range(rs_lanes))
      if not head_ready and tail_ready:
        tail_ready_cycles += 1

  total_fires = sum(total.push_lanes)
  total_issues = sum(total.unit_issues)
  if total_fires == 0:
    _invalid("zero dispatch fires at end of trace")
  if total_issues != total_fires:
    _invalid(f"unmatched dispatch fires ({total_fires}) vs issue q ({total_issues}) at end")
  for unit in range(rs_lanes):
    if total.unit_transfers[unit] != total.unit_issues[unit]:
      _invalid(
        f"unmatched issue q ({total.unit_issues[unit]}) vs return transfer u "
        f"({total.unit_transfers[unit]}) on unit {unit} at end"
      )
    if total.unit_grants[unit] != total.unit_transfers[unit]:
      _invalid(
        f"unmatched return transfer u ({total.unit_transfers[unit]}) vs grant a "
        f"({total.unit_grants[unit]}) on unit {unit} at end"
      )
    if blocked_pending[unit]:
      _invalid(f"unresolved blocked return valid u on unit {unit} at end")

  offers = sum(win.offer_lanes)
  fires = sum(win.push_lanes)
  valid_cycles = [win.unit_transfers[u] + win.unit_blocked[u] for u in range(rs_lanes)]
  head_wait_cycles = win.head_wait_edges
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
      "rob_wait_cycles": win.rob_wait_edges,
      "rs_wait_cycles": win.rs_wait_edges,
      "rob_not_ready_cycles": rob_not_ready_cycles,
    },
    "issue": {
      "pops": win.unit_issues,
      "head_wait_cycles": head_wait_cycles,
      "tail_ready_cycles": tail_ready_cycles,
      "rs_empty_cycles": rs_empty_cycles,
      "issue_cycles": issue_cycles,
      "issue_histogram": win.issue_histogram,
      "rs_le_one_cycles": rs_le_one_cycles,
    },
    "return": {
      "valid_cycles": valid_cycles,
      "blocked_cycles": win.unit_blocked,
      "transfers": total.unit_transfers,
      "grants": total.unit_grants,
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
      "return_blocked_ratio": (sum(win.unit_blocked) / sum(valid_cycles)) if sum(valid_cycles) else 0.0,
      "unit_busy_ratio": sum(valid_cycles) / (rs_lanes * window_edges),
    },
  }


def summarize(path: Path) -> dict[str, Any]:
  """Header plus attribution of one stream; any framing fault raises CaptureError."""
  header, rows = read_service(path)
  return {"records": len(rows), **attribute(rows, header)}


def grade_supply(
  passive: Path,
  *,
  run: str,
  programs: dict[int, tuple[int, bytes]],
  expected_elements: dict[int, int] | None = None,
  trial: str = "R",
) -> dict[str, Any]:
  """Bind a cold oneTile supply capture to dispatch, execution and retirement.

  R and H share the unmodified v1 supply stream; G and HG must each present their explicitly
  selected v2 rows.
  """
  # The join also consumes AT-06 readers, which depend on the v1 service API above.
  from hardware.coral_nexus.verification.checkers.rvv_supply_join import join_supply

  return join_supply(passive, run, programs, expected_elements, trial=trial)


if __name__ == "__main__":
  import argparse

  cli = argparse.ArgumentParser(
    description="Attribute RVV FALU service of a cn_probe_rvv_service/v1 stream."
  )
  cli.add_argument("stream", type=Path)
  print(json.dumps(summarize(cli.parse_args().stream), indent=2, sort_keys=True))
