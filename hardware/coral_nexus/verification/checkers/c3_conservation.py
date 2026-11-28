"""C3 conservation for the C041 G2 trace archive (W7-03 §8.3 item 3; W7 design §3.4).

Every quantity is recomputed from the wire and then confronted with what the Group or the Tile
reported; a one-sided echo is never a PASS:
  channel credit ......... per (tile, channel, direction): occupancy = accepted headers - completed
                           messages, rebuilt from the wire alone, bounded by the capacity the
                           Group's ledger reports, and equal to the ledger's own occupancy at
                           every post-step sample (`available + in_flight + occupancy == capacity`
                           is re-added from the sampled numbers). The C ABI's own `retire_records`,
                           `tick_count` and `posedge_count` must equal what the window holds, so
                           a lost tick or lane cannot hide behind a re-seal.
  L2 Arena (Group) ....... every bank `allocated + free == user_spm_per_bank` in every sample, the
                           totals equal the per-bank sum, and a run terminal leaves no backing,
                           arena, view, pin, claim or in-flight object.
  L1 Arena (Tile) ........ the `l1_ledger` probe: every bank `held + bound + free == user_bytes`,
                           `pool_version` strictly increasing, and `sum(held + bound)` equal to
                           the TASK_COMMIT `l1_reserved_bytes` of every Context the wire shows as
                           held at that version (released by a ROLLBACK report or a local_reclaim).
  task terminals ......... exactly one TASK_COMPLETION per FINAL ACCEPTED, none without it; the
                           Group's ticket counters must agree.
  R leases and references  one task_lease_release per live task_lease_acquire (a second release is
                           a double reclamation), nothing held at a run terminal, program
                           residency references balanced and zero.
  versions and phases .... profile generations, run generation and gate epochs never regress; an
                           epoch step needs a gate transition; each signalled phase aggregates
                           exactly once.
A missing sample, probe or owner journal is BLOCKED (MISSING_EVIDENCE), never inferred.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import w7_trace as w7

from checkers.c2_partial_order import index_requests, resource_reports
from checkers.runner import (
  HEADER_KINDS,
  SEVERITY_BLOCKED,
  SEVERITY_FAIL,
  SEVERITY_INFO,
  Archive,
  CheckerResult,
  Finding,
  WireEvent,
  inner_group,
  resolve_lease_events,
  result_from_findings,
)

Link = tuple[int, str, str]
Lease = tuple[int, int, int]
TASK_FIELDS = (
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)
L2_LIVE = (
  "live_backings",
  "live_arenas",
  "live_views",
  "pin_count",
  "inflight_count",
  "pending_release",
  "pending_shared_claims",
  "active_shared_references",
  "arena_reserved_bytes",
)


def _add(findings: list[Finding], code: str, severity: str, source: str, ref: str, detail: str) -> None:
  findings.append(Finding(code, severity, source, ref, detail))


def _int(event: WireEvent, name: str) -> int:
  return int(event.fields[name])


def _task(event: WireEvent) -> tuple[int, ...]:
  return tuple(int(event.fields[name]) for name in TASK_FIELDS)


def _final_group(archive: Archive) -> dict[str, Any]:
  return inner_group(archive.samples[-1]) if archive.samples else {}


def check(archive: Archive, c: w7.Contracts) -> CheckerResult:
  _ = c  # the conservation rules are fixed by the W4/W6/W7 contracts; no YAML widens them
  findings: list[Finding] = []
  headers = [e for e in archive.events if e.record_kind in HEADER_KINDS]
  if not any(e.record_kind != "g2t_stall" for e in archive.events if e.record_kind != "marker"):
    return result_from_findings(
      "C3", [Finding("EMPTY_WINDOW", SEVERITY_FAIL, "wire", "-", "no accepted wire fact to conserve")]
    )
  open_severity = SEVERITY_FAIL if archive.run_terminal else SEVERITY_INFO
  requests, txn_task, ctx_txn = index_requests(headers)
  reports = resource_reports(headers, requests, ctx_txn, [])
  _credit(archive, findings)
  _l2_arena(archive, findings)
  _l1_arena(archive, txn_task, reports, findings)
  _terminals(archive, headers, txn_task, findings, open_severity)
  _leases(archive, txn_task, findings, open_severity)
  _references(archive, findings, open_severity)
  _versions(archive, headers, txn_task, findings, open_severity)
  return result_from_findings("C3", findings, list(_NOTES))


_NOTES = (
  "Credit occupancy is rebuilt from accepted headers and completed messages only; what the Group "
  "merely sent is not a credit fact.",
  "L1 Arena conservation needs the simulation-side l1_ledger probe; L2 Arena conservation is read "
  "from the production Group pool snapshot.",
  "dbg_free_bytes is derived inside the ledger, so the independent L1 check is the sum of held + "
  "bound bytes against the reservations the wire carries.",
)


# ---- channel credit (wire + sample) ------------------------------------------------------------


def _credit(archive: Archive, findings: list[Finding]) -> None:
  if not archive.samples:
    _add(
      findings,
      "MISSING_EVIDENCE",
      SEVERITY_BLOCKED,
      "sample",
      "-",
      "no post-step sample: the credit ledger cannot be cross-checked",
    )
    return
  links: dict[Link, dict[str, int]] = defaultdict(lambda: {"headers": 0, "completed": 0})
  capacity = _capacities(archive.samples[-1])
  t2g_open: dict[tuple[int, str], int] = {}
  lanes: dict[int, int] = defaultdict(int)
  ticks: dict[int, list[tuple[int, int]]] = _ticks(archive)
  pending = sorted(archive.samples, key=lambda s: int(s["after_seq"]))

  def verify(sample: dict[str, Any]) -> None:
    cycle = sample["cycle"]
    for tile_text, port in sorted((sample.get("ports") or {}).items()):
      tile = int(tile_text)
      for link_text, pool in sorted((port.get("credits") or {}).items()):
        channel, direction = link_text.rsplit(".", 1)
        state = links[(tile, channel, direction)]
        occupancy_now = state["headers"] - state["completed"]
        where = f"cycle {cycle} tile {tile} {link_text}"
        if pool["occupancy"] != occupancy_now:
          _add(
            findings,
            "CREDIT_OCCUPANCY_MISMATCH",
            SEVERITY_FAIL,
            "sample",
            where,
            f"ledger occupancy {pool['occupancy']} != wire {occupancy_now}",
          )
        total = pool["available"] + pool["in_flight"] + pool["occupancy"]
        if total != pool["capacity"]:
          _add(findings, "CREDIT_LEDGER_SUM", SEVERITY_FAIL, "sample", where, f"ledger {pool}")
        if direction == "T2G" and pool["in_flight"] != 0:
          _add(
            findings,
            "CREDIT_T2G_INFLIGHT",
            SEVERITY_FAIL,
            "sample",
            where,
            "a T2G message is accepted at its header: no in-flight credit can exist",
          )
        if pool["in_flight"] < 0 or pool["available"] < 0 or pool["occupancy"] < 0:
          _add(findings, "CREDIT_NEGATIVE", SEVERITY_FAIL, "sample", where, f"ledger {pool}")
      _verify_status(port, tile, lanes, ticks, findings, int(cycle))

  for event in archive.events:
    while pending and int(pending[0]["after_seq"]) < event.seq:
      verify(pending.pop(0))
    _apply_credit(event, links, t2g_open, findings)
    if event.record_kind == "retire_lane":
      lanes[event.tile] += 1
    for (tile, channel, direction), state in links.items():
      occupancy_now = state["headers"] - state["completed"]
      limit = capacity.get((tile, channel, direction), occupancy_now)
      if occupancy_now < 0 or occupancy_now > limit:
        _add(
          findings,
          "CREDIT_OUT_OF_RANGE",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"tile {tile} {channel}.{direction} occupancy {occupancy_now} of {limit}",
        )
  while pending:
    verify(pending.pop(0))
  if not archive.run_terminal:
    return
  for (tile, channel, direction), state in sorted(links.items()):
    if state["headers"] != state["completed"]:
      _add(
        findings,
        "CREDIT_LEAK",
        SEVERITY_FAIL,
        "wire",
        f"tile {tile} {channel}.{direction}",
        f"{state['headers'] - state['completed']} accepted messages never completed",
      )
  for tile_text, port in sorted((archive.samples[-1].get("ports") or {}).items()):
    for link_text, pool in sorted((port.get("credits") or {}).items()):
      if pool["in_flight"] or pool["occupancy"]:
        _add(
          findings,
          "CREDIT_LEAK",
          SEVERITY_FAIL,
          "sample",
          f"tile {tile_text} {link_text}",
          f"in_flight {pool['in_flight']} occupancy {pool['occupancy']} at the run terminal",
        )


def _ticks(archive: Archive) -> dict[int, list[tuple[int, int]]]:
  """(cycle, edge) of every journaled tick per Tile, in cycle order (idle ticks included)."""
  out: dict[int, list[tuple[int, int]]] = defaultdict(list)
  for tick in archive.ticks:
    out[int(tick.get("tile_id", -1))].append((int(tick["cycle"]), int(tick["edge_ordinal"])))
  return {tile: sorted(rows) for tile, rows in out.items()}


def _verify_status(
  port: dict[str, Any],
  tile: int,
  lanes: dict[int, int],
  ticks: dict[int, list[tuple[int, int]]],
  findings: list[Finding],
  cycle: int,
) -> None:
  """The C ABI's own counters must equal what the window holds (a lost tick cannot hide)."""
  status = port.get("bp_status") or {}
  where = f"cycle {cycle} tile {tile}"
  seen = [edge for tick_cycle, edge in ticks.get(tile, []) if tick_cycle <= cycle]
  if "retire_records" in status and int(status["retire_records"]) != lanes[tile]:
    _add(
      findings,
      "RETIRE_COUNT_MISMATCH",
      SEVERITY_FAIL,
      "sample",
      where,
      f"bp_status {status['retire_records']} != {lanes[tile]} lanes in the window",
    )
  if "tick_count" in status and int(status["tick_count"]) != len(seen):
    _add(
      findings,
      "TICK_COUNT_MISMATCH",
      SEVERITY_FAIL,
      "sample",
      where,
      f"bp_status {status['tick_count']} != {len(seen)} journaled ticks",
    )
  if "posedge_count" in status and seen and int(status["posedge_count"]) != seen[-1]:
    _add(
      findings,
      "POSEDGE_MISMATCH",
      SEVERITY_FAIL,
      "sample",
      where,
      f"bp_status {status['posedge_count']} != last journaled edge {seen[-1]}",
    )


