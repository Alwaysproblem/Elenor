"""Per-Context and per-action W6 receipts shared by normal and interrupted CU runs."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from itertools import pairwise

from hardware.coral_nexus.verification.checkers.cu_edges_check import events, fail, owner_key, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Phase
from pipeline_validator.cosim import wire
from pipeline_validator.package.binding_ir import canonical

# C033 task-private key. Frame generation is the event generation, not the
# Context generation, and the W6 slot is NOT an instance's logical slot.
_PRODUCER = 0x100000007
_KEY = ("tile_id", "ctx_slot", "ctx_generation", "logical_slot", "frame_generation", "incarnation", "scope")
_TASK = ("task_start", "task_abort", "task_drain", "task_retire", "task_finish", "task_msg", "task_clear")
_STAGES = frozenset(
  (
    *_TASK,
    "state",
    "retired",
    "alloc",
    "sf",
    "offer",
    "w6",
    "phase_ack",
    "bank_release",
    "wait",
    "wait_release",
    "reject",
    "isolate",
    "stop",
  )
)
# state.busy: MFE, LSU, vector, engine, operand, ledger/lease, W6, backend, endpoint.
_MFE, _LSU, _VEC, _ENGINE, _OPERAND, _LEDGER, _W6, _BACKEND, _OLD = (1 << i for i in range(9))
_PHYSICAL = _MFE | _LSU | _VEC | _ENGINE | _OPERAND | _BACKEND
# state.flags, in the order exported by the P1 closure tap.
(
  _LATE_CLOSED,
  _DRAINED,
  _FINISH,
  _REUSE,
  _FAIL,
  _CANCEL,
  _ACCEPTED,
  _ADVANCE,
  _STOP,
  _VISIBLE,
  _W4_CLOSED,
  _BACKEND_DRAINED,
  _LIVE,
  _ACTIVE,
  _ABORTED,
  _PARK,
  _ARMED,
  _WAKE,
  _WAKE_FAIL,
  _FAILED,
  _ISOLATE,
  _STALE,
  _OVERFLOW,
  _CANCELLING,
  _END_DRAIN,
  _ENGINE_CLOSED,
  _OPERANDS_CLOSED,
  _EXEC_DRAINED,
  _VECTOR_QUIET,
  _LSU_QUIET,
  _SCALAR_ISOLATE,
) = (1 << i for i in range(31))


def _one(items: list, what: str):
  if not items:
    _missing(f"missing {what}")
  if len(items) != 1:
    fail(f"duplicate {what}")
  return items[0]


def _ticket_matches(fields: dict, owner: dict) -> bool:
  return all(fields.get(k) == v for k, v in owner["task_key"].items())


def _context(owner: dict) -> dict:
  return {k: owner[k] for k in ("ctx_slot", "ctx_generation")}


class _Trace:
  """Separate simultaneous events from dense, pre-edge resource projections."""

  def __init__(self, common: list[dict], tasks: dict[int, dict], *, require_cancel: bool = True):
    self.first = common[0]["edge"]
    self.last = common[-1]["edge"]
    self.states: list[list[dict]] = [[], []]
    self.freeze: dict[int, int] = {}
    self.bus: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for tile in common:
      edge = tile["edge"]
      mask = 0
      for item in events(tile, "closure"):
        stage = item["stage"]
        if stage not in _STAGES or (stage == "stop" and require_cancel):
          fail(f"unexpected closure stage or protocol fault: {stage}")
        if stage in _TASK:
          slot = owner_key(item["owner"])[1]
          if slot not in tasks or item["owner"] != tasks[slot]["owner"]:
            fail("foreign Task or generation at endpoint")
        if stage != "state":
          # These ports each carry at most one transfer per Tile edge.
          # A per-owner replay alone would allow two different owners to
          # consume the same physical pulse.
          if stage in _TASK or stage in ("retired", "alloc", "offer", "w6", "wait"):
            if self.bus[stage] and self.bus[stage][-1][0] == edge:
              fail(f"{stage}: repeated single-port receipt at edge {edge}")
          self.bus[stage].append((edge, item))
          continue
        slot = uint(item, "ctx_slot", 1)
        if mask & (1 << slot):
          fail("duplicate Context state")
        mask |= 1 << slot
        self.states[slot].append(item)
        flags, busy = uint(item, "flags", 31), uint(item, "busy", 9)
        previous = self.states[slot][-2] if edge > self.first else None
        held_cancel = (
          previous is not None
          and bool(previous["flags"] & _CANCELLING)
          and bool(previous["busy"] & _LEDGER)
        )
        late = not busy & (_MFE | _LSU | _VEC)
        drained = not busy & ~_OLD
        finish = drained and bool(flags & _FAIL or (flags & _STOP and flags & _VISIBLE))
        quiet = _VECTOR_QUIET | _LSU_QUIET
        if flags & _SCALAR_ISOLATE and (not flags & _FAIL or flags & quiet != quiet or slot not in tasks):
          fail("scalar isolation before physical vector and LSU closure")
        if flags & _FAIL and flags & _BACKEND_DRAINED and flags & quiet != quiet:
          fail("canceled backend drained with physical obligations")
        if (
          bool(flags & _LATE_CLOSED) != late
          or bool(flags & _DRAINED) != drained
          or bool(flags & _REUSE) != (not busy)
          or bool(flags & _FINISH) != finish
          or flags & (_STALE | _OVERFLOW)
          or (require_cancel
          and flags & (_STOP | _VISIBLE))
          or (not require_cancel
          and flags & (_CANCEL | _FAIL | _FAILED | _CANCELLING | _ABORTED))
          or (flags & _CANCEL
          and not flags & _FAIL)
          or bool(flags & _CANCELLING) != (bool(flags & (_FAIL | _FAILED)) or held_cancel)
          or bool(flags & _END_DRAIN) == bool(busy & (_BACKEND | _VEC | _LSU))
          or bool(flags & _ENGINE_CLOSED) == bool(busy & _ENGINE)
          or bool(flags & _OPERANDS_CLOSED) == bool(busy & _OPERAND)
          or bool(flags & _BACKEND_DRAINED) == bool(busy & _BACKEND)
        ):
          fail(f"contradictory closure or premature finish/reuse at edge {edge} ctx{slot}")
        if uint(item, "late_delta", 5) or uint(item, "late_count", 32):
          fail("unscheduled old-generation response on a cold run")
        if flags & _FAIL:
          self.freeze.setdefault(slot, edge)
        if slot not in tasks and (
          busy & (_PHYSICAL | _OLD | _LEDGER | _W6)
          or flags & (_ADVANCE | _ACTIVE | _ACCEPTED | _CANCELLING | _ARMED | _PARK | _WAKE | _WAKE_FAIL)
        ):
          fail("unowned resource or cancellation")
      if mask != 3:
        _missing(f"missing dense Context state at edge {edge}")
    if not require_cancel:
      if any(self.bus[k] for k in ("task_abort", "isolate", "reject")):
        fail("unexpected abort, rejection or isolation in a successful window")
      # A half-open comparison bound only: never presented as a cancel event.
      self.freeze = dict.fromkeys(tasks, self.last + 1)
    elif self.freeze.keys() != tasks.keys():
      fail("missing or foreign physical fail-stop")

  def state(self, slot: int, edge: int) -> dict:
    return self.states[slot][edge - self.first]

  def by_task(self, stage: str, ctx: int) -> list[tuple[int, dict]]:
    return [(e, d) for e, d in self.bus[stage] if d["owner"]["ctx_slot"] == ctx]


def _lifecycle(trace: _Trace, frames: dict | None, task: dict, *, fault: bool) -> dict:
  """Check endpoint storage and egress. U4 additionally journals both directions of the link."""
  owner = task["owner"]
  ctx, gen = owner["ctx_slot"], owner["ctx_generation"]
  key = owner["task_key"]
  start, _ = _one(trace.by_task("task_start", ctx), "Task START")
  drain, evidence = _one(trace.by_task("task_drain", ctx), "Task DRAIN")
  retire, _ = _one(trace.by_task("task_retire", ctx), "Task RETIRE")
  finish, result = _one(trace.by_task("task_finish", ctx), "Task FINISH")
  clear, _ = _one(trace.by_task("task_clear", ctx), "endpoint credit clear")
  physical, released = _one(
    [(e, r) for e, r in trace.bus["retired"] if r["ctx_slot"] == ctx], "physical RETIRE"
  )
  sequence = uint(evidence, "drain_seq")
  cancelled = trace.freeze[ctx] <= trace.last
  outcome = ("ERROR" if fault else "RESET") if cancelled else "DONE"
  status = wire.ENUMS["task_terminal"].index(outcome)
  abort, ref = trace.last + 1, 0
  if cancelled:
    abort, error = _one(trace.by_task("task_abort", ctx), "Task abort")
    ref = uint(error, "first_fault_ref")
    if uint(error, "status", 2) != status or not start < abort <= drain:
      fail("Task abort order or status mismatch")
  if (
    not sequence
    or uint(result, "status", 2) != status
    or uint(result, "first_fault_ref") != ref
    or ref != 0
    or not all(uint(evidence, k, 1) for k in ("exec_drained", "no_old_inflight", "region_ended"))
    or not all(uint(result, k, 1) for k in ("local_reclaimed", "w4_closed"))
    or released != {"stage": "retired", **_context(owner), "frame_generation": task["frame_generation"]}
    or not trace.state(ctx, drain)["flags"] & _FINISH
    or trace.state(ctx, finish)["busy"] & ~_OLD
  ):
    fail("Task error identity, retirement or closure evidence mismatch")
  fire = []
  messages = trace.by_task("task_msg", ctx)
  for completion, kind in enumerate(("RETIRE_READY", "TASK_COMPLETION")):
    offers = [(e, r) for e, r in messages if uint(r, "completion", 1) == completion]
    sent = _one([e for e, r in offers if uint(r, "fire", 1)], kind)
    for index, (edge, record) in enumerate(offers):
      if (
        edge != sent + 1 - len(offers) + index
        or uint(record, "drain_seq") != sequence
        or uint(record, "status", 2) != (status if completion else 0)
        or uint(record, "first_fault_ref") != (ref if completion else 0)
      ):
        fail("held Task terminal disappeared or changed")
    if frames is None:
      fire.append((sent, sent))
      continue
    frame = _one([f for f in frames[kind] if _ticket_matches(f.fields, owner)], f"wire {kind}")
    fields = (
      {"status": wire.ENUMS["task_terminal"][status], "first_fault_ref": ref}
      if completion
      else _context(owner) | {"drain_evidence_seq": sequence}
    )
    if frame.fields != key | fields or frame.edge < sent:
      fail("endpoint offer disagrees with Task wire receipt")
    fire.append((sent, frame.edge))
  if frames is not None:
    auth = _one([f for f in frames["RETIRE"] if _ticket_matches(f.fields, owner)], "wire RETIRE")
    if (
      auth.fields != key | _context(owner) | {"tile_id": 0, "arena_alloc_gen": task["frame_generation"]}
      or not fire[0][1] < auth.edge < physical
    ):
      fail("premature or unowned Task drain, retire, completion or credit clear")
  if (
    not start < drain < fire[0][0] <= fire[0][1] < physical <= retire < finish
    or not finish < fire[1][0] <= fire[1][1] < clear < trace.last
    or (cancelled and not start < trace.freeze[ctx] <= drain)
  ):
    fail("premature or unowned Task drain, retire, completion or credit clear")
  previous = None
  advances = []
  # The cold START has no prior occupant. Once canceled, W2 may not
  # retire a prefix to make credit look balanced: the physical partition
  # holds its occupancy through the exact isolation edge, then empties.
  capacity = uint(trace.state(ctx, start), "rob_space", 5)
  isolation = None
  for edge, state in enumerate(trace.states[ctx], trace.first):
    flags = state["flags"]
    core = uint(state, "core_generation", 16)
    space = uint(state, "rob_space", 5)
    if not capacity or space > capacity or (flags & _BACKEND_DRAINED and space != capacity):
      fail("backend drained with occupied scalar ROB")
    if flags & _SCALAR_ISOLATE:
      if isolation is not None or not trace.freeze[ctx] <= edge < drain:
        fail("duplicate or misattributed scalar isolation")
      isolation = edge
    if trace.freeze[ctx] < edge and previous is not None:
      expected_space = capacity if previous["flags"] & _SCALAR_ISOLATE else previous["rob_space"]
      if space != expected_space:
        fail("canceled ROB credit changed without matching isolation")
    if previous is not None:
      expected = previous["core_generation"] + int(bool(previous["flags"] & _ADVANCE))
      if core != expected:
        fail("generation changed without a single authorized advance")
    if flags & _ADVANCE:
      if not flags & _REUSE or not flags & _ACCEPTED or core >= gen or edge >= abort:
        fail("generation advance with live old owner or unapproved target")
      advances.append(edge)
    if (
      bool(flags & _ACTIVE) != (start < edge <= fire[1][0])
      or bool(flags & _ABORTED) != (abort < edge <= fire[1][0])
      or bool(state["busy"] & _OLD) != (drain < edge <= clear)
      or (start <= edge <= clear
      and uint(state, "ctx_generation") != gen)
      or (trace.freeze[ctx] <= edge <= drain
      and not flags & _CANCELLING)
      or (abort < edge <= drain
      and not flags & _CANCEL)
      or (edge > clear
      and (state["busy"] or flags & (_ACCEPTED | _LIVE | _ARMED | _PARK | _WAKE | _WAKE_FAIL)))
    ):
      fail(f"Task lifetime, sticky failure or old endpoint credit mismatch at edge {edge}")
    previous = state
  return {
    "owner": owner,
    "start": start,
    "advance": advances,
    **(
      {
        "abort": abort,
        "freeze": trace.freeze[ctx],
        "scalar_isolation": isolation,
        "canceled_entries": capacity - trace.state(ctx, trace.freeze[ctx])["rob_space"],
      }
      if cancelled
      else {}
    ),
    "drain": drain,
    "drain_seq": sequence,
    "retire_ready": fire[0][1],
    "retire": retire,
    "finish": finish,
    "task_completion": fire[1][1],
    "status": wire.ENUMS["task_terminal"][status],
    "clear": clear,
  }


def _event_key(item: dict) -> tuple:
  return tuple(uint(item, key) for key in _KEY)


def _w6(
  trace: _Trace,
  wait_retirements: Iterable[tuple[int, int, int]],
  actions: list[dict],
  stream: bool,
  common: list[dict],
) -> list[tuple[int, bool]]:
  """Join offer, transport and storage. Return each retired WAIT's own release in retirement order."""
  keys = {}
  alloc, stored, phase, bank = [], [], [], []
  for a in actions:
    ctx = a["owner"]["ctx_slot"]
    fields = {
      **_context(a["owner"]),
      "tile_id": 0,
      "scope": 0,
      "logical_slot": a["logical_slot"],
      "frame_generation": a["frame_generation"],
      "incarnation": a["incarnation"],
    }
    key = _event_key(fields)
    if key in keys:
      fail("alloc: two actions alias the same W6 event key")
    keys[key] = a
    payload = fields | {"producer": _PRODUCER, "move_key": a["move_key"]}
    kind = 1 if a["stage"] == "submit" else 3
    alloc.append((a["accepted"], payload | {"stage": "alloc", "kind": kind}))
    ok = a["published"] < trace.freeze[ctx]
    if ok != (a["terminal_state"] == "done"):
      fail("success after cancellation or failure before physical cancellation")
    result = payload | {"status": 1 if ok else 2, "error_code": 0 if ok else 11}
    stored.append((a["published"], result | {"stage": "w6", "apply": 1, "source_mask": 1}))
    if a["stage"] == "chain_open":
      bank.append((a["published"], {"stage": "bank_release", "move_key": a["move_key"]}))
    elif a["stage"] == "phase_open":
      phase.append(
        (
          a["published"],
          {"stage": "phase_ack", **_context(a["owner"]), "phase_generation": a["grant_generation"]},
        )
      )
  for stage, expected in (("alloc", alloc), ("w6", stored), ("bank_release", bank), ("phase_ack", phase)):
    if canonical(trace.bus[stage]) != canonical(sorted(expected, key=lambda pair: pair[0])):
      fail(f"{stage}: missing, duplicate, mis-keyed or premature receipt")
  transfers = []
  held = None
  for edge, offer in trace.bus["offer"]:
    if (
      uint(offer, "refused", 1)
      or uint(offer, "collision", 1)
      or uint(offer, "stored", 1) != uint(offer, "tx", 1)
    ):
      fail("W6 refused, collided or confused transport with storage")
    payload = {k: v for k, v in offer.items() if k not in ("stage", "tx", "stored", "refused", "collision")}
    original = keys.get(_event_key(offer))
    if (
      not original
      or not original["accepted"] < edge <= original["published"]
      or uint(offer, "move_key", 32) != original["move_key"]
      or uint(offer, "producer") != _PRODUCER
      or uint(offer, "status", 3) != (1 if edge < trace.freeze[offer["ctx_slot"]] else 2)
      or uint(offer, "error_code") != (0 if offer["status"] == 1 else 11)
    ):
      fail("W6 offer has no matching live action or wrong cancellation state")
    if held is not None and (edge, payload) != held:
      # Cancellation revokes an unaccepted success, not the transaction.
      # Allow a different publisher while the revoked owner settles.
      # The full-key allocation and W6 joins above still require that exact
      # transaction to publish its unique error before the window closes.
      cut, old = held
      if cut != trace.freeze[old["ctx_slot"]] or old["status"] != 1 or edge < cut:
        fail("backpressured W6 offer changed or disappeared")
    if offer["tx"]:
      held = None
      transfers.append((edge, payload | {"stage": "w6", "apply": 1, "source_mask": 1}))
    else:
      held = edge + 1, payload
  if held is not None or canonical(transfers) != canonical(trace.bus["w6"]):
    fail("W6 transport and exact applied completion disagree")
  waits: dict[tuple, tuple[int, bool]] = {}
  releases: dict[tuple, tuple[int, bool]] = {}
  for edge, item in trace.bus["wait"]:
    key = _event_key(item)
    source = keys.get(key)
    park = uint(item, "park", 1)
    if (
      not source
      or key in waits
      or not source["accepted"] < edge < trace.freeze[key[1]]
      or park != int(edge < source["published"])
      or uint(item, "ok", 1) == park
      or uint(item, "fail", 1)
    ):
      fail("foreign, repeated or premature WAIT")
    waits[key] = edge, bool(park)
  for edge, item in trace.bus["wait_release"]:
    key = _event_key(item)
    ok = bool(uint(item, "ok", 1))
    if key not in waits or key in releases:
      fail("cross-generation or duplicate waiter release")
    start, parked = waits[key]
    a = keys[key]
    if (
      edge < start
      or (edge > start) != parked
      or ok != (edge < trace.freeze[key[1]])
      or (not ok and edge != trace.freeze[key[1]])
      or (ok
      and (edge != max(start, a["published"]) or a["terminal_state"] != "done"))
    ):
      fail("successful wake of a canceled or undelivered waiter")
    releases[key] = edge, ok
  if waits.keys() != releases.keys():
    _missing("uncleared waiter reference")
  # Even a fully published event still owns its slot. It cannot be
  # renewed on its WAIT edge, or on the strength of a canceled WAIT.
  previous: dict[tuple[int, int], tuple] = {}
  for key, action in keys.items():
    slot_id = key[1], key[3]
    prior_key = previous.get(slot_id)
    if prior_key is not None:
      release = releases.get(prior_key)
      if (
        release is None
        or not release[1]
        or release[0] >= action["accepted"]
        or key[5] != prior_key[5] + 1
      ):
        fail("W6 event slot renewed before its matching successful WAIT or out of sequence")
    previous[slot_id] = key
  # RSP_PARK retires the WAIT itself. It prevents the *next* issue until
  # release, not retirement of this instruction (W2_04_helper_issue_spec).
  retired: Counter[int] = Counter()
  matched = []
  ordered = {ctx: [k for k in waits if k[1] == ctx] for ctx in trace.freeze}
  for ctx, slot, edge in wait_retirements:
    if ctx not in ordered or retired[ctx] >= len(ordered[ctx]):
      fail("retired WAIT without accepted event")
    key = ordered[ctx][retired[ctx]]
    retired[ctx] += 1
    if key[3] != slot or waits[key][0] > edge:
      fail("WAIT retirement precedes acceptance or names another event")
    matched.append(releases[key])
  observed = [(r["edge"], e) for r in common for e in r["frontend"] if e["stage"] == "wait_success"]
  expected_waits = [
    (
      edge,
      {
        "stage": "wait_success",
        "ctx_slot": key[1],
        "ctx_generation": key[2],
        "logical_slot": key[3],
        "frame_generation": key[4],
        "incarnation": key[5],
      },
    )
    for key, (edge, ok) in releases.items()
    if ok and stream
  ]
  if observed != expected_waits:
    fail("stream WAIT differs from real W6 release")
  for ctx, freeze in trace.freeze.items():
    if freeze > trace.last and (
      retired[ctx] != len(ordered[ctx]) or any(k not in waits for k in keys if k[1] == ctx)
    ):
      _missing("successful Task without all declared WAIT retirements")
    intervals = [
      (start, releases[k][0], releases[k][1])
      for k, (start, parked) in waits.items()
      if k[1] == ctx and parked
    ]
    # A Context has only one parked WAIT register.
    for before, after in pairwise(ordered[ctx]):
      if releases[before][0] >= waits[after][0]:
        fail("second WAIT issued before parked WAIT release")
    for edge, state in enumerate(trace.states[ctx], trace.first):
      flags = state["flags"]
      parked = any(start < edge <= end for start, end, _ in intervals)
      waking = any(edge == end and ok for _, end, ok in intervals)
      if (
        bool(flags & _PARK) != parked
        or bool(flags & _ARMED) != parked
        or bool(flags & _WAKE) != waking
        or flags & _WAKE_FAIL
      ):
        fail(f"parked WAIT vanished or received a spurious wake at edge {edge} ctx{ctx}")
      if parked:
        tile = common[edge - trace.first]
        if any(
          e["stage"] in ("submit", "phase_open", "chain_open") and e["owner"]["ctx_slot"] == ctx
          for e in tile["transport"]
        ) or any(e["stage"] == "e2" and e["ctx_slot"] == ctx for e in tile["frontend"]):
          fail("new issue before parked WAIT release")
    for key, a in keys.items():
      if key[1] != ctx:
        continue
      end = max(a["published"], min(releases.get(key, (freeze, False))[0], freeze))
      if any(not (trace.state(ctx, e)["busy"] & _W6) for e in range(a["accepted"] + 1, end + 1)):
        fail("W6 reservation vanished before settlement")
  return matched


