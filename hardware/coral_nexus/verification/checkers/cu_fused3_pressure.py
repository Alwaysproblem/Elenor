"""Primary-window observations for an already regraded original-C fused3 pair.

AT-06 has paired every physical issue/return with its parent, and check_values
has checked every C041 acceptance and W4 transaction against the linked program.
The service taps have no owner. Replay from reset, require empty cuts and use
only the measured generation's inclusive admission..Y ACK for all counters.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _VECTOR_KEY
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  _load_json_strict,
  _read_falu_uop_stream,
  iter_retirements_raw,
)
from hardware.coral_nexus.verification.checkers.rvv_service_check import _HandshakeLedger, _iter_service
from hardware.coral_nexus.verification.checkers.rvv_supply_join import _STALLS, _issues
from pipeline_validator.package.instruction_coverage import decode_form

_RS_DEPTH = 8
_FIFO_DEPTH = 2
_REASONS = ("none", *_STALLS)


@dataclass(frozen=True, slots=True)
class _Window:
  first: int
  last: int
  end: int
  generation: int

  def measured(self, row: dict, edge: int) -> bool:
    # W4 and FALU have no post-ACK work in these programs. A prior generation
    # may not leak into the measured interval, even with the same op_seq.
    primary = row["ctx_generation"] == self.generation
    if row["ctx_slot"] or primary != (self.first <= edge <= self.last) or edge > self.last:
      raise CaptureError("input_error", f"foreign or out-of-window fused3 owner at {edge}")
    return primary


def _scheduler(rows: Iterable[tuple[dict, dict]], w: _Window) -> dict:
  waits = dict.fromkeys(_REASONS, 0)
  instructions = raw = pairs = pending_rd = 0
  for row, _ in rows:
    edge = row["edge"]
    if not w.first <= edge <= w.last:
      continue
    samples = events(row["counters"], "ctx")
    if len(samples) != 2:
      raise CaptureError("INCOMPLETE", "missing C041 C2 scheduler sample")
    reason = _REASONS[uint(samples[0], "wait_reason", 3)]
    # Registered stall counters can still contain the priming task at admission.
    # Once issuing, they must corroborate the preceding combinational samples.
    if instructions:
      for name in _STALLS:
        if uint(samples[0], f"stall_{name}", 16) != waits[name] & 0xFFFF:
          fail(f"C041 wait_reason disagrees with stall_{name} at {edge}")
    waits[reason] += 1
    for lane in events(row, "lanes"):
      if not (uint(lane, "valid", 1) and uint(lane, "ready", 1)):
        continue
      if row["issue_ctx"] or lane["op_seq"] != instructions:
        fail(f"wrong measured C041 issue sequence at {edge}")
      if reason != "none":
        fail(f"C041 scheduler wait on an accepted issue at {edge}")
      instructions += 1
      word = lane["inst"]
      if pending_rd:
        if decode_form(word) != "slli" or word >> 20 != 16 or word >> 15 & 31 != pending_rd:
          fail(f"disconnected scalar widening dependency at {edge}")
        pending_rd = 0
        pairs += 1
      elif decode_form(word) == "lhu":
        pending_rd = word >> 7 & 31
        if not pending_rd:
          fail("scalar widening load has no destination")
    # After processing all lanes: [lhu acceptance, dependent slli acceptance).
    raw += bool(pending_rd) and reason == "operand"
  if pending_rd or not instructions or sum(waits.values()) != w.last - w.first + 1:
    raise CaptureError("INCOMPLETE", "incomplete scheduler window or scalar dependency")
  return {
    "instructions": instructions,
    "wait_reason": waits,
    "lhu_to_shift_pairs": pairs,
    "lhu_to_shift_operand_edges": raw,
  }


def _vectors(rows: Iterable[dict], w: _Window) -> dict:
  live: set[tuple[int, ...]] = set()
  start = inflight = requests = peak = 0
  for row in rows:
    if row["instance"] or (beat := row["vector"]) is None:
      continue
    edge = row["edge"]
    if not w.measured(beat, edge) or beat["stage"] == "held":
      continue
    key = tuple(beat[k] for k in _VECTOR_KEY)
    if beat["stage"] == "request":
      if key in live:
        fail(f"duplicate W4 request at {edge}")
      if not live:
        start = edge
      live.add(key)
      requests += 1
      peak = max(peak, len(live))
    elif beat["stage"] == "response":
      if key not in live or not beat["matched"] or beat["status"]:
        fail(f"unmatched W4 response at {edge}")
      live.remove(key)
      if not live:
        # One continuous occupied interval, irrespective of overlapping requests.
        inflight += edge - start
    else:
      raise CaptureError("input_error", "unknown W4 vector stage")
  if live or not requests:
    raise CaptureError("INCOMPLETE", "missing measured W4 request or response")
  return {"vector_requests": requests, "vector_inflight_edges": inflight, "vector_peak": peak}


def _routes(row: dict) -> tuple[tuple[int, ...], int]:
  """Return the actual priority order and maximum legal visible prefix length."""
  v, t, r = row["v"], row["t"], row["r"]
  if not v:
    return (), 0
  head = 0 if t[0] & r[0] else 1
  if not t[0] & r[head]:
    return (), 0  # No skipping even if the second head could issue alone.
  if v == 1:
    return (head,), 1
  if t[1] & r[1 - head]:
    return (head, 1 - head), 2
  exchange = t[0] & r[1 - head] and t[1] & r[head]
  return (head,), 2 if exchange else 1


class _Returns:
  """Per-unit result FIFO. A grant consumes the old head, never today's transfer."""

  def __init__(self) -> None:
    self.fifo: deque[dict] = deque()
    self.live: dict[int, dict] = {}
    self.peak = self.wait = self.delayed = self.ready_low = self.ready_low_live = 0
    self.max_delay = 0

  def step(
    self, edge: int, bits: int, grant: int, transfer: dict | None, retired: dict, measured: bool
  ) -> bool:
    depth = len(self.fifo)
    # FULL_PUSH=0. This unit masks valid with ready; valid-only is not the
    # signature of backpressure and a low ready cannot identify held work.
    if bits >> 1 != (depth < _FIFO_DEPTH) or bits == 1 or (bits == 3) != (transfer is not None):
      fail(f"FALU result credit or transfer mismatch at {edge}")
    waiting = bool(depth and not grant)
    if measured:
      self.peak = max(self.peak, depth)
      self.wait += waiting
      self.ready_low += not bits
      self.ready_low_live += not bits and bool(self.live)
    if grant:
      if not self.fifo:
        fail(f"FALU grant without an older FIFO head at {edge}")
      old = self.fifo.popleft()
      if edge > retired[old["ctx_generation"], old["op_seq"]]:
        fail(f"FALU grant after retirement at {edge}")
      if measured:
        delay = edge - old["edge"]
        self.delayed += delay > 1
        self.max_delay = max(self.max_delay, delay)
    if transfer is not None:
      issue = self.live.pop(transfer["rob_entry"], None)
      if not issue or any(issue[k] != transfer[k] for k in ("ctx_generation", "op_seq", "uop_idx")):
        fail(f"FALU transfer without matching older issue at {edge}")
      self.fifo.append(transfer)
    return waiting