def _capacities(sample: dict[str, Any]) -> dict[Link, int]:
  out: dict[Link, int] = {}
  for tile_text, port in (sample.get("ports") or {}).items():
    for link_text, pool in (port.get("credits") or {}).items():
      channel, direction = link_text.rsplit(".", 1)
      out[(int(tile_text), channel, direction)] = int(pool["capacity"])
  return out


def _apply_credit(
  event: WireEvent,
  links: dict[Link, dict[str, int]],
  t2g_open: dict[tuple[int, str], int],
  findings: list[Finding],
) -> None:
  """One message holds one credit from its accepted header to its accepted final beat."""
  if event.record_kind not in ("g2t_header", "g2t_body", "t2g_header", "t2g_body"):
    return
  state = links[(event.tile, event.channel, event.direction)]
  if event.record_kind == "g2t_header":
    state["headers"] += 1
    if event.beat_count == 1:
      state["completed"] += 1
  elif event.record_kind == "g2t_body":
    if event.beat_count is not None and event.beat_index == event.beat_count - 1:
      state["completed"] += 1
  elif event.record_kind == "t2g_header":
    state["headers"] += 1
    if event.message_type == "MEM_REQ" and _int(event, "mem_op") == 1:
      t2g_open[(event.tile, event.channel)] = _int(event, "length")
    else:
      state["completed"] += 1
  else:
    key = (event.tile, event.channel)
    if key not in t2g_open:
      _add(
        findings, "BODY_ORPHAN", SEVERITY_FAIL, "wire", f"seq {event.seq}", "T2G body beat without a header"
      )
      return
    remaining = t2g_open[key] - len(event.payload)
    if remaining <= 0:
      state["completed"] += 1
      del t2g_open[key]
    else:
      t2g_open[key] = remaining


