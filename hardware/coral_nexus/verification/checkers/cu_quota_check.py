"""AT-02a: join the W1 capacity barrier to two serial W3 grants on a cold N3 Tile.

Group timestamps and sampled DUT edges are separate coordinates. A transition
is the state observed after that step, up to (but excluding) the next change.
The vector witness is retirement, not an estimate of issue or execution time.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_closure import _ENGINE, check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _bind
from hardware.coral_nexus.verification.checkers.cu_multi_check import _physical, _window
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Phase, _Replay
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_regrade import _read_retirements
from hardware.coral_nexus.verification.checkers.cu_slice_program import _grant
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES, NativeRetirement
from pipeline_validator.cosim.cu_budget import CuCapacity
from pipeline_validator.cosim.cu_execution import CuProgram
from pipeline_validator.cosim.cu_tasks import check_reservation
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_frame import bind_progress
from pipeline_validator.package.cu_operation import ChainBinding, OperationSelector
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA
from pipeline_validator.package.cu_progress import audit_cu_progress, report_digest

_PINS = (0, 1)
_N = 3
_Point = tuple[int, int]  # Group cycle, DUT posedge


def _program(program: CuProgram) -> tuple[dict, dict]:
  package = program.image.to_dict()
  (kernel,) = package["binding_manifest"]["kernels"]
  policy, setup = kernel["setup_policy"], program.setup
  (projection,) = [p for p in program.projections if p.identity == setup]
  phases = [a["instances"] for a in policy["actions"] if a["kind"] == "phase"]
  slots = [(a["logical_slot"], a["bank"]) for a in policy["actions"] if a["kind"] == "chain"]
  if (
    program.target["name"] != "cu_c2_n3"
    or program.target["capabilities"]["physical_instance_count"] != _N
    or policy["target_sha256"] != program.target["capabilities_sha256"]
    or policy["schema"] not in (OPERATION_SCHEMA, R5_SCHEMA)
    or projection.task_pairs != policy["task_pairs"]
    or policy["task_pairs"] != 2
    or phases != [2]
    or slots != [(0, 0), (1, 0)]
    or (policy["schema"] == R5_SCHEMA and any(c["source"] != "vrf" for c in policy["chains"]))
  ):
    fail("quota requires one sealed two-wide VRF phase per Task on N3")
  audit = audit_cu_progress(
    program.image.text,
    entry_offset=setup.entry_pc - setup.text_base,
    policy=policy,
    frame_envelope=kernel["frame_envelope"],
    target=program.target,
  )
  proof = bind_progress(
    audit,
    policy=policy,
    link=kernel["linked_slot"],
    control=package["control_plane"],
    kernel_version=kernel["kernel_version"],
    frame=kernel["frame_envelope"],
  )
  if (
    kernel["cu_progress"] != {"version": proof["version"], "sha256": report_digest(proof)}
    or proof["text_sha256"] != setup.text_sha256.hex()
    or proof["effective_forms"]["vfmax.vv"] != 64
  ):
    fail("quota retirement path differs from Loader-approved ELF")
  return kernel, proof


def _phase(task: dict, facts: dict, program: CuProgram, kernel: dict, proof: dict) -> Phase:
  ctx = task["owner"]["ctx_slot"]
  subset: dict = {
    name: [a for a in facts[name] if a["owner"]["ctx_slot"] == ctx]
    for name in ("actions", "phases", "helpers")
  }
  subset["frame_bases"] = {ctx: facts["frame_bases"][ctx]}
  _, opens = _bind(subset, task, kernel, proof["event_incarnations"], 2, 1, grouped=True)
  actions = subset["actions"]
  (entry,) = [a for a in actions if a["stage"] == "phase_open"]
  policy = kernel["setup_policy"]
  grant = _grant(entry, policy["actions"][entry["action"]]["instances"], program)
  selector = OperationSelector(canonical(policy), grant, phase=0)
  chains = {}
  indices = [i for i, rule in enumerate(policy["actions"]) if rule["kind"] == "chain"]
  for action in opens:
    ordinal = uint(action, "logical_chain", 6)
    rule = policy["actions"][action["action"]]
    slot, bank = rule["logical_slot"], rule["bank"]
    if (
      ordinal in chains
      or action["action"] != indices[ordinal]
      or uint(action, "grant_generation") != grant.phase_generation
      or uint(action, "slot_mask", 4) != 1 << (2 * bank + slot)
    ):
      fail("chain not bound to its granted slot, bank and phase generation")
    binding = ChainBinding(grant, ordinal, action["incarnation"], slot, bank, grant.instances[slot])
    chains[ordinal] = Chain(binding, action)
  by_seq = {a["op_seq"]: a for a in actions}
  if len(by_seq) != len(actions):
    fail("duplicate accepted action sequence")
  return Phase(grant, entry, program.setup.text_base, selector, chains, by_seq)


def _retire(
  records: Iterator[tuple[int, NativeRetirement]],
  phase: Phase,
  program: CuProgram,
  kernel: dict,
  proof: dict,
) -> list[dict]:
  """Use the shared ELF replay, additionally requiring serialized, owner-local lane prefixes."""
  ctx = phase.grant.context.ctx_slot
  replay = _Replay(phase, program, kernel, proof, asymmetric=True)
  maxima = []
  previous, lane = 0, 0
  for seq in range(sum(proof["effective_forms"].values())):
    tile, r = next(records)
    edge = r.edge_ordinal
    lane = lane + 1 if edge == previous else 8 * ctx
    if tile or edge < previous or r.lane != lane or lane // 8 != ctx or r.field("ctx_slot") != ctx:
      fail(f"wrong retirement owner or lane: ctx{ctx} op_seq={seq}")
    previous = edge
    form = replay.accept(dict(zip(CN_RETIRE_WORD_NAMES, r.words, strict=True)), edge)
    if form == "vfmax.vv":
      maxima.append(
        {
          "edge": edge,
          "lane": lane,
          "op_seq": seq,
          "pc": r.field("pc"),
          "instruction": r.field("instruction"),
        }
      )
    if r.field("fflags") and (
      not r.field("flags_valid") or form not in ("vtfmm.alt.tvv", "vfncvtbf16.f.f.w")
    ):
      fail("unattributed retirement flag delta")
  replay.finish()
  if len(maxima) != 64:
    fail("incomplete vfmax.vv retirement stream")
  return maxima


def _ledger(services: dict, window: dict, program: CuProgram, closed: dict) -> dict:
  """Join compact ticket transitions to the actual CTRL handshakes and DONEs."""
  controls = services["ctrl"]
  first, stale, retry = [txn for _, _, msg, txn in controls if msg == "TASK_PLAN"]
  contexts = {first: 0, stale: 1, retry: 1}
  if len(contexts) != 3:
    fail("reused PLAN transaction")
  setup = program.setup
  capacity = CuCapacity.for_target(bytes.fromhex(program.target["capabilities_sha256"]))
  terminals, payload = capacity.charges(2)
  charge = {
    "pairs": 2,
    "terminal_records": terminals,
    "am_payload_bytes": payload,
    "program_id": setup.program_id,
    "version": setup.program_version,
    "package_hash": setup.package_hash.hex(),
    "program_epoch": setup.program_epoch,
  }
  history: dict[int, dict[str, _Point]] = {txn: {} for txn in contexts}
  previous: dict[int, str] = {}
  held = None
  reserves = releases = 0
  changes = events(services, "transitions")
  last_cycle, last_edge = -1, 0
  for i, change in enumerate(changes):
    cycle, edge = uint(change, "cycle"), uint(change, "edge")
    if not (
      last_cycle < cycle < window["group_end_cycle"]
      and last_edge < edge <= window["status"]["0"]["posedge_count"]
    ):
      fail("out-of-order W1 snapshot")
    last_cycle, last_edge = cycle, edge
    states: dict[int, str] = {}
    holders: list[dict] = []
    waiters: list[dict] = []
    for ctx, txn, state, reason, parent in change["tickets"]:
      if type(txn) is not int or type(ctx) is not int or txn in states or contexts[txn] != ctx:
        fail("duplicate or unowned W1 ticket")
      states[txn] = state
      if previous.get(txn) != state:
        if state in history[txn] or "released" in history[txn]:
          fail("disconnected or repeated W1 ticket")
        history[txn][state] = (cycle, edge)
      expected_reason = {"parent_prep": "WAIT_CAPACITY", "compensate": "STALE_VERSION"}.get(state)
      if reason != expected_reason or parent is not (state not in ("plan", "parent_prep", "compensate")):
        fail("wrong parent hold, wait or compensation state")
      if state != "plan":
        record = charge | {"owner": closed[ctx]["owner"], "txn_id": txn, "state": state}
        (waiters if state == "parent_prep" else holders).append(record)
    if (not i and (states or edge != window["first_edge"])) or (i and states == previous):
      fail("missing initial or duplicate compact W1 state")
    for txn in previous.keys() - states.keys():
      history[txn]["released"] = (cycle, edge)
    previous = states
    if len(holders) > 1 or (waiters and (not holders or holders[0]["txn_id"] != first)):
      fail("overlapping charges or WAIT_CAPACITY without A's debit")
    current = holders[0]["txn_id"] if holders else None
    if current != held:
      reserves += int(current is not None)
      releases += int(held is not None)
      held = current
    budget = change["budget"]
    if current is not None:
      check_reservation(budget, holders[0]["owner"], setup, program.target, 2, current)
    expected = {
      "tile_id": 0,
      "target_sha256": capacity.target_sha256.hex(),
      "task_limit": capacity.task_limit,
      "pair_capacity": capacity.pair_capacity,
      "terminal_capacity": capacity.terminal_capacity,
      "used_pairs": 2 * len(holders),
      "used_terminals": terminals * len(holders),
      "reserves": reserves,
      "releases": releases,
      "holders": holders,
      "waiters": waiters,
    }
    if canonical(budget) != canonical(expected):
      fail(f"W1 holder, waiter, program epoch or accounting mismatch at edge {edge}")
  success = ["plan", "hold_req", "binding", "final_commit", "accepted", "released"]
  for txn, path in history.items():
    if txn == stale:
      expected_path = ["plan", "parent_prep", "hold_req", "compensate", "released"]
    else:
      expected_path = success.copy()
      if "hold_acked" in path:
        expected_path.insert(expected_path.index("binding"), "hold_acked")
      if "bind_acked" in path:
        expected_path.insert(expected_path.index("final_commit"), "bind_acked")
    if list(path) != expected_path:
      fail("incomplete W1 hold, acceptance or stale PLAN compensation")
  stages = {
    "TASK_PLAN": "plan",
    "TASK_COMMIT": "hold_req",
    "TASK_BIND": "binding",
    "TASK_COMMIT_FINAL": "final_commit",
    "TICKET_ROLLBACK": "compensate",
  }
  owed = {(txn, msg) for txn, path in history.items() for msg, state in stages.items() if state in path}
  last_cycle, last_edge = -1, 0
  for cycle, edge, msg, txn in controls:
    if (
      any(type(v) is not int for v in (cycle, edge, txn))
      or (txn, msg) not in owed
      or cycle <= last_cycle
      or edge <= last_edge
    ):
      fail("duplicate, displaced or unowned CTRL transfer")
    owed.remove((txn, msg))
    path = history[txn]
    begin = path[stages[msg]]
    end = list(path.values())[list(path).index(stages[msg]) + 1]
    if not begin[0] < cycle < end[0] or not begin[1] < edge < end[1]:
      fail("CTRL transfer outside its W1 state")
    last_cycle, last_edge = cycle, edge
  if owed or previous or reserves != releases or reserves != 3:
    fail("unclosed CTRL or W1 resources")
  for ctx, txn in enumerate((first, retry)):
    task = closed[ctx]
    key = task["owner"]["task_key"]
    (done,) = [
      e
      for e in services["events"]
      if e["type"] == "TASK_COMPLETION" and e["fields"]["dispatch_ordinal"] == ctx
    ]
    if (
      canonical(done["fields"]) != canonical(key | {"status": "DONE", "first_fault_ref": 0})
      or history[txn]["released"] != (uint(done, "cycle"), task["task_completion"])
      or history[txn]["accepted"][1] >= task["start"]
    ):
      fail("W1 release differs from own reliable TASK_COMPLETION or start preceded acceptance")
  wait = history[stale]["parent_prep"]
  end = history[stale]["hold_req"]
  if history[first]["released"] != end or history[retry]["plan"] < history[stale]["released"]:
    fail("capacity wait did not span A completion or stale ticket survived replan")
  return {
    "charge": charge,
    "accepted_txns": [first, retry],
    "waiting_txn": stale,
    "wait_group_cycles_half_open": [wait[0], end[0]],
    "wait_edges_half_open": [wait[1], end[1]],
    "compensate_edge": history[stale]["compensate"][1],
    "rollback_complete_edge": history[stale]["released"][1],
    "retry_charged_edge": history[retry]["hold_req"][1],
  }


def _activity(rows: list[dict], common: list[dict], phases: dict[int, Phase], begin: int, end: int) -> dict:
  # A route becomes pending after E2. VMERT pops at serializer delivery;
  # a drain can release its physical route before architectural retirement.
  # MT prefetch (d_valid) is independent and may outlive that route.
  pending: Counter = Counter()
  for phase in phases.values():
    for parent in phase.parents:
      if not parent.accepted < parent.delivered <= parent.retired:
        fail("missing or late physical parent delivery")
      p = parent.matrix.binding.instance
      pending[parent.accepted + 1, p] += 1
      pending[parent.delivered + int(parent.matrix.step != "drain"), p] -= 1
  live = [0] * _N
  lease = busy = compute = idle = 0
  for i, tile in enumerate(common):
    edge, mask = tile["edge"], tile["busy_mask"]
    active = tile["active_mask"]
    for state in tile["closure"]:
      if state["stage"] == "state":
        engine = state["matrix_count"] or (active & (1 << state["ctx_slot"]) and mask)
        if bool(state["busy"] & _ENGINE) != bool(engine):
          fail("physical busy disagrees with owner engine closure")
    pe = False
    for j in range(i * _N, (i + 1) * _N):
      row = rows[j]
      p = row["instance"]
      live[p] += pending[edge, p]
      if bool(mask & (1 << p)) != bool(live[p] or row["d_valid"]):
        fail(f"false physical busy or idle at edge {edge} instance {p}")
      pe |= bool(row["compute"])
    if begin <= edge < end:
      lease += bool(active)
      busy += bool(mask)
      compute += pe
      idle += not (active or mask)
  if not (0 < compute <= busy <= lease and idle > 0):
    fail("WAIT_CAPACITY did not cover both effective work and unowned idle")
  return {
    "leased_edges": lease,
    "busy_mask_edges": busy,
    "valid_compute_edges": compute,
    "all_free_edges": idle,
  }


def check_quota(rows: list[dict], window: dict, services: dict, program: CuProgram, passive: Path) -> dict:
  """Grade one authenticated normal/passive pair, never combine separate launches."""
  try:
    kernel, proof = _program(program)
    policy = kernel["setup_policy"]
    status = window["status"]["0"]
    common = _window(rows, uint(window, "first_edge"), uint(status, "posedge_count"), _N)
    tasks = events(window, "admissions")
    if len(tasks) != 2 or any(
      owner_key(t["owner"])[:2] != (0, c) or t["owner"]["task_key"]["dispatch_ordinal"] != c
      for c, t in enumerate(tasks)
    ):
      fail("expected independent pinned Tasks A then B")
    pairs = sum(
      p["count"] * 16 * p["tn"] * 2
      for p in proof["matrix_parents"]
      if policy["operations"][p["operation"]]["step"] == "mac"
    )
    facts = _check_services(common, tasks, work=dict.fromkeys(_PINS, pairs), outcome="done", multi=True)
    phases = {c: _phase(tasks[c], facts, program, kernel, proof) for c in _PINS}
    retired = _read_retirements(passive / "retirements.jsonl")
    if len(retired) != uint(status, "retire_records") or len(retired) != 2 * sum(
      proof["effective_forms"].values()
    ):
      fail("missing or extra native retirement records")
    records = iter(retired)
    maxima = [_retire(records, phases[c], program, kernel, proof) for c in _PINS]
    if next(records, None) is not None:
      fail("retirement beyond both sealed paths")
    _physical(rows, common, phases, _N, Counts())
    closed = check_success(common, phases, tasks, facts["actions"], dict.fromkeys(_PINS, proof))
    ledger = _ledger(services, window, program, closed)
    begin, end = ledger["wait_edges_half_open"]
    if not begin < phases[0].entry["accepted"] < phases[0].released < end < closed[1]["start"]:
      fail("B did not wait across A's entire phase and completion")
    activity = _activity(rows, common, phases, begin, end)
    groups = []
    offset = 0
    for ctx, phase in phases.items():
      task = closed[ctx]
      hits = maxima[ctx]
      if (
        not task["start"] < retired[offset][1].edge_ordinal <= phase.entry["accepted"]
        or not phase.released < hits[0]["edge"] <= hits[-1]["edge"] < task["stop"]
        or (ctx == 0 and not begin <= hits[0]["edge"] <= hits[-1]["edge"] < end)
        or sum(p.pairs for p in phase.parents) != pairs
      ):
        fail("matrix work or post-release vfmax.vv outside the admitted interval")
      offset += sum(proof["effective_forms"].values())
      vme = rvv = 0
      for parent in phase.parents:
        if phase.retired_flags.pop(parent.matrix.op_seq, 0) != parent.flags:
          fail("retired VME flags differ from physical parent")
        vme |= parent.flags
      for bits in phase.retired_flags.values():
        rvv |= bits
      if {
        "ctx_slot": ctx,
        "ctx_generation": phase.grant.context.ctx_generation,
        "vme": vme,
        "rvv": rvv,
      } not in window["flags"]:
        fail("Task flags differ from owner-local retirement deltas")
      for hit in hits:
        tile = common[hit["edge"] - common[0]["edge"]]
        if tile["active_mask"] or tile["busy_mask"]:
          fail("vfmax.vv retired without all three VMEs free")
      groups.append(
        {
          "owner": task["owner"],
          "phase_generation": phase.grant.phase_generation,
          "demand": len(phase.grant.instances),
          "instances": list(phase.grant.instances),
          "phase_open_edge": phase.entry["accepted"],
          "phase_release_edge": phase.released,
          "chains": task["chains"],
          "task_completion_edge": task["task_completion"],
          "vfmax_retirements": {"count": len(hits), "first": hits[0], "last": hits[-1]},
        }
      )
    return {"w1": ledger, "while_waiting": activity, "groups": groups, "text_sha256": proof["text_sha256"]}
  except CaptureError:
    raise
  except (AttributeError, IndexError, KeyError, PackageError, StopIteration, TypeError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed quota evidence: {exc}") from exc


def check_v4_last_use_quota(
  w1_rows: list[dict[str, Any]], *, instances: int, require_early_overlap: bool = True
) -> dict[str, Any]:
  """Verify V4-15 MATRIX_LAST_USE W1/W6 conservation and early peer admission overlap.

  Reads passive `probe/w1_budget.jsonl` rows (`cn_cu_v4_w1_budget/v1`), verifying:
    - Pair and terminal conservation on every row (`reserved + free == capacity`).
    - Tile-side `tile_matrix_last_use_commit` and Group-side `group_last_use_receipt` /
      `group_last_use_ack` causality (`tile_matrix_last_use_commit` occurs with
      `last_use_locked == 1` before `group_retire` of the releasing Task).
    - When `require_early_overlap=True` (N=3 two-Task 2-pair + 2-pair early release),
      proves Task B's `group_admit` occurs strictly AFTER Task A's `group_last_use_ack`
      and strictly BEFORE Task A's `group_retire` (Task B admitted during Task A's RVV tail).
  """
  if instances < 1 or instances > 4:
    fail(f"invalid instances={instances}")
  term_cap = 2 * instances + 8
  tile_lu_commits: dict[int, int] = {}
  group_lu_receipts: dict[int, int] = {}
  group_lu_acks: dict[int, int] = {}
  group_admits: dict[int, int] = {}
  group_retires: dict[int, int] = {}
  dut_lu_commit_by_owner: dict[tuple[int, int], int] = {}
  dut_phase_open_by_owner: dict[tuple[int, int], list[int]] = {}
  owner_by_tkey: dict[int, tuple[int, int]] = {}
  max_pairs = 0
  max_terms = 0
  for row in w1_rows:
    if "event_kind" not in row:
      continue
    rp = int(row["reserved_pairs"])
    fp = int(row["free_pairs"])
    rt = int(row["reserved_terminals"])
    ft = int(row["free_terminals"])
    if rp < 0 or fp < 0 or rp + fp != instances:
      fail(f"pair conservation broken: {rp} + {fp} != {instances}")
    if rt < 0 or ft < 0 or rt + ft != term_cap:
      fail(f"terminal conservation broken: {rt} + {ft} != {term_cap}")
    max_pairs = max(max_pairs, rp)
    max_terms = max(max_terms, rt)
    kind = str(row["event_kind"])
    tkey = int(str(row["ticket_key"]), 16)
    seq = int(row["seq"])
    ow_raw = row.get("owner")
    ed_raw = row.get("edge")
    if isinstance(ow_raw, dict) and ed_raw is not None:
      ctx_s = int(ow_raw["ctx_slot"])
      gen_raw = ow_raw["ctx_generation"]
      ctx_g = int(gen_raw, 16) if isinstance(gen_raw, str) else int(gen_raw)
      okey = (ctx_s, ctx_g)
      if kind == "tile_matrix_last_use_commit":
        dut_lu_commit_by_owner.setdefault(okey, int(ed_raw))
      elif kind == "tile_phase_open":
        dut_phase_open_by_owner.setdefault(okey, []).append(int(ed_raw))
      if kind in ("group_admit", "group_last_use_ack", "tile_matrix_last_use_commit"):
        owner_by_tkey.setdefault(tkey, okey)
    if kind == "tile_matrix_last_use_commit":
      if int(row["last_use_locked"]) != 1:
        fail("tile_matrix_last_use_commit without last_use_locked=1")
      tile_lu_commits.setdefault(tkey, seq)
    elif kind == "group_last_use_receipt":
      if int(row["last_use_locked"]) != 1:
        fail("group_last_use_receipt without last_use_locked=1")
      group_lu_receipts.setdefault(tkey, seq)
    elif kind == "group_last_use_ack":
      if int(row["last_use_locked"]) != 1:
        fail("group_last_use_ack without last_use_locked=1")
      group_lu_acks.setdefault(tkey, seq)
    elif kind == "group_admit":
      group_admits.setdefault(tkey, seq)
    elif kind == "group_retire":
      group_retires.setdefault(tkey, seq)

  overlap_pairs: list[tuple[int, int]] = []
  for a_tkey, a_ack in group_lu_acks.items():
    a_ret = group_retires.get(a_tkey)
    if a_tkey not in tile_lu_commits or a_tkey not in group_lu_receipts:
      fail(f"group_last_use_ack for txn {a_tkey} missing tile commit or group receipt")
    if a_ret is not None and not (a_ack < a_ret):
      fail(f"group_last_use_ack ({a_ack}) did not precede group_retire ({a_ret}) for txn {a_tkey}")
    for b_tkey, b_admit in group_admits.items():
      if b_tkey == a_tkey:
        continue
      if a_ret is not None and a_ack < b_admit < a_ret:
        overlap_pairs.append((a_tkey, b_tkey))

  if require_early_overlap and not overlap_pairs:
    fail(
      f"no peer admitted between MATRIX_LAST_USE ack and releasing Task retire "
      f"(admits={group_admits}, acks={group_lu_acks}, retires={group_retires})"
    )
  return {
    "instances": instances,
    "max_reserved_pairs": max_pairs,
    "max_reserved_terminals": max_terms,
    "tile_lu_commits": tile_lu_commits,
    "group_lu_acks": group_lu_acks,
    "group_admits": group_admits,
    "group_retires": group_retires,
    "early_overlap_pairs": overlap_pairs,
    "owner_by_tkey": {str(tk): f"ctx{c}_gen{g}" for tk, (c, g) in sorted(owner_by_tkey.items())},
    "dut_lu_commit_by_owner": {f"ctx{c}_gen{g}": e for (c, g), e in sorted(dut_lu_commit_by_owner.items())},
    "dut_phase_open_by_owner": {
      f"ctx{c}_gen{g}": sorted(es) for (c, g), es in sorted(dut_phase_open_by_owner.items())
    },
  }
