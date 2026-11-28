"""C1 format and uniqueness for the C041 G2 trace archive (W7-03 §8.3 item 1).

C1 decides whether the records are well formed. It re-runs the C016 reference consumer
(`w7_trace.check_window`, whose rules are read from the contracts), then adds what only a real
archive can violate: a window without any wire fact, a DUT edge sequence that is not exactly one
edge per tick, an end marker that disagrees with the declared end boundary, and a record whose
`t_id` is not the window's row. Integrity of the files themselves (hashes, seal, blobs) is the
runner's job and rejects the archive before C1 runs.

Finding severities: codes in the contract's `C1.fails_on` FAIL; `MESSAGE_SEQ_GAP` is reported
separately as `transport` (it never repairs a seq gap and a seq gap never repairs it); every
other C016 finding is still a FAIL because the contract lists the complete reject set.
"""

from __future__ import annotations

import w7_trace as w7

from checkers.runner import (
  BODY_KINDS,
  HEADER_KINDS,
  SEVERITY_FAIL,
  SEVERITY_TRANSPORT,
  Archive,
  CheckerResult,
  Finding,
  WireEvent,
  result_from_findings,
)

WIRE_KINDS = HEADER_KINDS + BODY_KINDS + ("retire_lane",)


def check(archive: Archive, c: w7.Contracts) -> CheckerResult:
  findings: list[Finding] = []
  contract = c.verdict["checkers"]["C1"]
  separate = set(contract["reports_separately"])
  for found in w7.check_window(archive.window, c):
    # A code outside `fails_on` is unknown to the contract and still rejects: nothing is ignored.
    severity = SEVERITY_TRANSPORT if found["code"] in separate else SEVERITY_FAIL
    findings.append(Finding(found["code"], severity, "wire", f"seq {found['seq']}", str(found["detail"])))
  events = archive.events
  wire = [e for e in events if e.record_kind in WIRE_KINDS]
  if not events:
    findings.append(Finding("EMPTY_WINDOW", SEVERITY_FAIL, "wire", "-", "the window has no record"))
  elif not wire:
    findings.append(
      Finding(
        "EMPTY_WINDOW", SEVERITY_FAIL, "wire", "-", "no accepted header, body beat or retirement lane"
      )
    )
  findings.extend(_edge_sequence(events))
  findings.extend(_end_marker(archive))
  window_t_id = archive.window.get("t_id")
  for rec in archive.window.get("records") or []:
    if rec.get("t_id") != window_t_id:
      findings.append(
        Finding(
          "T_ID_MISMATCH",
          SEVERITY_FAIL,
          "archive",
          f"seq {rec.get('seq')}",
          "record t_id is not the window row",
        )
      )
  notes = [
    f"{len(wire)} wire records ({len(archive.wire_meta)} wire_meta lines), "
    f"{sum(1 for e in events if e.record_kind == 'g2t_stall')} valid&&!ready presentations",
    "MESSAGE_SEQ_GAP is a transport gap: reported separately, still never a PASS.",
  ]
  return result_from_findings("C1", findings, notes)


def _edge_sequence(events: list[WireEvent]) -> list[Finding]:
  """Wire facts are ordered by DUT edge: an edge never repeats across cycles and never goes
  backwards (an idle tick leaves no record, so edges may skip). A duplicated or reordered tick
  breaks this even after a re-seal; the per-tick count itself is C3's `tick_count` check."""
  findings: list[Finding] = []
  last_edge: int | None = None
  last_cycle: int | None = None
  for event in events:
    if event.edge is None:
      continue
    if event.edge == last_edge:
      if event.cycle != last_cycle:
        findings.append(
          Finding(
            "POSEDGE_SEQUENCE",
            SEVERITY_FAIL,
            "wire",
            f"seq {event.seq}",
            f"edge {event.edge} spans two cycles",
          )
        )
      continue
    if last_edge is not None and event.edge <= last_edge:
      findings.append(
        Finding(
          "POSEDGE_SEQUENCE",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"edge {event.edge} follows {last_edge}: a tick is duplicated or out of order",
        )
      )
    if last_cycle is not None and event.cycle <= last_cycle:
      findings.append(
        Finding(
          "POSEDGE_SEQUENCE",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"cycle {event.cycle} follows {last_cycle}",
        )
      )
    last_edge = event.edge
    last_cycle = event.cycle
  return findings


def _end_marker(archive: Archive) -> list[Finding]:
  findings: list[Finding] = []
  records = archive.window.get("records") or []
  end = archive.window.get("end_boundary") or {}
  if not records:
    return findings
  last = records[-1]
  expected = "RUN_END" if end.get("type") == "run_terminal" else "CAPTURE_END"
  if last.get("kind") != expected:
    findings.append(
      Finding(
        "END_MARKER",
        SEVERITY_FAIL,
        "archive",
        f"seq {last.get('seq')}",
        f"last record is {last.get('kind')}, not {expected}",
      )
    )
  if last.get("cycle") != end.get("cycle"):
    findings.append(
      Finding(
        "END_MARKER",
        SEVERITY_FAIL,
        "archive",
        f"seq {last.get('seq')}",
        f"last cycle {last.get('cycle')} != declared end cycle {end.get('cycle')}",
      )
    )
  return findings