# ---- L2 Arena (sample) -----------------------------------------------------------------------


def _l2_arena(archive: Archive, findings: list[Finding]) -> None:
  seen = False
  for sample in archive.samples:
    l2 = inner_group(sample).get("l2") or {}
    banks = l2.get("per_bank_occupancy")
    if not isinstance(banks, list) or "user_spm_per_bank" not in l2:
      continue
    seen = True
    user = int(l2["user_spm_per_bank"])
    for bank in banks:
      allocated, free = int(bank["allocated_bytes"]), int(bank["free_bytes"])
      if allocated + free != user:
        _add(
          findings,
          "ARENA_L2_BANK",
          SEVERITY_FAIL,
          "sample",
          f"cycle {sample['cycle']} bank {bank['bank_id']}",
          f"{allocated} + {free} != {user}",
        )
    allocated_sum = sum(int(b["allocated_bytes"]) for b in banks)
    free_sum = sum(int(b["free_bytes"]) for b in banks)
    if allocated_sum != int(l2["allocated_bytes"]) or free_sum != int(l2["free_bytes"]):
      _add(
        findings,
        "ARENA_L2_TOTAL",
        SEVERITY_FAIL,
        "sample",
        f"cycle {sample['cycle']}",
        "per-bank sums differ from the pool totals",
      )
  if not seen:
    _add(findings, "MISSING_EVIDENCE", SEVERITY_BLOCKED, "sample", "-", "no sample carries the L2 pool")
    return
  if not archive.run_terminal:
    return
  final = _final_group(archive)
  l2 = final.get("l2") or {}
  held = {name: int(l2.get(name, 0)) for name in L2_LIVE}
  if any(held.values()):
    _add(findings, "L2_LEAK", SEVERITY_FAIL, "sample", "run terminal", f"live L2 objects remain: {held}")
  if final.get("unclosed"):
    _add(
      findings,
      "L2_LEAK",
      SEVERITY_FAIL,
      "sample",
      "run terminal",
      f"unclosed: {list(final['unclosed'])[:4]}",
    )