def _service(rows: Iterable[dict], uops: list[dict], retired: dict, w: _Window) -> dict:
  sparse = {}
  for uop in uops:
    w.measured(uop, uop["edge"])
    sparse[uop["edge"], uop["event"], uop["unit"]] = uop
  if len(sparse) != len(uops):
    fail("duplicate physical FALU event")
  units = (_Returns(), _Returns())
  rs: deque[int] = deque()  # Push edges, not speculative owners of non-visible entries.
  held: tuple[int, ...] = ()
  ledger = _HandshakeLedger(3, 2)
  depth_hist = [0] * (_RS_DEPTH + 1)
  best_hist = [0, 0, 0]
  lifetime: Counter[str] = Counter()
  backlog = longest = double = longest_double = three = loss = shortage = 0
  same_parent = waiting = end = 0
  for s in rows:
    end = edge = s["edge"]
    measured = w.first <= edge <= w.last
    depth = len(rs)
    visible = min(depth, 2)
    if s["v"] != (1 << visible) - 1 or s["e"] != (depth <= 1):
      fail(f"FALU pre-edge RS depth mismatch at {edge}")
    for lane in range(visible):
      kind = s["t"][lane]
      if kind.bit_count() != 1 or (lane < len(held) and held[lane] != kind):
        fail(f"FALU invalid or changed held RS head at {edge}")
    route, best = _routes(s)
    width = s["q"].bit_count()
    if s["p"] != (1 << len(route)) - 1 or s["q"] != sum(1 << k for k in route):
      fail(f"FALU priority or no-skip prefix mismatch at {edge}")
    held = tuple(s["t"][width:visible]) if width < visible else ()
    pushes = 0
    for lane in range(3):
      gates = s["g"] >> (lane * 3) & 7
      if gates >> 1 & 1 != (depth + pushes < _RS_DEPTH):
        fail(f"FALU local RS credit mismatch at {edge}:{lane}")
      pushes += gates >> 2
    if measured:
      ledger.observe(s["o"], s["g"], s["v"], s["p"], s["q"], s["u"], s["a"])
      depth_hist[depth] += 1
      best_hist[best] += 1
      three += pushes == 3
      loss += best > width
      shortage += best < visible
      backlog = backlog + 1 if depth > 2 else 0
      longest = max(longest, backlog)
      double = double + 1 if width == 2 else 0
      longest_double = max(longest_double, double)
    wait = False
    for k, unit in enumerate(units):
      bits, grant = s["u"] >> (2 * k) & 3, s["a"] >> k & 1
      transfer = sparse.pop((edge, "return", k), None) if bits & 1 else None
      wait |= unit.step(edge, bits, grant, transfer, retired, measured)
    waiting += measured and wait
    parent = None
    for lane, k in enumerate(route):
      issue = sparse.pop((edge, "issue", k), None)
      if not issue or issue["uop_type"] != s["t"][lane]:
        fail(f"wrong physical FALU issue or head type at {edge}:{k}")
      rob = issue["rob_entry"]
      if any(rob in u.live or any(item["rob_entry"] == rob for item in u.fifo) for u in units):
        fail(f"reused FALU ROB entry before grant at {edge}")
      units[k].live[rob] = issue
      pushed = rs.popleft()
      if measured:
        lifetime[str(edge - pushed)] += 1
        same_parent += issue["op_seq"] == parent
        parent = issue["op_seq"]
    for _ in range(pushes):
      rs.append(edge)
    if edge in (w.first - 1, w.last, w.end) and (rs or any(u.fifo or u.live for u in units)):
      fail(f"undrained FALU work at pressure window boundary {edge}")
  if end != w.end or sparse:
    raise CaptureError("INCOMPLETE", "incomplete FALU service or unmatched sparse events")
  _, single, dual = ledger.issue_histogram
  return {
    **ledger.as_dict(),
    "rs_peak": max(i for i, count in enumerate(depth_hist) if count),
    "rs_depth_histogram": depth_hist,
    "push_to_issue_histogram": dict(lifetime),
    "backlog_gt2_edges": sum(depth_hist[3:]),
    "longest_backlog_gt2": longest,
    "three_push_edges": three,
    "longest_double_issue": longest_double,
    "best_prefix_histogram": best_hist,
    "mapping_loss_edges": loss,
    "ready_shortage_edges": shortage,
    "issue_edges": single + dual,
    "dual_issue_edges": dual,
    "same_parent_dual_edges": same_parent,
    "falu_uops": single + 2 * dual,
    "fifo_peak": [u.peak for u in units],
    "return_wait_edges": waiting,
    "unit_fifo_wait_edges": [u.wait for u in units],
    "unit_delayed_grants": [u.delayed for u in units],
    "unit_max_transfer_to_grant": [u.max_delay for u in units],
    "unit_result_ready_low_edges": [u.ready_low for u in units],
    "unit_result_ready_low_inflight_edges": [u.ready_low_live for u in units],
  }


