"""Join a linked R5 preload proof to real grants, retired producers and W4 responses.

No operand or PE tap participates in deriving the expected row payloads or parents.
"""

from __future__ import annotations

import struct
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_edges_check import events, fail, owner_key, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent, decode_tss
from pipeline_validator.cosim.cu_schedule import global_name
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant
from pipeline_validator.package.cu_progress import _PARENTS, _form

if TYPE_CHECKING:
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.cu_execution import CuProgram


@dataclass(slots=True)
class Load:
  side: int
  row: int
  register: int
  seq: int
  move: int
  closed: int
  width: int
  words: tuple[int, ...]
  final: bool = False
  written: int = 0


@dataclass(slots=True)
class Slice:
  proof: dict
  chain: Chain
  loads: dict[tuple[int, int], Load] = field(default_factory=dict)
  steps: list[Parent] = field(default_factory=list)
  generation: int = 0
  released: int = 0
  fires: int = 0
  consumed: int = 0


@dataclass(slots=True)
class Plan:
  grants: list[tuple[dict, PhaseGrant]] = field(default_factory=list)
  chains: list[Chain] = field(default_factory=list)
  parents: dict[tuple[int, int, int], Parent] = field(default_factory=dict)
  drain_lanes: dict[tuple[int, int, int], int] = field(default_factory=dict)
  slices: dict[int, list[Slice]] = field(default_factory=dict)  # chain transaction -> slices
  fills: dict[int, tuple[Slice, Load]] = field(default_factory=dict)  # W4 closure edge -> row
  steps: dict[tuple[int, int, int], tuple[Slice, int, tuple[Load, ...]]] = field(default_factory=dict)
  waits: dict[int, int] = field(default_factory=dict)


def _grant(action: dict, demand: int, program: CuProgram) -> PhaseGrant:
  mapping = action["mapping"]
  n = program.target["capabilities"]["physical_instance_count"]
  if (
    not isinstance(mapping, list)
    or len(mapping) != 2
    or any(type(m) is not int or not 0 <= m < 1 << n for m in mapping)
    or any(m.bit_count() != int(i < demand) for i, m in enumerate(mapping))
    or mapping[0] & mapping[1]
    or uint(action, "program_epoch") != program.setup.program_epoch
    or uint(action, "grant_generation") != action["move_key"] + 1
  ):
    fail("invalid R5 phase mapping, grant generation or epoch")
  owner = action["owner"]
  return PhaseGrant(
    TaskKey(**owner["task_key"]),
    ContextKey(*owner_key(owner)[:3]),
    action["program_epoch"],
    action["grant_generation"],
    tuple(mask.bit_length() - 1 for mask in mapping[:demand]),
  )


def _response(
  common: list[dict], beats: list[dict], address: int, payload: bytes, start: int, retired: int
) -> int:
  """Join both halves in either order. _check_services authenticated each sub-ID echo."""
  stop = address + len(payload)
  seen = 0
  for beat in beats:
    line = beat["address"]
    begin, end = max(address, line), min(line + 32, stop)
    closed = beat["closed"]
    rsp = common[closed - common[0]["edge"]]["vector"]
    if (
      line & 31 or begin >= end
      or beat["length"] != 32
      or not start < beat["accepted"] < closed <= retired
      or uint(rsp, "mask", 32) != ((1 << (end - begin)) - 1) << (begin - line)
    ):
      fail("repeated, stale or misrouted preload vector response")
    mask = ((1 << (end - begin)) - 1) << (begin - address)
    if seen & mask:
      fail("replayed preload response bytes")
    seen |= mask
    words = rsp["data"]
    if not isinstance(words, list) or len(words) != 8 or any(
      type(w) is not int or not 0 <= w < 1 << 32 for w in words
    ):
      _missing("malformed preload response words")
    if struct.pack("<8I", *words)[begin - line : end - line] != payload[begin - address : end - address]:
      fail("W4 preload response differs from original input bytes")
    start = closed
  if seen != (1 << len(payload)) - 1:
    _missing("missing preload vector response or split line")
  return start