# ---- L1 Arena (probe + wire) -----------------------------------------------------------------


def _l1_arena(
  archive: Archive,
  txn_task: dict[tuple[int, int], tuple[tuple[int, ...], tuple[int, int], int]],
  reports: dict[tuple[int, int, int], dict[str, Any]],
  findings: list[Finding],
) -> None:
  ledger = archive.probes.of("l1_ledger")
  if archive.probes.status != "ok" or not ledger:
    _add(
      findings,
      "MISSING_EVIDENCE",
      SEVERITY_BLOCKED,
      "probe",
      "-",
      "no l1_ledger line: the Tile-side Arena cannot be conserved",
    )
    return
  user = int(archive.probes.header["user_bytes"])
  banks = int(archive.probes.header["banks"])
  release_version: dict[tuple[int, int, int], int] = {}
  for record in archive.probes.of("local_reclaim"):
    if record.owner is not None:
      key = (record.tile, record.owner["ctx_slot"], record.owner["ctx_generation"])
      release_version[key] = int(record.data["pool_version_after"])
  # (hold version, release version or None, reserved bytes) of every Context the wire shows held.
  reserved: list[tuple[int, int | None, int]] = []
  for (tile, slot, generation), state in reports.items():
    if state["hold_version"] is None:
      continue
    info = next((v for (t, _txn), v in txn_task.items() if t == tile and v[1] == (slot, generation)), None)
    if info is None:
      continue
    key = (tile, slot, generation)
    release = release_version.get(key, state["rollback_version"])
    reserved.append((int(state["hold_version"]), release, int(info[2])))
  previous_version = -1
  for record in ledger:
    held, bound, free = record.data["held"], record.data["bound"], record.data["free"]
    for bank in range(banks):
      if int(held[bank]) + int(bound[bank]) + int(free[bank]) != user:
        _add(
          findings,
          "ARENA_L1_BANK",
          SEVERITY_FAIL,
          "probe",
          f"edge {record.edge} bank {bank}",
          f"{held[bank]} + {bound[bank]} + {free[bank]} != {user}",
        )
    version = int(record.data["pool_version"])
    if version <= previous_version:
      _add(
        findings,
        "POOL_VERSION_REGRESSION",
        SEVERITY_FAIL,
        "probe",
        f"edge {record.edge}",
        f"pool_version {version} after {previous_version}",
      )
    previous_version = version
    actual = sum(int(h) + int(b) for h, b in zip(held, bound, strict=True))
    expected = sum(
      size for hold, release, size in reserved if hold <= version and (release is None or version < release)
    )
    if actual != expected:
      _add(
        findings,
        "ARENA_L1_RESERVATION",
        SEVERITY_FAIL,
        "probe",
        f"edge {record.edge}",
        f"held+bound {actual} != reserved {expected} at pool_version {version}",
      )
  by_edge = {record.edge: record for record in ledger}
  for record in archive.probes.of("local_reclaim"):
    line = by_edge.get(record.edge + 1)
    if line is None or int(line.data["pool_version"]) != int(record.data["pool_version_after"]):
      _add(
        findings,
        "LEDGER_MISSING_AFTER_RECLAIM",
        SEVERITY_FAIL,
        "probe",
        f"edge {record.edge}",
        f"no l1_ledger at edge {record.edge + 1} carrying the released pool_version",
      )
  versions = {int(record.data["pool_version"]) for record in ledger}
  for event in archive.events:
    if event.record_kind == "t2g_header" and event.message_type == "RESOURCE_UPDATE":
      version = _int(event, "version")
      if version not in versions:
        _add(
          findings,
          "LEDGER_VERSION_UNKNOWN",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"RESOURCE_UPDATE version {version} has no l1_ledger line",
        )


