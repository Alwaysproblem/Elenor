"""C2 partial order for the C041 G2 trace archive (W7-03 §8.3 item 2; W7 design §3.4).

What C2 judges, and from which evidence class (classes are never mixed):
  per-Context retirement sequence .............. wire retire lanes: op_seq strictly increasing per
                                                (ctx_slot, ctx_generation); a frame of an older
                                                generation after a newer one is stale
  per-transaction admission order on the link ... wire CTRL headers: PLAN < COMMIT < BIND_DESC <
                                                BIND < FINAL, an ACK never precedes the request it
                                                answers, a RESOURCE_UPDATE never precedes the hold
                                                or the FINAL it reports, versions never regress
  task terminal chain ........................... protocol/w6_terminal_reset.contract.yaml#
                                                task_terminal.chain: exec_drained (probe) ->
                                                RETIRE_READY (wire) -> RETIRE accepted (wire) ->
                                                local_reclaim (probe) -> completion_stored (probe)
                                                -> TASK_COMPLETION (wire) -> parent pin/R release
                                                (owner) -> root arena retire (owner) -> root
                                                completion (owner). A probe step without its
                                                probe is BLOCKED; it is never inferred from the
                                                wire. At a declared capture point an open chain
                                                is reported, not failed.
  early input release ........................... loads answered (wire) -> PHASE_SIGNAL (wire, at
                                                most once per task) -> all_tasks aggregate (owner)
                                                -> pure-read pin release (sample). The chain is
                                                NOT required to follow task completion.
  gate wake ..................................... GATE_NOTIFY (wire) against the final gate state
                                                (sample)
Cross-Context dependency edges are not compared (none are declared for the G2 scalar case), and
no global interleave or cycle equality is ever required (VER-04 / VER-20).

Wire facts and probe records are both P1 samples of a DUT edge, so they are ordered by edge
ordinal. Group facts are placed on a (cycle, rank) scale: a Group call before the Tile tick of a
cycle is pre-P0, a call after it is P4, and a sample is last; cycles are never required equal.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from typing import Any

import w7_trace as w7

from checkers.runner import (
  HEADER_KINDS,
  SEVERITY_BLOCKED,
  SEVERITY_FAIL,
  SEVERITY_INFO,
  Archive,
  CheckerResult,
  Finding,
  ProbeRecord,
  WireEvent,
  inner_group,
  resolve_lease_events,
  result_from_findings,
)
from pipeline_validator.cosim import wire

TASK_KEY = ("launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle")
CTX_KEY = ("ctx_slot", "ctx_generation")
ADMISSION_ORDER = ("TASK_PLAN", "TASK_COMMIT", "TASK_BIND_DESC", "TASK_BIND", "TASK_COMMIT_FINAL")
PROBE_STEPS = ("exec_drained", "local_reclaim", "completion_stored")
DRAIN_EVIDENCE_MASK = 0b111  # cmd_exec_drained | cmd_no_old_inflight | cmd_region_ended

RANK_PRE, RANK_WIRE, RANK_P4 = 0, 1, 2
Key = tuple[int, int, int]
Task = tuple[int, ...]
Ctx = tuple[int, int]
Requests = dict[tuple[int, int, str], list[WireEvent]]
TxnTask = dict[tuple[int, int], tuple[Task, Ctx, int]]
CtxTxn = dict[tuple[int, int, int], int]


def _wire_key(event: WireEvent) -> Key:
  return (event.cycle, RANK_WIRE, event.seq)


def _owner_key(event: dict[str, Any]) -> Key:
  rank = RANK_PRE if event.get("position") == "pre_p0" else RANK_P4
  return (int(event["cycle"]), rank, int(event["ordinal"]))


def _int(event: WireEvent, name: str) -> int:
  return int(event.fields[name])


def _task_key(event: WireEvent) -> Task | None:
  if all(name in event.fields for name in TASK_KEY):
    return tuple(int(event.fields[name]) for name in TASK_KEY)
  return None


def _ctx(event: WireEvent) -> Ctx | None:
  if all(name in event.fields for name in CTX_KEY):
    return (int(event.fields["ctx_slot"]), int(event.fields["ctx_generation"]))
  return None


def _owner_task_key(owner: dict[str, int]) -> Task:
  return tuple(int(owner[name]) for name in TASK_KEY)


def check(archive: Archive, c: w7.Contracts) -> CheckerResult:
  _ = c  # the partial-order rules are fixed by the W6/W7 contracts; no YAML value widens them
  findings: list[Finding] = []
  headers = [e for e in archive.events if e.record_kind in HEADER_KINDS]
  if not any(e.record_kind != "g2t_stall" for e in archive.events if e.record_kind != "marker"):
    return result_from_findings(
      "C2", [Finding("EMPTY_WINDOW", SEVERITY_FAIL, "wire", "-", "no accepted wire fact to order")]
    )
  open_severity = SEVERITY_FAIL if archive.run_terminal else SEVERITY_INFO
  requests, txn_task, ctx_txn = index_requests(headers)
  _admission_order(headers, requests, findings)
  reports = resource_reports(headers, requests, ctx_txn, findings)
  _retire_sequence(archive.events, findings)
  findings.extend(_terminal_chain(archive, headers, txn_task, reports, open_severity))
  findings.extend(_early_release(archive, headers, txn_task))
  findings.extend(_gate_wake(archive, headers))
  if archive.probes.status != "ok":
    findings.extend(archive.probes.problems)
  else:
    findings.extend(_probe_edges(archive))
  return result_from_findings("C2", findings, list(_NOTES))


_NOTES = (
  "exec_drained, local_reclaim and completion_stored are judged from the simulation-side probe "
  "file joined by DUT posedge; a missing probe is BLOCKED, never inferred from RETIRE_READY, "
  "TASK_COMPLETION or an owner event.",
  "The early-release chain is not required to follow task completion (W7-03 §8.3); only its own "
  "links are ordered.",
  "Cross-Context dependency edges: none declared for the G2 scalar window; not compared.",
)


# ---- per-transaction admission (wire) ----------------------------------------------------------


def index_requests(headers: list[WireEvent]) -> tuple[Requests, TxnTask, CtxTxn]:
  """Wire CTRL requests per (tile, txn, type), the task/Context each txn names, and ctx -> txn."""
  requests: dict[tuple[int, int, str], list[WireEvent]] = defaultdict(list)
  txn_task: dict[tuple[int, int], tuple[Task, Ctx, int]] = {}
  ctx_txn: dict[tuple[int, int, int], int] = {}
  for event in headers:
    if event.direction != "G2T" or "txn_id" not in event.fields:
      continue
    txn = _int(event, "txn_id")
    requests[(event.tile, txn, str(event.message_type))].append(event)
    task, ctx = _task_key(event), _ctx(event)
    if task is None or ctx is None or event.message_type not in ("TASK_COMMIT", "TASK_COMMIT_FINAL"):
      continue
    reserved = _int(event, "l1_reserved_bytes") if "l1_reserved_bytes" in event.fields else 0
    known = txn_task.get((event.tile, txn))
    txn_task[(event.tile, txn)] = (task, ctx, known[2] if known is not None else reserved)
    ctx_txn.setdefault((event.tile, *ctx), txn)
  return requests, txn_task, ctx_txn


def _admission_order(
  headers: list[WireEvent], requests: dict[tuple[int, int, str], list[WireEvent]], findings: list[Finding]
) -> None:
  firsts: dict[tuple[int, int], dict[str, int]] = defaultdict(dict)
  for (tile, txn, message_type), events in requests.items():
    firsts[(tile, txn)][message_type] = events[0].seq
  for (tile, txn), by_type in sorted(firsts.items()):
    seqs = [by_type[name] for name in ADMISSION_ORDER if name in by_type]
    if seqs != sorted(seqs):
      findings.append(
        Finding(
          "ADMISSION_ORDER", SEVERITY_FAIL, "wire", f"tile {tile} txn {txn}", f"request order {by_type}"
        )
      )
  for event in headers:
    if event.direction != "T2G" or event.message_type != "ACK":
      continue
    answered = str(event.fields["ack_for_message_type"])
    requests_for = requests.get((event.tile, _int(event, "txn_id"), answered))
    if not requests_for:
      findings.append(
        Finding(
          "ACK_UNMATCHED",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"ACK for {answered} txn {_int(event, 'txn_id')} answers no accepted request",
        )
      )
    elif _wire_key(requests_for[0]) >= _wire_key(event):
      findings.append(
        Finding(
          "ACK_BEFORE_REQUEST",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"ACK precedes the {answered} it answers (seq {requests_for[0].seq})",
        )
      )


def resource_reports(
  headers: list[WireEvent],
  requests: dict[tuple[int, int, str], list[WireEvent]],
  ctx_txn: dict[tuple[int, int, int], int],
  findings: list[Finding],
) -> dict[tuple[int, int, int], dict[str, Any]]:
  """Per (tile, ctx_slot, ctx_generation): the versions and Arena generation the Tile reported."""
  stale_ack: dict[tuple[int, int], int] = {}
  for event in headers:
    if (
      event.direction == "T2G"
      and event.message_type == "ACK"
      and event.fields.get("ack_for_message_type") == "TASK_COMMIT"
      and event.fields.get("outcome") == "STALE"
    ):
      stale_ack.setdefault((event.tile, _int(event, "txn_id")), event.seq)
  reports: dict[tuple[int, int, int], dict[str, Any]] = {}
  last_version: dict[int, int] = {}
  for event in headers:
    if event.direction != "T2G" or event.message_type != "RESOURCE_UPDATE":
      continue
    ctx = _ctx(event)
    if ctx is None:
      continue
    version, arena = _int(event, "version"), _int(event, "arena_alloc_gen")
    if version < last_version.get(event.tile, 0):
      findings.append(
        Finding(
          "RESOURCE_VERSION_REGRESSION",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"version {version} after {last_version[event.tile]}",
        )
      )
    last_version[event.tile] = max(version, last_version.get(event.tile, 0))
    txn = ctx_txn.get((event.tile, ctx[0], ctx[1]))
    hold = requests.get((event.tile, txn, "TASK_COMMIT")) if txn is not None else None
    if not hold:
      findings.append(
        Finding(
          "RESOURCE_UPDATE_UNMATCHED",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"no TASK_COMMIT for ctx {ctx}",
        )
      )
      continue
    if _wire_key(hold[0]) >= _wire_key(event):
      findings.append(
        Finding(
          "RESOURCE_UPDATE_BEFORE_HOLD",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          "report precedes its accepted TASK_COMMIT",
        )
      )
    state = reports.setdefault(
      (event.tile, ctx[0], ctx[1]),
      {"hold_version": None, "arena": None, "rollback_version": None, "provisional": False},
    )
    if arena > 0:
      final_accepted = any(
        ack.direction == "T2G"
        and ack.message_type == "ACK"
        and ack.fields.get("ack_for_message_type") == "TASK_COMMIT_FINAL"
        and ack.fields.get("outcome") == "ACCEPTED"
        and _int(ack, "txn_id") == txn
        for ack in headers
      )
      # The Tile allocates the Arena when it reports nonzero. A report ahead of the FINAL
      # acceptance is only legal for a commit that turned out STALE (it is compensated by the
      # rollback and never retires); a live commit must have its FINAL accepted first.
      if not final_accepted and txn is not None and stale_ack.get((event.tile, txn)) is None:
        findings.append(
          Finding(
            "RESOURCE_UPDATE_BEFORE_FINAL",
            SEVERITY_FAIL,
            "wire",
            f"seq {event.seq}",
            "Arena reported before an accepted FINAL",
          )
        )
      else:
        state["provisional"] = not final_accepted
      if final_accepted:
        state["arena"] = arena
        state["provisional"] = False
    elif arena == 0:
      if state["arena"] is None and state["hold_version"] is None:
        state["hold_version"] = version
      else:
        has_release_cause = (
          (txn is not None and bool(requests.get((event.tile, txn, "TICKET_ROLLBACK"))))
          or (txn is not None and stale_ack.get((event.tile, txn)) is not None)
          or any(
            h.direction == "G2T"
            and h.tile == event.tile
            and h.message_type in ("TICKET_ROLLBACK", "RESET_PHASE_REQ")
            and _wire_key(h) < _wire_key(event)
            for h in headers
          )
        )
        if has_release_cause:
          state["rollback_version"] = version
        else:
          findings.append(
            Finding(
              "RESOURCE_UPDATE_UNEXPECTED_RELEASE",
              SEVERITY_FAIL,
              "wire",
              f"seq {event.seq}",
              "second arena=0 RESOURCE_UPDATE without wire rollback/reset",
            )
          )
  return reports


# ---- per-Context retirement sequence (wire) ----------------------------------------------------


def _retire_sequence(events: list[WireEvent], findings: list[Finding]) -> None:
  last_op: dict[tuple[int, int, int], int] = {}
  slot_generation: dict[tuple[int, int], int] = {}
  for event in events:
    ctx = _ctx(event)
    if ctx is None:
      continue
    slot = (event.tile, ctx[0])
    if ctx[1] < slot_generation.get(slot, ctx[1]):
      findings.append(
        Finding(
          "STALE_GENERATION",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"ctx {ctx} after generation {slot_generation[slot]}",
        )
      )
      continue
    slot_generation[slot] = max(slot_generation.get(slot, 0), ctx[1])
    if event.record_kind != "retire_lane":
      continue
    key = (event.tile, *ctx)
    op_seq = _int(event, "op_seq")
    if key in last_op and op_seq <= last_op[key]:
      findings.append(
        Finding(
          "RETIRE_OP_SEQ_REGRESSION",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"op_seq {op_seq} after {last_op[key]} on ctx {ctx}",
        )
      )
    last_op[key] = op_seq


# ---- task terminal chain (wire + probe + owner) ------------------------------------------------


def build_tickets(headers: list[WireEvent], txn_task: TxnTask) -> dict[tuple[int, int], dict[str, Any]]:
  """Commit tickets keyed (tile, txn_id): the commit event, the FINAL-ACCEPTED ACK, and the
  rollback disposition. The admission key (task, ctx) is not unique across a relaunch — the same
  task may occupy one Context generation in consecutive tickets — so terminal-chain attribution
  is temporal: a wire/owner fact belongs to the latest non-rolled-back commit accepted before it.
  """
  tickets: dict[tuple[int, int], dict[str, Any]] = {}
  commits: dict[tuple[int, int], list[WireEvent]] = defaultdict(list)
  for event in headers:
    if event.direction != "G2T" or "txn_id" not in event.fields:
      continue
    key = (event.tile, _int(event, "txn_id"))
    if event.message_type == "TASK_COMMIT":
      commits[key].append(event)
  for (tile, txn), events in commits.items():
    info = txn_task.get((tile, txn))
    if info is None:
      continue
    task, ctx, reserved = info
    tickets[(tile, txn)] = {
      "task": task,
      "ctx": ctx,
      "reserved": reserved,
      "commit": events[0],
      "commit_key": _wire_key(events[0]),
      "final": None,
      "rolled_back": False,
      "rollback_key": None,
    }
  for event in headers:
    if event.direction != "T2G" or event.message_type != "ACK" or "txn_id" not in event.fields:
      continue
    key = (event.tile, _int(event, "txn_id"))
    ticket = tickets.get(key)
    if ticket is None:
      continue
    if (
      event.fields.get("ack_for_message_type") == "TASK_COMMIT_FINAL"
      and event.fields.get("outcome") == "ACCEPTED"
    ):
      ticket["final"] = event
    elif (
      event.fields.get("ack_for_message_type") == "TICKET_ROLLBACK"
      and event.fields.get("outcome") == "COMPENSATED"
    ):
      ticket["rolled_back"] = True
      ticket["rollback_key"] = _wire_key(event)
  return tickets


def live_ticket(
  tickets: dict[tuple[int, int], dict[str, Any]], tile: int, task: Task, ctx: Ctx, before: Key
) -> tuple[int, int] | None:
  """The latest non-rolled-back commit ticket of this task-in-Context accepted before `before`."""
  best: tuple[Key, tuple[int, int]] | None = None
  for key, ticket in tickets.items():
    if key[0] != tile or ticket["task"] != task or ticket["ctx"] != ctx:
      continue
    if ticket["rolled_back"] or ticket["commit_key"] >= before:
      continue
    if best is None or ticket["commit_key"] > best[0]:
      best = (ticket["commit_key"], key)
  return best[1] if best is not None else None


def _terminal_chain(
  archive: Archive,
  headers: list[WireEvent],
  txn_task: dict[tuple[int, int], tuple[Task, Ctx, int]],
  reports: dict[tuple[int, int, int], dict[str, Any]],
  open_severity: str,
) -> list[Finding]:
  findings: list[Finding] = []
  tickets = build_tickets(headers, txn_task)
  # terminal facts attributed temporally to the live commit ticket of their task-in-Context
  ready: dict[tuple[int, int], list[WireEvent]] = defaultdict(list)
  retire: dict[tuple[int, int], list[WireEvent]] = defaultdict(list)
  completions: dict[tuple[int, int], list[WireEvent]] = defaultdict(list)
  tasks: dict[tuple[int, int], dict[str, Any]] = {}
  for key, ticket in tickets.items():
    if ticket["final"] is None:
      continue
    tile, _txn = key
    tasks[key] = {
      "ctx": ticket["ctx"],
      "task": ticket["task"],
      "final": ticket["final"],
      "rolled_back": ticket["rolled_back"],
      "commit_key": ticket["commit_key"],
      "rollback_key": ticket["rollback_key"],
      "arena": reports.get((tile, *ticket["ctx"]), {}).get("arena"),
    }
  for event in headers:
    if event.message_type not in ("RETIRE_READY", "RETIRE", "TASK_COMPLETION"):
      continue
    task = _task_key(event)
    ctx = _ctx(event)
    if task is None:
      continue
    # TASK_COMPLETION lacks the Context: attribute among the task's live tickets at its edge.
    candidates = [
      key
      for key, ticket in tickets.items()
      if key[0] == event.tile
      and ticket["task"] == task
      and (ctx is None or ticket["ctx"] == ctx)
      and not ticket["rolled_back"]
      and ticket["commit_key"] < _wire_key(event)
    ]
    if len(candidates) > 1:
      candidates = [max(candidates, key=lambda k: tickets[k]["commit_key"])]
    if len(candidates) != 1:
      continue
    key = candidates[0]
    if event.message_type == "RETIRE_READY":
      ready[key].append(event)
    elif event.message_type == "RETIRE":
      retire[key].append(event)
    else:
      completions[key].append(event)

  probes: dict[str, dict[tuple[int, Task, int, int], list[ProbeRecord]]] = {
    name: defaultdict(list) for name in PROBE_STEPS
  }
  for record in archive.probes.records:
    if record.owner is None or record.event not in probes:
      continue
    owner = record.owner
    probe_key = (record.tile, _owner_task_key(owner), owner["ctx_slot"], owner["ctx_generation"])
    probes[record.event][probe_key].append(record)
  lease_release: dict[tuple[int, Task, Ctx], list[dict[str, Any]]] = defaultdict(list)
  lease_rows, lease_problems = resolve_lease_events(archive, txn_task)
  findings.extend(lease_problems)
  reserved_counters: list[tuple[Key, int]] = []
  root_done: list[Key] = []
  release_rows = [row for row in lease_rows if row[0].get("name") == "task_lease_release"]
  for lease_event, lease_tile, lease_task, lease_ctx in release_rows:
    if lease_task is None or lease_ctx is None or lease_tile is None:
      continue
    lease_release[(int(lease_tile), lease_task, lease_ctx)].append(lease_event)
  for owner_event in archive.owner_events:
    args = owner_event.get("args") or {}
    if owner_event.get("name") == "group_l2_reserved_bytes":
      reserved_counters.append(
        (_owner_key(owner_event), int(owner_event.get("value", args.get("value", 0))))
      )
    elif owner_event.get("track") == "TileGroup" and owner_event.get("thread") == "Task":
      root_done.append(_owner_key(owner_event))
  last_release: Key | None = None
  for (tile, txn), info in sorted(tasks.items()):
    if info["rolled_back"]:
      continue  # a compensated ticket never retires: no terminal chain is owed
    ticket_task: Task = info["task"]
    ticket_ctx: Ctx = info["ctx"]
    where = f"tile {tile} task {ticket_task[3]} ctx {ticket_ctx}"
    pkey = (tile, ticket_task, ticket_ctx[0], ticket_ctx[1])
    seen = {name: probes[name].get(pkey, []) for name in PROBE_STEPS}
    for name, records in seen.items():
      if not records:
        findings.append(
          Finding("MISSING_EVIDENCE", SEVERITY_BLOCKED, "probe", where, f"no {name} probe for this task")
        )
      elif len(records) > 1:
        findings.append(
          Finding(
            "PROBE_DUPLICATE", SEVERITY_FAIL, "probe", where, f"{len(records)} {name} probes for one task"
          )
        )
    for record in seen["exec_drained"]:
      if int(record.data.get("evidence") or 0) & DRAIN_EVIDENCE_MASK != DRAIN_EVIDENCE_MASK:
        findings.append(
          Finding(
            "DRAIN_EVIDENCE_INCOMPLETE",
            SEVERITY_FAIL,
            "probe",
            f"edge {record.edge}",
            f"{where}: evidence {record.data.get('evidence')}",
          )
        )
    rr = _one(ready, (tile, txn), "RETIRE_READY", findings)
    rt = _one(retire, (tile, txn), "RETIRE", findings)
    cm = _one(completions, (tile, txn), "TASK_COMPLETION", findings)
    for chain_name, chain_event in (("RETIRE_READY", rr), ("RETIRE", rt), ("TASK_COMPLETION", cm)):
      if chain_event is None:
        findings.append(
          Finding(
            "CHAIN_INCOMPLETE", open_severity, "wire", where, f"no accepted {chain_name} in the window"
          )
        )
    order = (
      ("exec_drained", seen["exec_drained"][0].edge if seen["exec_drained"] else None, "probe"),
      ("RETIRE_READY", rr.edge if rr is not None else None, "wire"),
      ("RETIRE", rt.edge if rt is not None else None, "wire"),
      ("local_reclaim", seen["local_reclaim"][0].edge if seen["local_reclaim"] else None, "probe"),
      (
        "completion_stored",
        seen["completion_stored"][0].edge if seen["completion_stored"] else None,
        "probe",
      ),
      ("TASK_COMPLETION", cm.edge if cm is not None else None, "wire"),
    )
    for (previous_name, previous_edge, _), (name, edge, source) in itertools.pairwise(order):
      if previous_edge is not None and edge is not None and previous_edge >= edge:
        findings.append(
          Finding(
            "CHAIN_ORDER",
            SEVERITY_FAIL,
            source,
            where,
            f"{name} at edge {edge} does not follow {previous_name} at edge {previous_edge}",
          )
        )
    if rr is not None and _wire_key(info["final"]) >= _wire_key(rr):
      findings.append(
        Finding(
          "RETIRE_READY_BEFORE_ACCEPT", SEVERITY_FAIL, "wire", where, "RETIRE_READY precedes FINAL ACCEPTED"
        )
      )
    if rt is not None:
      if info["arena"] is not None and _int(rt, "arena_alloc_gen") != info["arena"]:
        findings.append(
          Finding(
            "RETIRE_ARENA_MISMATCH",
            SEVERITY_FAIL,
            "wire",
            where,
            f"RETIRE arena {_int(rt, 'arena_alloc_gen')} != reported {info['arena']}",
          )
        )
      reclaim = seen["local_reclaim"]
      if reclaim and _int(rt, "arena_alloc_gen") != int(reclaim[0].data.get("arena_alloc_gen", -1)):
        findings.append(
          Finding("LOCAL_RECLAIM_ARENA", SEVERITY_FAIL, "probe", where, "local_reclaim names another Arena")
        )
    if cm is not None:
      status = str(cm.fields.get("status"))
      if status != "DONE":
        findings.append(Finding("TASK_NOT_DONE", open_severity, "wire", where, f"terminal status {status}"))
      stored = seen["completion_stored"]
      if stored and status != wire.ENUMS["task_terminal"][int(stored[0].data.get("status", -1))]:
        findings.append(
          Finding("STATUS_MISMATCH", SEVERITY_FAIL, "probe", where, "stored status differs from the link")
        )
    # A release belongs to the ticket live at its own instant: the latest commit of this
    # task-in-Context accepted before it. The final is not required for attribution — a release
    # is itself part of the ticket's end, whatever the end looks like.
    release_key = (tile, ticket_task, ticket_ctx)
    live_commits = sorted(
      (key2, tickets[key2]["commit_key"])
      for key2 in tickets
      if key2[0] == tile and tickets[key2]["task"] == ticket_task and tickets[key2]["ctx"] == ticket_ctx
    )
    releases = []
    for lease_row in lease_release.get(release_key, []):
      owner_key = _owner_key(lease_row)
      live = [key2 for key2, commit_key in live_commits if commit_key < owner_key]
      if live and live[-1] == (tile, txn):
        releases.append(lease_row)
    if not archive.owner_events:
      findings.append(
        Finding(
          "MISSING_EVIDENCE",
          SEVERITY_BLOCKED,
          "owner",
          where,
          "no production Group tracer call was journaled",
        )
      )
    elif not releases:
      findings.append(
        Finding("CHAIN_INCOMPLETE", open_severity, "owner", where, "no task_lease_release in the window")
      )
    else:
      if cm is not None and _owner_key(releases[0]) < _wire_key(cm):
        findings.append(
          Finding(
            "RELEASE_BEFORE_TERMINAL",
            SEVERITY_FAIL,
            "owner",
            where,
            "parent R lease released before TASK_COMPLETION was accepted",
          )
        )
      candidate = max(_owner_key(e) for e in releases)
      last_release = candidate if last_release is None else max(last_release, candidate)
  findings.extend(_root_steps(reserved_counters, root_done, last_release, open_severity))
  return findings


def _one(
  index: dict[Any, list[WireEvent]], key: Any, name: str, findings: list[Finding]
) -> WireEvent | None:
  events = index.get(key) or []
  if len(events) > 1:
    findings.append(
      Finding(
        f"{name}_DUPLICATE",
        SEVERITY_FAIL,
        "wire",
        f"tile {key[0]} task {key[1][3]}",
        f"{len(events)} accepted {name} frames",
      )
    )
  return events[0] if events else None


def _root_steps(
  reserved_counters: list[tuple[Key, int]],
  root_done: list[Key],
  last_release: Key | None,
  open_severity: str,
) -> list[Finding]:
  out: list[Finding] = []
  if last_release is None:
    return out
  if max((value for _key, value in reserved_counters), default=0) > 0:
    arena_retired = next(
      (key for key, value in reserved_counters if value == 0 and key >= last_release), None
    )
    if arena_retired is None:
      out.append(
        Finding(
          "CHAIN_INCOMPLETE",
          open_severity,
          "owner",
          "root",
          "root L2 arena never returned to 0 after the last release",
        )
      )
      return out
  else:
    arena_retired = last_release
    out.append(
      Finding(
        "ROOT_ARENA_VACUOUS",
        SEVERITY_INFO,
        "owner",
        "root",
        "no root L2 arena was ever reserved: nothing to retire",
      )
    )
  if not root_done:
    out.append(Finding("CHAIN_INCOMPLETE", open_severity, "owner", "root", "no group_task_done"))
  elif min(root_done) < arena_retired:
    out.append(
      Finding("CHAIN_ORDER", SEVERITY_FAIL, "owner", "root", "root completion precedes the arena retire")
    )
  return out


# ---- early input release (wire + owner + sample) ------------------------------------------------


def _early_release(
  archive: Archive, headers: list[WireEvent], txn_task: dict[tuple[int, int], tuple[Task, Ctx, int]]
) -> list[Finding]:
  findings: list[Finding] = []
  mem_request: dict[tuple[int, int, int], WireEvent] = {}
  mem_response: dict[tuple[int, int, int], WireEvent] = {}
  requests_by_ctx: dict[tuple[int, int, int], list[WireEvent]] = defaultdict(list)
  for event in headers:
    if event.message_type == "MEM_REQ" and event.direction == "T2G":
      mem_request.setdefault((event.tile, _int(event, "txn_id"), _int(event, "slice_id")), event)
      ctx = _ctx(event)
      if ctx is not None:
        requests_by_ctx[(event.tile, *ctx)].append(event)
    elif event.message_type == "MEM_RSP" and event.direction == "G2T":
      key = (event.tile, _int(event, "txn_id"), _int(event, "slice_id"))
      request = mem_request.get(key)
      if request is None or _wire_key(request) >= _wire_key(event):
        findings.append(
          Finding(
            "EARLY_CONSUMER", SEVERITY_FAIL, "wire", f"seq {event.seq}", "MEM_RSP precedes its MEM_REQ"
          )
        )
      mem_response.setdefault(key, event)
  signals: dict[tuple[int, Task, str], list[WireEvent]] = defaultdict(list)
  ready_by_task: dict[tuple[int, Task], WireEvent] = {}
  for event in headers:
    task = _task_key(event)
    if task is None or event.direction != "T2G":
      continue
    if event.message_type == "PHASE_SIGNAL":
      signals[(event.tile, task, str(event.fields.get("direction")))].append(event)
    elif event.message_type == "RETIRE_READY":
      ready_by_task.setdefault((event.tile, task), event)
  task_ctx = {(tile, info[0]): info[1] for (tile, _txn), info in txn_task.items()}
  for (tile, task, direction), events in sorted(signals.items()):
    where = f"tile {tile} task {task[3]} {direction}"
    if len(events) > 1:
      findings.append(
        Finding(
          "PHASE_DUPLICATE", SEVERITY_FAIL, "wire", where, f"{len(events)} accepted PHASE_SIGNAL frames"
        )
      )
    if direction != "input_released" or (tile, task) not in task_ctx:
      continue
    signal = events[0]
    for request in requests_by_ctx.get((tile, *task_ctx[(tile, task)]), []):
      if _wire_key(request) >= _wire_key(signal) or _int(request, "mem_op") != 0:
        continue
      response = mem_response.get((tile, _int(request, "txn_id"), _int(request, "slice_id")))
      if response is None or _wire_key(response) >= _wire_key(signal):
        findings.append(
          Finding(
            "EARLY_SIGNAL_BEFORE_LOADS",
            SEVERITY_FAIL,
            "wire",
            where,
            "input_released before an L2 load of the task was answered",
          )
        )
    ready = ready_by_task.get((tile, task))
    if ready is None:
      continue
    for request in requests_by_ctx.get((tile, *task_ctx[(tile, task)]), []):
      if _wire_key(request) >= _wire_key(ready):
        continue
      response = mem_response.get((tile, _int(request, "txn_id"), _int(request, "slice_id")))
      if response is None or _wire_key(response) >= _wire_key(ready):
        findings.append(
          Finding(
            "TERMINAL_BEFORE_STORE_DONE",
            SEVERITY_FAIL,
            "wire",
            where,
            "RETIRE_READY before every memory request of the Context was answered",
          )
        )
  aggregates: dict[tuple[int, int, str], list[dict[str, Any]]] = defaultdict(list)
  for aggregate_event in archive.owner_events:
    args = aggregate_event.get("args") or {}
    if aggregate_event.get("thread") == "Scheduler:L2" and aggregate_event.get("name") == "phase_aggregate":
      aggregate_key = (
        int(args.get("launch_generation", -1)),
        int(args.get("dispatch_ordinal", -1)),
        str(args.get("phase")),
      )
      aggregates[aggregate_key].append(aggregate_event)
  for (launch, ordinal, phase), aggregate_rows in sorted(aggregates.items()):
    first = _owner_key(aggregate_rows[0])
    for (_tile, task, direction), signal_events in signals.items():
      if (task[0], task[2], direction) != (launch, ordinal, phase):
        continue
      for signal in signal_events:
        if _wire_key(signal) >= first:
          findings.append(
            Finding(
              "AGGREGATE_BEFORE_SIGNALS",
              SEVERITY_FAIL,
              "owner",
              f"grid {launch}/{ordinal} {phase}",
              "aggregate precedes a task signal of the grid",
            )
          )
  findings.extend(_pin_release(archive, aggregates, build_tickets(headers, txn_task)))
  return findings


def _pin_release(
  archive: Archive,
  aggregates: dict[tuple[int, int, str], list[dict[str, Any]]],
  tickets: dict[tuple[int, int], dict[str, Any]],
) -> list[Finding]:
  """A pin drop is legal only at an input_released aggregate or a task lease release; a backing
  is freed only while no MEM_REQ of the run is unanswered."""
  findings: list[Finding] = []
  if not archive.owner_events:
    return findings  # the terminal chain reports the missing owner journal
  legal_cycles = {int(e["cycle"]) for events in aggregates.values() for e in events}
  legal_cycles.update(
    int(e["cycle"])
    for e in archive.owner_events
    if e.get("thread") == "Lifecycle" and e.get("name") == "task_lease_release"
  )
  previous: tuple[int, int, int] | None = None  # cycle, pin_count, live_backings
  for sample in archive.samples:
    l2 = inner_group(sample).get("l2") or {}
    if "pin_count" not in l2 or "live_backings" not in l2:
      continue
    cycle = int(sample["cycle"])
    pins, backings = int(l2["pin_count"]), int(l2["live_backings"])
    if previous is not None:
      prev_cycle, prev_pins, prev_backings = previous
      if pins < prev_pins and not any(prev_cycle < legal <= cycle for legal in legal_cycles):
        findings.append(
          Finding(
            "EARLY_PIN_RELEASE",
            SEVERITY_FAIL,
            "sample",
            f"cycle {cycle}",
            f"L2 pins {prev_pins} -> {pins} without an aggregate or a lease release",
          )
        )
      if backings < prev_backings:
        # The authoritative record of a physical final-free is the ArenaPool's own
        # `l2_extent_release` journal row: backing_id (naming its Arena) plus owner context and
        # launch generation. Count-only attribution cannot prove which backing left — a legal
        # peer release in the same interval would mask an illegal free, and a stale release
        # would authorize a reused slot. An archive without any identity row is count-only:
        # legality is UNPROVEN (BLOCKED), never a PASS and never a free FAIL. An archive that
        # does carry identity rows but cannot cover a drop has an unexplained physical free:
        # that is a real FAIL, because the mechanism exists and was bypassed.
        identity_rows = [
          event for event in archive.owner_events if event.get("name") == "l2_extent_release"
        ]
        releases = [
          journal_event
          for journal_event in identity_rows
          if prev_cycle <= int(journal_event["cycle"]) <= cycle
        ]
        dropped = prev_backings - backings
        if not identity_rows:
          findings.append(
            Finding(
              "FINAL_FREE_COUNT_ONLY",
              SEVERITY_BLOCKED,
              "sample",
              f"cycle {cycle}",
              f"live_backings {prev_backings} -> {backings}: no identity-bearing l2_extent_release journal "
              "exists, legality unproven",
            )
          )
        elif len(releases) < dropped:
          findings.append(
            Finding(
              "FINAL_FREE_UNEXPLAINED",
              SEVERITY_FAIL,
              "sample",
              f"cycle {cycle}",
              f"live_backings dropped by {dropped} but only {len(releases)} physical release(s) "
              "journaled in the interval",
            )
          )
        else:
          # Owner resolution: the backing's owner context+launch generation joins the admission
          # journal (context_admitted) to (tile, ctx_slot); the Arena id embeds the allocation
          # generation the MEM_REQ traffic carries as arena_alloc_gen.
          admitted = {
            (
              str((e.get("args") or {}).get("context")),
              int((e.get("args") or {}).get("launch_generation", -1)),
            ): int((e.get("args") or {}).get("slot", -1))
            for e in archive.owner_events
            if e.get("name") == "context_admitted"
          }
          for release in releases:
            args = release.get("args") or {}
            free_cycle = int(release["cycle"])
            owner_key = (str(args.get("context_name")), int(args.get("launch_generation", -1)))
            ctx_slot = admitted.get(owner_key)
            if ctx_slot is None or ctx_slot < 0:
              findings.append(
                Finding(
                  "FINAL_FREE_OWNER_UNKNOWN",
                  SEVERITY_BLOCKED,
                  "owner",
                  f"cycle {free_cycle}",
                  f"backing {args.get('backing_id')}: no context_admitted joins the owner key",
                )
              )
              continue
            # Owner-join: seed from every accepted wire MEM_REQ, then join the resolved
            # handle.backing_id from mem_req_served journal rows.  A wire request whose journal
            # row was silently dropped must surface as BLOCKED (unproven), not let the surviving
            release_backing = str(args.get("backing_id", ""))
            tile_id = int(args.get("tile_id", 0)) if isinstance(args.get("tile_id"), int) else 0
            served = _mem_req_backing_index(archive)
            unjoined_tile = [
              row
              for row in served.get("*unjoined*", [])
              if row["tile"] == tile_id and row["cycle"] <= free_cycle
            ]
            offenders = served.get(release_backing, [])
            unresolved = [
              row
              for row in offenders
              if row["cycle"] <= free_cycle
              and (row["response"] is None or int(row.get("response_cycle") or 0) > free_cycle)
            ]
            if unresolved:
              findings.append(
                Finding(
                  "FINAL_FREE_BEFORE_LAST_ACCESS",
                  SEVERITY_FAIL,
                  "sample",
                  f"cycle {cycle}",
                  f"backing {release_backing} freed while {len(unresolved)} journal row(s) of this "
                  "backing had no wire TERMINAL_ACK before release",
                )
              )
            elif unjoined_tile:
              # A wire MEM_REQ on this tile has no served journal row: its backing attribution
              # is unknown (the journal witness was dropped or never written).  The surviving
              # peer rows cannot prove this request closed before release.
              findings.append(
                Finding(
                  "FINAL_FREE_WIRE_REQUEST_UNSERVED",
                  SEVERITY_BLOCKED,
                  "owner",
                  f"cycle {free_cycle}",
                  f"backing {release_backing} on tile {tile_id}: {len(unjoined_tile)} wire "
                  "MEM_REQ(s) have no mem_req_served journal row; the tile's traffic is "
                  "unproven, not fully reconciled",
                )
              )
            elif not offenders:
              # Every wire MEM_REQ on this tile up to free_cycle IS joined to a mem_req_served
              # row (unjoined_tile is empty), and none targeted this backing.  On a wire-evidenced
              # fault/cancel/rollback abort path (e.g., pre-install bad-digest rollback or
              # mid-execution cancel/fault before output store), an unaccessed backing is genuinely
              # zero-traffic; on normal positive runs keep FINAL_FREE_BACKING_UNJOINED (BLOCKED).
              aborted_before_free = any(
                ev.record_kind in HEADER_KINDS
                and ev.tile == tile_id
                and ev.cycle <= free_cycle
                and ev.message_type in ("CANCEL_TASK", "FAULT_REPORT", "TICKET_ROLLBACK", "RESET_PHASE_REQ")
                for ev in archive.events
              )
              if not aborted_before_free:
                findings.append(
                  Finding(
                    "FINAL_FREE_BACKING_UNJOINED",
                    SEVERITY_BLOCKED,
                    "owner",
                    f"cycle {free_cycle}",
                    f"backing {release_backing}: no mem_req_served journal row names this backing; "
                    "its wire traffic is unproven, not absent",
                  )
                )
    previous = (cycle, pins, backings)
  return findings

def _mem_req_backing_index(archive: Archive) -> dict[str, list[dict[str, Any]]]:
  """Index wire MEM_REQs joined to their mem_req_served journal backing_id.

  Seeds from every accepted wire MEM_REQ (T2G, the Tile's actual request), then resolves the
  backing_id from the mem_req_served journal row matching `(tile, txn_id, slice_id)`.  A wire
  request with no matching journal row is marked `unjoined=True` — its backing attribution is
  unknown, and the caller must treat it as a coverage gap (BLOCKED), never silently drop it.
  A TERMINAL_ACK on the wire closes the obligation; without one the row stays unresolved.
  """
  requests: dict[tuple[int, int, int], dict[str, Any]] = {}
  for event in archive.events:
    if event.record_kind not in HEADER_KINDS:
      continue
    if event.message_type == "MEM_REQ" and event.direction == "T2G":
      key = (event.tile, _int(event, "txn_id"), _int(event, "slice_id"))
      requests.setdefault(
        key,
        {
          "tile": key[0],
          "txn_id": key[1],
          "slice_id": key[2],
          "cycle": event.cycle,
          "response": None,
          "response_cycle": None,
          "backing_id": "",
          "unjoined": True,
        },
      )
  served_keys: set[tuple[int, int, int]] = set()
  for event in archive.owner_events:
    if event.get("name") != "mem_req_served":
      continue
    args = event.get("args") or {}
    key = (int(args.get("tile_id", -1)), int(args.get("txn_id", -1)), int(args.get("slice_id", -1)))
    row = requests.get(key)
    if row is None:
      # A journal row with no matching wire MEM_REQ: still record it (the backing attribution
      # is known), but it cannot mask a missing wire request.
      requests[key] = {
        "tile": key[0],
        "txn_id": key[1],
        "slice_id": key[2],
        "cycle": int(event["cycle"]),
        "response": None,
        "response_cycle": None,
        "backing_id": str(args.get("backing_id", "")),
        "unjoined": False,
      }
      served_keys.add(key)
    else:
      row["backing_id"] = str(args.get("backing_id", ""))
      row["unjoined"] = False
      served_keys.add(key)
  for event in archive.events:
    if event.record_kind not in HEADER_KINDS:
      continue
    if event.message_type == "TERMINAL_ACK" and event.direction == "T2G":
      key = (event.tile, _int(event, "txn_id"), _int(event, "slice_id"))
      row = requests.get(key)
      if row is not None:
        row["response"] = event.seq
        row["response_cycle"] = event.cycle
  index: dict[str, list[dict[str, Any]]] = {}
  for row in requests.values():
    if row["backing_id"]:
      index.setdefault(row["backing_id"], []).append(row)
    elif row.get("unjoined"):
      index.setdefault("*unjoined*", []).append(row)
  return index

def _memory_pairs(archive: Archive) -> list[dict[str, Any]]:
  """Every MEMORY request in the window with its response seq (or None) and owner identity.

  `txn_id` here is the memory-service transaction id, never an admission ticket; the owner of
  the accessed backing is the requesting Context and its Arena generation."""
  requests: dict[tuple[int, int, int], int] = {}
  rows: dict[int, dict[str, Any]] = {}
  for event in archive.events:
    if event.record_kind not in HEADER_KINDS:
      continue
    if event.message_type == "MEM_REQ" and event.direction == "T2G":
      key = (event.tile, _int(event, "txn_id"), _int(event, "slice_id"))
      requests.setdefault(key, event.seq)
      rows.setdefault(
        requests[key],
        {
          "request": requests[key],
          "response": None,
          "tile": event.tile,
          "cycle": event.cycle,
          "ctx": (int(event.fields["ctx_slot"]), int(event.fields["ctx_generation"])),
          "arena_alloc_gen": int(event.fields["arena_alloc_gen"]),
          "binding_id": _int(event, "binding_id"),
          "binding_generation": _int(event, "binding_generation"),
          "mem_op": _int(event, "mem_op"),
        },
      )
    elif event.message_type == "MEM_RSP" and event.direction == "G2T":
      key = (event.tile, _int(event, "txn_id"), _int(event, "slice_id"))
      if key in requests:
        rows[requests[key]]["response"] = event.seq
        rows[requests[key]]["response_cycle"] = event.cycle
  return [rows[key] for key in sorted(rows)]


def _probe_edges(archive: Archive) -> list[Finding]:
  return [
    Finding(
      "PROBE_EDGE_UNKNOWN",
      SEVERITY_FAIL,
      "probe",
      f"edge {record.edge}",
      "the window never saw this DUT edge",
    )
    for record in archive.probes.records
    if archive.cycle_of_edge(record.edge) is None
  ]


# ---- gate wake (wire + sample) ----------------------------------------------------------------


def _gate_wake(archive: Archive, headers: list[WireEvent]) -> list[Finding]:
  findings: list[Finding] = []
  generation: dict[tuple[int, str], int] = {}
  last_state: dict[tuple[int, str], tuple[str, int]] = {}
  for event in headers:
    if event.message_type != "GATE_NOTIFY" or event.direction != "G2T":
      continue
    key = (event.tile, str(event.fields.get("level")))
    profile_generation = _int(event, "profile_generation")
    if profile_generation < generation.get(key, profile_generation):
      findings.append(
        Finding(
          "GATE_GENERATION_REGRESSION",
          SEVERITY_FAIL,
          "wire",
          f"seq {event.seq}",
          f"{key[1]} generation {profile_generation} after {generation[key]}",
        )
      )
    generation[key] = max(profile_generation, generation.get(key, 0))
    last_state[key] = (str(event.fields.get("state")), event.cycle)
  with_gate = [s for s in archive.samples if ((s.get("group") or {}).get("gate_wake") or {}).get("closed")]
  if not with_gate:
    return findings
  final = with_gate[-1]
  closed = final["group"]["gate_wake"]["closed"]
  tiles = {int(t) for t in final.get("ports", {})}
  for (tile, level), (state, cycle) in sorted(last_state.items()):
    if tile in tiles and (state == "closed") != bool(closed.get(level, True)):
      findings.append(
        Finding(
          "GATE_NOTIFY_STATE_MISMATCH",
          SEVERITY_FAIL,
          "wire",
          f"tile {tile} {level}",
          f"last GATE_NOTIFY {state} at cycle {cycle}, Group gate closed={closed.get(level)}",
        )
      )
  return findings