def prepare_slices(
  common: list[dict], facts: dict, program: CuProgram, progress: dict, inputs: dict[str, bytes],
  retired: list[tuple[int, NativeRetirement]],
) -> Plan:
  policy = program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]
  actions = policy["actions"]
  phase_ids = [i for i, a in enumerate(actions) if a["kind"] == "phase"]
  sources = []
  for ordinal, spec in enumerate(policy["chains"]):
    if spec["source"] != "preload":
      continue
    for side, name in enumerate(("a", "b")):
      view = policy["views"][spec[name + "_view"]]
      sources.append((ordinal, side, spec, name, view["offset"] + spec[name + "_offset"]))
  plan = Plan()
  wait_edges = {}
  for tile in common:
    for event in events(tile, "frontend"):
      if event["stage"] == "wait_success":
        identity = tuple(uint(event, k) for k in (
          "ctx_slot", "ctx_generation", "logical_slot", "incarnation", "frame_generation"
        ))
        if identity in wait_edges:
          fail("duplicate WAIT success")
        wait_edges[identity] = tile["edge"]
  reads = defaultdict(list)
  for beat in facts["vectors"]:
    if not beat["write"]:
      reads[beat["ctx_slot"], beat["ctx_generation"], beat["op_seq"]].append(beat)
  last_read: dict[int, Load] = {}
  for ctx, base in facts["frame_bases"].items():
    submissions = {a["op_seq"]: a for a in facts["actions"] if a["owner"]["ctx_slot"] == ctx}
    pending: dict[int, dict] = {}
    moves: list[dict] = []
    phases: dict[int, PhaseGrant] = {}
    chains: dict[tuple[int, int], Chain] = {}
    for action in submissions.values():
      owner = owner_key(action["owner"])
      identity = (*owner[1:3], action["logical_slot"], action["incarnation"], action["frame_generation"])
      success = wait_edges.pop(identity, None)
      if success is None:
        _missing("missing WAIT success for R5 action")
      if success < action["published"]:
        fail("WAIT before own publication")
      plan.waits[action["move_key"]] = success
    # The static phase representative is the ordinal of the phase WAIT. Only
    # the corresponding accepted phase_open tells us the real generation/route.
    records = [r for _, r in retired if r.field("ctx_slot") == ctx]
    current = None
    phase_id = -1
    phase_open: dict = {}
    for seq, r in enumerate(records):
      word = r.field("instruction")
      rs = (word >> 15) & 31
      if seq in submissions:
        a = submissions[seq]
        rule = actions[a["action"]]
        if a["action"] != rs or a["accepted"] > r.edge_ordinal:
          fail("R5 action differs from retired submission")
        pending[rule["event"]] = a
        if a["stage"] == "chain_open":
          slot, bank = rule["logical_slot"], rule["bank"]
          ordinal = uint(a, "logical_chain")
          spec = policy["chains"][ordinal]
          if (
            current is None or spec["phase"] != phase_id or slot >= len(current.instances)
            or uint(a, "slot_mask") != 1 << (2 * bank + slot)
            or uint(a, "grant_generation") != current.phase_generation
            or a["accepted"] <= plan.waits[phase_open["move_key"]]
          ):
            fail("chain_open differs from live R5 phase, slot or bank")
          binding = ChainBinding(current, ordinal, a["incarnation"], slot, bank, current.instances[slot])
          chain = Chain(binding, a, drain_words=[[] for _ in range(spec["m"])])
          chains[ordinal, a["incarnation"]] = chain
          plan.chains.append(chain)
      elif _form(word, multi=True) == "nexus.event.wait":
        a = pending.pop(rs)
        if a["stage"] == "phase_open":
          phase_open = a
          phase_id = phase_ids.index(a["action"])
          current = _grant(a, actions[a["action"]]["instances"], program)
          phases[seq + 1] = current
          plan.grants.append((a, current))
    if pending:
      _missing("missing retired R5 WAIT")
    slices = {}
    for s in progress["operand_slices"]:
      chain = chains[s["chain"], s["incarnation"]]
      binding = chain.binding
      spec = policy["chains"][binding.chain]
      expected_group = (
        (int(spec["first_group"]) + s["slice_index"]) % 2
        if policy.get("schema") == "cn_cu_setup_policy/v4"
        else s["slice_index"] % 2
      )
      if (
        phases.get(s["phase_generation"]) != binding.grant or s["bank"] != binding.bank
        or s["logical_slot"] != binding.logical_slot or s["block"] != binding.chain
        or s["operand_group"] != expected_group
      ):
        fail("linked slice assigned to a different phase or chain")
      part = Slice(s, chain)
      slices[binding.chain, binding.incarnation, s["slice_index"]] = part
      plan.slices.setdefault(chain.entry["move_key"], []).append(part)
    macs = {m["seq"] - 1: m for m in progress["mac_steps"]}
    counts: Counter = Counter()
    active: dict[int, Chain] = {}
    incarnation: Counter[int] = Counter()
    gpr = [0] * 32
    gpr[10] = base  # entry ABI: a0 is the actual admitted Frame base
    current = None
    vl = 0
    for seq, r in enumerate(records):
      word = r.field("instruction")
      op = _form(word, multi=True)
      rs, rt = (word >> 15) & 31, (word >> 20) & 31
      pc = r.field("pc") - program.setup.text_base
      key = ctx, r.field("ctx_generation"), seq
      if key in reads and op not in ("vle16.v", "vle32.v"):
        fail("vector response attributed to a non-load instruction")
      if seq in submissions:
        a = submissions[seq]
        pending[a["logical_slot"]] = a
        if a["stage"] == "chain_open":
          active[a["logical_chain"]] = chains[a["logical_chain"], a["incarnation"]]
      elif op == "nexus.event.wait":
        a = pending.pop(rs)
        if a["stage"] == "submit" and a["inbound"]:
          moves.append(a)
        elif a["stage"] == "phase_open":
          current = phases[seq + 1]
          phase_open = a
          phase_id = phase_ids.index(a["action"])
        elif a["stage"] == "chain_open":
          incarnation[a["logical_chain"]] += 1
      elif op == "nexus.cu.chain.end":
        chain = active.pop(rs)
        chain.end_seq, chain.end_retired = seq, r.edge_ordinal
      elif op == "vsetivli":
        vl = rs
      elif op == "msettn":
        vl = gpr[rs]
      elif op == "vle16.v" and current is not None:
        offset = gpr[rs] - base
        match = None
        site = False
        for ordinal, side, spec, name, origin in sources:
          if spec["phase"] != phase_id or not spec[f"load_{name}_begin"] <= pc < spec[f"load_{name}_end"]:
            continue
          site = True
          k, delta = divmod(offset - origin, spec[name + "_stride"])
          if delta or not 0 <= k < spec["k"] or vl != spec["n" if side else "m"]:
            continue
          candidate = slices.get((ordinal, incarnation[ordinal] + 1, k // spec["slice_k"]))
          if candidate and candidate.proof["first_load_seq"] <= seq + 1 <= candidate.proof["last_load_seq"]:
            if match is not None:
              fail("ambiguous retired preload site")
            match = candidate, side, k
        if site:
          if match is None:
            fail("retired preload PC, extent or slice differs from linked proof")
          part, side, k = match
          width = 2 * vl
          move = next((m for m in reversed(moves) if m["frame_offset"] < offset + width
                       and offset < m["frame_offset"] + m["length"]), None)
          if move is None or not (
            move["frame_offset"] <= offset <= move["frame_offset"] + move["length"] - width
          ):
            fail("preload outside a single waited MOVE")
          local = policy["bindings"][actions[move["action"]]["binding"]]["name"]
          pos = move["l2_offset"] + offset - move["frame_offset"]
          payload = inputs[global_name(ctx, local)][pos : pos + width]
          first = max(plan.waits[move["move_key"]], plan.waits[phase_open["move_key"]])
          closed = _response(common, reads.pop(key, []), gpr[rs], payload, first, r.edge_ordinal)
          if (side, k) in part.loads or closed in plan.fills:
            fail("duplicate R5 preload row or response")
          load = Load(side, k - part.proof["k_begin"], (word >> 7) & 31, seq, move["move_key"],
                      closed, width, struct.unpack("<8I", payload.ljust(32, b"\0")))
          part.loads[side, k] = load
          plan.fills[closed] = part, load
          if load.move not in last_read or closed > last_read[load.move].closed:
            last_read[load.move] = load
        else:
          reads.pop(key, None)
      elif op in ("vle16.v", "vle32.v"):
        reads.pop(key, None)
      elif op in _PARENTS:
        selection = (records[seq - 1].field("instruction") >> 15) & 31
        operation = policy["operations"][selection]
        ordinal = operation["chain"]
        chain = active[ordinal]
        step = _PARENTS[op]
        mt, row = decode_tss(gpr[rs]) if step == "drain" else ((word >> 8) & 15, None)
        matrix = MatrixParent(chain.binding, seq, pc, step, operation["mode"], mt, row, vl)
        parent = Parent(matrix, selection, 0, vl, r.field("pc"), r.edge_ordinal)
        plan.parents[key] = parent
        chain.parents.append(parent)
        counts[selection, pc, mt, vl] += 1
        if step == "drain":
          plan.drain_lanes[key] = r.lane
        if step == "mac":
          m = macs.pop(seq)
          if (m["chain"], m["incarnation"]) != (ordinal, chain.binding.incarnation):
            fail("MAC is not on its linked chain incarnation")
          spec = policy["chains"][ordinal]
          if spec["source"] == "preload":
            k, tk = m["consumed_k"], m["tk"]
            part = slices[ordinal, m["incarnation"], k // spec["slice_k"]]
            lines = tuple(part.loads[side, k + j] for side in range(2) for j in range(tk))
            if any(line.register != (rt, rs)[line.side] + 4 * (i % tk) for i, line in enumerate(lines)):
              fail("preload register differs from this MAC's selected rows")
            plan.steps[key] = part, len(part.steps), lines
            part.steps.append(parent)
      dest = r.field("raw_debug_idx")
      if 0 < dest < 32:
        gpr[dest] = r.field("scalar_data_low32")
    expected = {(p["operation"], p["pc"], p["mt"], p["tn"]): p["count"] for p in progress["matrix_parents"]}
    if active or macs or counts != expected:
      fail("retired R5 matrix coverage differs from linked program")
    for output in progress["output_chains"]:
      chain = chains[output["logical_chain"], output["incarnation"]]
      if (
        chain.binding.grant != phases[output["phase_generation"]]
        or chain.parents[0].matrix.op_seq + 1 != output["seed_seq"]
        or chain.parents[0].matrix.step != "seed"
      ):
        fail("seed differs from linked output chain")
    for part in slices.values():
      s = part.proof
      seqs = [line.seq + 1 for line in part.loads.values()]
      if (
        len(seqs) != 2 * (s["k_end"] - s["k_begin"]) or not part.steps
        or (min(seqs), max(seqs)) != (s["first_load_seq"], s["last_load_seq"])
        or (part.steps[0].matrix.op_seq + 1, part.steps[-1].matrix.op_seq + 1)
        != (s["first_mac_seq"], s["last_mac_seq"])
      ):
        fail("preload K interval or MAC ordinals differ from linked slice")
  if reads:
    fail("vector response without retired load")
  if wait_edges:
    fail("foreign R5 WAIT success")
  for load in last_read.values():
    load.final = True
  return plan


def v4_chain_source_lock_bindings(policy: dict) -> dict[tuple[int, str], tuple[str, int]]:
  """Map (chain_ordinal, 'A'|'B') -> (producer_kind, source_lock_id) for V4 preload chains."""
  from pipeline_validator.package.cu_policy_contract import project_v4_source_locks

  locks = project_v4_source_locks(policy)
  views = policy.get("views", [])
  chains = policy.get("chains", [])
  chain_inputs = policy.get("chain_inputs", [])
  lock_index: dict[tuple[int, int, int, int, int, int], int] = {}
  next_lid = 0
  bindings: dict[tuple[int, str], tuple[str, int]] = {}
  for c_idx, ch in enumerate(chains):
    if ch["source"] != "preload":
      continue
    ci = chain_inputs[c_idx]
    for side, label, dim, src_key in (("a", "A", int(ch["m"]), "a_src"), ("b", "B", int(ch["n"]), "b_src")):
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
      if lid >= len(locks):
        fail(f"V4 chain {c_idx} side {label}: lock id {lid} exceeds projected locks")
      bindings[(c_idx, label)] = ("local_frame" if kind == 1 else "external_move", lid)
  return bindings