# ---- task terminals (wire + sample) -----------------------------------------------------------


def _terminals(
  archive: Archive,
  headers: list[WireEvent],
  txn_task: dict[tuple[int, int], tuple[tuple[int, ...], tuple[int, int], int]],
  findings: list[Finding],
  open_severity: str,
) -> None:
  accepted: dict[tuple[int, tuple[int, ...]], WireEvent] = {}
  completions: dict[tuple[int, tuple[int, ...]], list[WireEvent]] = defaultdict(list)
  for event in headers:
    if event.direction != "T2G":
      continue
    if _is_final_accepted(event):
      info = txn_task.get((event.tile, _int(event, "txn_id")))
      if info is not None:
        accepted[(event.tile, info[0])] = event
    elif event.message_type == "TASK_COMPLETION" and all(n in event.fields for n in TASK_FIELDS):
      completions[(event.tile, _task(event))].append(event)
  for key, events in sorted(completions.items()):
    where = f"tile {key[0]} task {key[1][3]}"
    if key not in accepted:
      _add(findings, "TASK_EXTRA_TERMINAL", SEVERITY_FAIL, "wire", where, "terminal without FINAL ACCEPTED")
    if len(events) > 1:
      _add(
        findings,
        "TASK_DOUBLE_TERMINAL",
        SEVERITY_FAIL,
        "wire",
        where,
        f"{len(events)} terminals for one accepted task",
      )
  for key in sorted(accepted):
    if key not in completions:
      _add(
        findings,
        "TASK_NO_TERMINAL",
        open_severity,
        "wire",
        f"tile {key[0]} task {key[1][3]}",
        "accepted task without a TASK_COMPLETION",
      )
  stats = (
    ((archive.samples[-1].get("group") or {}).get("admission") or {}).get("stats") or {}
    if archive.samples
    else {}
  )
  terminals = sum(len(v) for v in completions.values())
  if "tickets_accepted" in stats and int(stats["tickets_accepted"]) != len(accepted):
    _add(
      findings,
      "TICKET_ACCEPTED_COUNT",
      SEVERITY_FAIL,
      "sample",
      "final",
      f"Group tickets_accepted {stats['tickets_accepted']} != {len(accepted)} FINAL ACCEPTED",
    )
  if "tickets_completed" in stats and archive.run_terminal and int(stats["tickets_completed"]) != terminals:
    _add(
      findings,
      "TICKET_COMPLETION_COUNT",
      SEVERITY_FAIL,
      "sample",
      "final",
      f"Group tickets_completed {stats['tickets_completed']} != {terminals} terminals",
    )