def primary_pressure(passive: Path, report: dict) -> dict:
  """Use the fresh grade's admission, generation and remote Y ACK, never a saved report."""
  try:
    work = report["workload"]
    wave = work["wave_windows"][-1]
    window = _load_json_strict(passive / "window.json")
    w = _Window(
      uint(wave, "admission_edge"),
      uint(wave, "final_l2_ack_edge"),
      uint(work, "observation_window_edges"),
      uint(wave, "ctx_generation"),
    )
    if (
      (work["row"], work["target"], wave["ctx_slot"], wave["warmup"]) != ("C_fused", "cu_c2_n3", 0, False)
      or w.generation != report["overlap"]["generation"]
      or (w.first, w.last) != (work["admission_edge"], work["final_l2_ack_edge"])
      or w.last - w.first + 1 != work["task_window_edges"]
      or not 1 <= w.first <= w.last <= w.end == window["status"]["0"]["posedge_count"]
    ):
      raise CaptureError("input_error", "wrong original-C fused3 pressure window")
    probe = passive / "probe"
    stream = _iter_service(probe / "rvv_service.jsonl")
    header = next(stream)
    meta, uops = _read_falu_uop_stream(
      probe / "rvv_falu_uop.jsonl", expected_rs_lanes=2, expected_last_edge=w.end
    )
    if (header["tile"], header["dp_lanes"], header["rs_lanes"], meta["vlenb"]) != (0, 3, 2, 16):
      raise CaptureError("input_error", "wrong original-C service geometry")
    retired = {(u["ctx_generation"], u["op_seq"]): 0 for u in uops}
    for edge, row in iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=w.end):
      key = row["ctx_generation"], row["op_seq"]
      if key in retired and row["ctx_slot"] == 0:
        retired[key] = edge
    result = _service(stream, uops, retired, w)
    for name in ("issue_edges", "dual_issue_edges"):
      if result[name] != work["rvv_service"][name]:
        fail(f"primary FALU {name} disagrees with measured wave")
    result.update(_scheduler(_issues(probe / "issue_raw.jsonl", w.end), w))
    result.update(_vectors(iter_pair_rows(passive, window, instances=3), w))
    return result
  except CaptureError:
    raise
  except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed fused3 pressure evidence: {exc}") from exc