def _chain_fences(trace: _Trace, chains: dict[int, Chain], reports: dict) -> None:
  seen = set()
  for edge, item in trace.bus["sf"]:
    chain = chains.get(uint(item, "move_key", 32))
    if (
      not chain
      or chain.entry["move_key"] in seen
      or not chain.entry["accepted"] < edge < chain.entry["published"]
    ):
      fail("unowned, repeated or premature E_sf")
    seen.add(chain.entry["move_key"])
    b = chain.binding
    ctx = b.grant.context.ctx_slot
    abort = edge >= trace.freeze[ctx]
    state = trace.state(ctx, edge)
    if (
      item
      != {
        "stage": "sf",
        "ctx_slot": ctx,
        "ctx_generation": b.grant.context.ctx_generation,
        "phase_generation": b.grant.phase_generation,
        "logical_chain": b.chain,
        "logical_slot": b.logical_slot,
        "am_bank": b.bank,
        "instance_mask": 1 << b.instance,
        "move_key": chain.entry["move_key"],
        "abort": int(abort),
      }
      or state["busy"] & (_PHYSICAL if abort else _PHYSICAL & ~_OPERAND)
      or not state["flags"] & _END_DRAIN
      or not state["flags"] & _ENGINE_CLOSED
    ):
      fail("E_sf with stale identity or outstanding owner work")
    if chain.ended and chain.ended != edge:
      fail("E_sf differs from the measured END edge")
    chain.ended = edge
  if seen != chains.keys():
    _missing("chain missing E_sf")
  for ctx, report in reports.items():
    held = [ch for ch in chains.values() if ch.binding.grant.context.ctx_slot == ctx]
    if not held:
      _missing("chain missing E_sf")
    released = max(ch.entry["published"] for ch in held)
    if released >= report["drain"] or (trace.freeze[ctx] <= trace.last and released < trace.freeze[ctx]):
      fail("missing timely terminal for a live chain")
    report["released"] = released
    report["chains"] = []
    for ch in held:
      published = ch.entry["published"]
      if published >= trace.freeze[ctx] and trace.state(ctx, published)["busy"] & _PHYSICAL:
        fail("E_ft with unsettled physical work")
      report["chains"].append(
        {
          "instance": ch.binding.instance,
          "bank": ch.binding.bank,
          "chain": ch.binding.chain,
          "move_key": ch.entry["move_key"],
          "open": ch.entry["accepted"],
          "sf": ch.ended,
          "stored": published,
          "outcome": ch.entry["terminal_state"],
        }
      )