def _is_final_accepted(event: WireEvent) -> bool:
  return (
    event.message_type == "ACK"
    and event.fields.get("ack_for_message_type") == "TASK_COMMIT_FINAL"
    and event.fields.get("outcome") == "ACCEPTED"
  )


# ---- R leases and program references (owner + sample) ------------------------------------------


def _leases(archive: Archive, txn_task: Any, findings: list[Finding], open_severity: str) -> None:
  held: set[tuple[int, ...]] = set()
  rows, problems = resolve_lease_events(archive, txn_task)
  findings.extend(problems)
  for event, tile, task, ctx in rows:
    args = event.get("args") or {}
    key: tuple[int, ...]
    if task is None or ctx is None or tile is None:
      # unattributable: BLOCKED was already reported; the event still takes part in the
      # conservative per-raw-key ledger below so a double release is never hidden.
      key = (
        int(tile) if isinstance(tile, int) and not isinstance(tile, bool) else -1,
        int(args.get("launch_generation", -1)),
        int(args.get("task_id", -1)),
        int(args.get("ctx_id", -1)),
      )
    else:
      key = (int(tile), *task, *ctx)
    if event["name"] == "task_lease_acquire":
      if key in held:
        _add(findings, "DOUBLE_ACQUIRE", SEVERITY_FAIL, "owner", f"cycle {event['cycle']}", f"{key}")
      held.add(key)
    elif key in held:
      held.discard(key)
    else:
      _add(
        findings,
        "DOUBLE_RELEASE",
        SEVERITY_FAIL,
        "owner",
        f"cycle {event['cycle']}",
        f"lease {key} released while not held (double reclamation)",
      )
  if held and archive.run_terminal:
    _add(
      findings, "LEASE_LEAK", SEVERITY_FAIL, "owner", "run terminal", f"{len(held)} R leases never released"
    )
  elif held:
    _add(findings, "LEASE_OPEN", SEVERITY_INFO, "owner", "end", f"{len(held)} R leases still held")


def _references(archive: Archive, findings: list[Finding], open_severity: str) -> None:
  if not archive.samples:
    return
  final = _final_group(archive)
  stats = ((archive.samples[-1].get("group") or {}).get("admission") or {}).get("stats") or {}
  acquired = int(stats.get("program_warm_hits", 0)) + int(stats.get("program_cold_installs", 0))
  released = stats.get("program_references_released")
  if released is not None and int(released) > acquired:
    _add(
      findings,
      "PROGRAM_REF_BALANCE",
      SEVERITY_FAIL,
      "sample",
      "final",
      f"released {released} > acquired {acquired}",
    )
  if not archive.run_terminal:
    return
  live = {
    f"tile {tile} slot {slot}": refs
    for tile, slots in (final.get("program_refs") or {}).items()
    for slot, refs in slots.items()
    if int(refs)
  }
  if live:
    _add(findings, "PROGRAM_REF_LEAK", open_severity, "sample", "final", f"references remain: {live}")
  if released is not None and int(released) != acquired:
    _add(
      findings,
      "PROGRAM_REF_BALANCE",
      open_severity,
      "sample",
      "final",
      f"released {released} != acquired {acquired}",
    )


# ---- versions, epochs and phase aggregation (sample + owner) ----------------------------------


def _versions(
  archive: Archive,
  headers: list[WireEvent],
  txn_task: dict[tuple[int, int], tuple[tuple[int, ...], tuple[int, int], int]],
  findings: list[Finding],
  open_severity: str,
) -> None:
  transitions = [
    int(e["cycle"])
    for e in archive.owner_events
    if e.get("thread") == "Cosim:GateWake" and e.get("name") == "gate_transition"
  ]
  previous: dict[str, Any] = {}
  for sample in archive.samples:
    group = inner_group(sample)
    cycle = int(sample["cycle"])
    profile = group.get("profile") or {}
    generations = profile.get("generations") or {}
    for level, value in sorted(generations.items()):
      before = (previous.get("generations") or {}).get(level)
      if before is not None and int(value) < int(before):
        _add(
          findings,
          "PROFILE_GENERATION_REGRESSION",
          SEVERITY_FAIL,
          "sample",
          f"cycle {cycle}",
          f"{level} generation {value} after {before}",
        )
    run_generation = profile.get("run_generation")
    if run_generation is not None and previous.get("run_generation") is not None:
      if int(run_generation) < int(previous["run_generation"]):
        _add(
          findings,
          "RUN_GENERATION_REGRESSION",
          SEVERITY_FAIL,
          "sample",
          f"cycle {cycle}",
          f"run_generation {run_generation} after {previous['run_generation']}",
        )
    # gate_wake is a sibling sampler of the resource payload, not part of the inner group.
    epochs = (((sample.get("group") or {}).get("gate_wake") or {}).get("epochs")) or {}
    for level, value in sorted(epochs.items()):
      before = (previous.get("epochs") or {}).get(level)
      if before is None:
        continue
      if int(value) < int(before):
        _add(
          findings,
          "GATE_EPOCH_REGRESSION",
          SEVERITY_FAIL,
          "sample",
          f"cycle {cycle}",
          f"{level} epoch {value} after {before}",
        )
      elif int(value) != int(before) and not any(int(previous["cycle"]) < t <= cycle for t in transitions):
        _add(
          findings,
          "EPOCH_WITHOUT_TRANSITION",
          SEVERITY_FAIL,
          "sample",
          f"cycle {cycle}",
          f"{level} epoch stepped without a gate transition",
        )
    previous = {
      "cycle": cycle,
      "generations": generations,
      "run_generation": run_generation,
      "epochs": epochs,
    }
  _phase_aggregates(archive, headers, txn_task, findings, open_severity)


def _phase_aggregates(
  archive: Archive,
  headers: list[WireEvent],
  txn_task: dict[tuple[int, int], tuple[tuple[int, ...], tuple[int, int], int]],
  findings: list[Finding],
  open_severity: str,
) -> None:
  """每 phase 聚合恰一次: once every expected task signalled a phase, exactly one aggregate."""
  expected: dict[tuple[int, int], set[int]] = defaultdict(set)
  signalled: dict[tuple[int, int, str], set[int]] = defaultdict(set)
  for event in headers:
    if event.direction != "T2G":
      continue
    if _is_final_accepted(event):
      info = txn_task.get((event.tile, _int(event, "txn_id")))
      if info is not None:
        expected[(info[0][0], info[0][2])].add(int(info[0][3]))
    elif event.message_type == "PHASE_SIGNAL":
      key = (int(event.fields["launch_generation"]), int(event.fields["dispatch_ordinal"]))
      signalled[(*key, str(event.fields.get("direction")))].add(int(event.fields["task_id"]))
  counts: dict[tuple[int, int, str], int] = defaultdict(int)
  for aggregate_event in archive.owner_events:
    args = aggregate_event.get("args") or {}
    if aggregate_event.get("thread") == "Scheduler:L2" and aggregate_event.get("name") == "phase_aggregate":
      aggregate_key = (int(args.get("launch_generation", -1)), int(args.get("dispatch_ordinal", -1)))
      counts[(*aggregate_key, str(args.get("phase")))] += 1
  if signalled and not archive.owner_events:
    _add(
      findings,
      "MISSING_EVIDENCE",
      SEVERITY_BLOCKED,
      "owner",
      "-",
      "no production Group tracer call was journaled: phase aggregation cannot be counted",
    )
    return
  for signal_key, tasks in sorted(signalled.items()):
    grid = (signal_key[0], signal_key[1])
    if not expected.get(grid) or not tasks <= expected[grid]:
      continue
    count = counts.get(signal_key, 0)
    complete = tasks == expected[grid]
    if count == 0 and complete:
      _add(
        findings,
        "PHASE_AGGREGATE_MISSING",
        open_severity,
        "owner",
        f"grid {grid} {signal_key[2]}",
        "every task signalled, no aggregate",
      )
    elif count > 1:
      _add(
        findings,
        "PHASE_AGGREGATE_COUNT",
        SEVERITY_FAIL,
        "owner",
        f"grid {grid} {signal_key[2]}",
        f"{count} aggregates",
      )