def check_success(
  common: list[dict],
  phases: dict[int, Phase],
  admissions: list[dict],
  actions: list[dict],
  progress: dict,
  *,
  previous: dict[int, dict] | None = None,
) -> dict:
  """Join a fully replayed program to the same W6 and endpoint gates as a canceled prefix."""
  tasks = {owner_key(t["owner"])[1]: t for t in admissions}
  trace = _Trace(common, tasks, require_cancel=False)
  waits = ((ctx, slot, w["retired"]) for ctx, p in phases.items() for slot, w in p.waits.items())
  _w6(trace, waits, actions, any(p.stream for p in phases.values()), common)
  if len(trace.bus["stop"]) != len(tasks) or len(trace.bus["retired"]) != len(tasks):
    fail("missing or duplicate STOP/retirement evidence")
  closed = {ctx: _lifecycle(trace, None, task, fault=False) for ctx, task in tasks.items()}
  chains = {c.entry["move_key"]: c for p in phases.values() for c in p.chains.values()}
  _chain_fences(trace, chains, closed)
  for ctx, phase in phases.items():
    report = closed[ctx]
    stop, record = _one([(e, r) for e, r in trace.bus["stop"] if r["ctx_slot"] == ctx], "STOP retirement")
    if (
      record["ctx_generation"] != phase.grant.context.ctx_generation
      or uint(record, "op_seq", 32) + 1 != sum(progress[ctx]["effective_forms"].values())
      or stop != phase.stop_retired
      or not report["released"] == phase.released < stop < report["drain"]
    ):
      fail("STOP differs from authentic retirement or precedes its W6 release")
    # The visible flop outlives endpoint credit clear. A reused slot must retain
    # exactly its predecessor's visible bit through core_entry_start_valid, then
    # clear it on the next sample; it cannot stand in for this Task's store.
    carried_until = 0
    if previous is not None:
      old = previous[ctx]
      head = trace.states[ctx][0]
      if (
        old["busy"]
        or not old["flags"] & _VISIBLE
        or not old["flags"] & _REUSE
        or old["core_generation"] != old["ctx_generation"]
        or old["core_generation"] != head["core_generation"]
        or old["core_generation"] + 1 != phase.grant.context.ctx_generation
      ):
        fail("reused Context without a closed, consecutive predecessor")
      carried_until = _one(
        [t["edge"] for t in common for e in t["entries"] if e["owner"] == tasks[ctx]["owner"]],
        "reused core entry",
      )
      if not report["start"] <= carried_until < stop:
        fail("entry outside the reused Task")
    visible = None
    for edge, state in enumerate(trace.states[ctx], trace.first):
      flags = state["flags"]
      if flags & _STOP and edge <= stop:
        fail("STOP evidence before retirement")
      if edge <= carried_until:
        if not flags & _VISIBLE:
          fail("previous final-store evidence disappeared before core entry")
        continue
      if flags & _VISIBLE and visible is None:
        visible = edge
      if flags & _VISIBLE and edge <= stop:
        fail("premature final-store evidence")
      if state["matrix_count"] and edge >= phase.released:
        fail("unsettled matrix work at phase release")
    if visible is None or visible > report["drain"]:
      fail("missing final-store evidence")
    report.update(stop=stop, visible=visible)
  return closed
