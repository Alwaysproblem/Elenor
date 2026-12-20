"""T005 positive-run witnesses, after check_n1 has authenticated the cold P1 window.

The loaded policy authorizes ranges. The sealed ELF audit determines how often each
slot executes. Neither proves what the Tile actually submitted or sent to Group.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  owner_key,
  read_r5_entry,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_reuse_check import check_frame_reuse
from hardware.coral_nexus.verification.checkers.cu_selection_check import (
  Selection,
  check_isolation,
  check_selection,
)
from pipeline_validator.cosim.memory_service import MEM_OP_READ, MEM_OP_WRITE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH
from pipeline_validator.package.cu_policy_contract import R5_SCHEMA

if TYPE_CHECKING:
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.cu_launch import InputLaunch


def _missing(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _admitted_views(admission: dict, kernel: dict) -> dict[int, dict]:
  bindings = kernel["setup_policy"]["bindings"]
  views = {uint(v, "desc_index"): v for v in admission["bindings"]}
  regions = {r["name"]: r for r in kernel["frame_envelope"]["regions"]}
  if (
    len(admission["bindings"]) != len(bindings)
    or len(views) != len(bindings)
    or any(i not in views for i in range(len(bindings)))
    or len({v["binding_id"] for v in views.values()}) != len(bindings)
  ):
    fail("W1 descriptor set differs from sealed bindings")
  for i, operand in enumerate([*kernel["ins"], *kernel["outs"]]):
    region, view = regions[operand["actual_view"]], views[i]
    access = bindings[i]["access"]
    if (uint(view, "readable", 1), uint(view, "writable", 1)) != (
      int("r" in access),
      int("w" in access),
    ):
      fail("W1 binding permissions differ from sealed access")
    if (
      view["frame_offset"] != region["offset"]
      or view["bytes"] != region["size_bytes"]
      or view["bytes"] != bindings[i]["byte_length"]
      or view["dir_in"] != int(i < len(kernel["ins"]))
    ):
      fail("admitted operand layout differs from sealed Frame")
  return views


def _bind(
  facts: dict,
  admission: dict,
  kernel: dict,
  incarnations: dict[str, int],
  blocks: int,
  parts: int,
  *,
  grouped: bool = False,
  stream: bool = False,
  single_half: bool = False,
  prior_incarnations: dict[str, int] | None = None,
) -> tuple[list[dict], list[dict]]:
  """Join action selectors to policy ordinals and then to W1's live binding IDs."""
  owner = owner_key(admission["owner"])
  if owner[0] != 0 or owner[1] not in (0, 1) or set(facts["frame_bases"]) != {owner[1]}:
    fail("expected one admitted C2 Context on Tile 0")
  policy = kernel["setup_policy"]
  bindings = policy["bindings"]
  views = _admitted_views(admission, kernel)

  signals = facts["phases"]
  if len(signals) < 2:
    _missing("missing Task phase signals")
  if [p["index"] for p in signals] != [0, 1] or signals[0]["edge"] >= signals[1]["edge"]:
    fail("invalid INPUT_RELEASED/OUTPUT_READY sequence")
  waits: dict[tuple[int, int], list[int]] = defaultdict(list)
  half_waits: dict[tuple[int, int], list[int]] = defaultdict(list)
  for h in facts["helpers"]:
    if stream and h["stage"] == "half_wait":
      half_waits[h["op_seq"], h["action"]].append(h["edge"])
      continue
    if h["stage"] != "order_wait":
      fail("unexpected helper fault on positive run")
    waits[h["op_seq"], h["action"]].append(h["edge"])
  counts: Counter[str] = Counter()
  # W6 incarnations persist across Tasks on a Context. The program's own
  # audited counts are per activation, independent of that physical base.
  prior = prior_incarnations or {}
  moves: list[dict] = []
  phases: list[dict] = []
  chains: list[dict] = []
  for action in facts["actions"]:
    if owner_key(action["owner"]) != owner or action["frame_generation"] != admission["frame_generation"]:
      fail("action does not belong to admitted Task and Frame")
    idx = uint(action, "action")
    if idx >= len(policy["actions"]):
      fail("action outside sealed table")
    rule = policy["actions"][idx]
    slot = str(rule["event"])
    counts[slot] += 1
    stage = {"move": "submit", "phase": "phase_open", "chain": "chain_open"}[rule["kind"]]
    if (
      stage != action["stage"]
      or action["logical_slot"] != rule["event"]
      or uint(action, "incarnation") != prior.get(slot, 0) + counts[slot]
      or counts[slot] > incarnations[slot]
      or action["terminal_state"] != "done"
    ):
      fail("wrong action, duplicate incarnation or unsuccessful terminal")
    if stage != "submit":
      (phases if stage == "phase_open" else chains).append(action)
      continue

    ordinal = rule["binding"]
    binding, view = bindings[ordinal], views[ordinal]
    buffered = stream and bool(view["dir_in"])
    size, remainder = divmod(view["bytes"], blocks if buffered else parts)
    if remainder or not size or action["length"] != size:
      fail("move does not cover one complete logical subrange")
    # Static moves fix both ends. Dynamic moves must actually traverse the adjacent
    # subranges, not repeatedly copy one half of either the source or destination.
    delta = 0 if blocks else (counts[slot] - 1) * size
    offset = action["l2_offset"] - view["binding_offset"]
    # L2 is linear. A stream reuses one or two already allocated Frame halves.
    local = offset % (size if single_half else 2 * size) if buffered else offset
    if (
      action["binding"] != view["binding_id"]
      or action["binding_generation"] != view["binding_generation"]
      or action["inbound"] != view["dir_in"]
      or action["inbound"] != int(rule["direction"] == "l2_to_frame")
      or rule["carrier"] != ("static_index" if blocks else "dynamic_range")
      or rule["byte_length"] != (size if blocks else view["bytes"])
      or action["l2_offset"] != rule["l2_offset"] + delta
      or action["frame_offset"] != rule["frame_offset"] + delta
      or action["frame_offset"] != view["frame_offset"] + local
      or not 0 <= offset <= view["bytes"] - size
      or offset % size
    ):
      fail("move differs from sealed carrier, binding or subrange")
    signal = signals[1 - action["inbound"]]
    if not action["terminal"] < action["published"] <= signal["edge"]:
      fail("INPUT_RELEASED or OUTPUT_READY before move closure")
    waiting = waits.pop((action["op_seq"], idx), [])
    if waiting and waiting[-1] >= action["accepted"]:
      fail("order wait after submit")
    moves.append({**action, "name": binding["name"], "block": offset // size, "order_wait_edges": waiting})
    if stream:
      held = half_waits.pop((action["op_seq"], idx), [])
      if held and (not buffered or held[-1] >= action["accepted"]):
        fail("half wait outside inbound move offer")
      moves[-1]["half_wait_edges"] = held
  if waits or half_waits:
    fail("unmatched helper stall")
  if counts != incarnations:
    _missing("missing sealed event incarnations")
  if len(phases) != (1 if grouped else blocks) or len(chains) != blocks:
    fail("matrix lease count differs from expected blocks")
  for index, chain in enumerate(chains):
    if phases[0 if grouped else index]["published"] >= chain["accepted"]:
      fail("chain before phase grant")
  return moves, chains


def _pair_requests(
  moves: list[dict], admission: dict, outputs: dict[str, bytes], external: list[dict]
) -> list[dict]:
  # Independent local and remote arbiters: the order of descriptors (or Frame
  # accesses) need not be the order in which their segments reach the wire.
  legs = [(move, leg) for move in moves for leg in move["legs"]]
  legs.sort(key=lambda pair: pair[1]["remote_req"])
  if not legs:
    _missing("missing MFE service evidence")
  ids = {uint(r, "txn_id") for r in external}
  if len(ids) != len(external) or not ids <= {leg["segment"] for _, leg in legs}:
    fail("duplicate or unaccounted external MEM_REQ")
  if len(external) < len(legs):
    _missing("missing external MEM_REQ frames")
  owner = admission["owner"]
  reports = []
  for i, ((move, leg), request) in enumerate(zip(legs, external, strict=True)):
    fields = {
      "tile_id": owner["tile_id"],
      "ctx_slot": owner["ctx_slot"],
      "ctx_generation": owner["ctx_generation"],
      "txn_id": leg["segment"],
      "slice_id": 0,
      "slice_count": 1,
      "arena_alloc_gen": admission["frame_generation"],
      "scope_epoch": L2_SCOPE_EPOCH,
      "binding_id": move["binding"],
      "binding_generation": move["binding_generation"],
      "binding_offset": leg["l2_offset"],
      "mem_op": MEM_OP_READ if move["inbound"] else MEM_OP_WRITE,
      "length": leg["length"],
    }
    for key, expected in fields.items():
      if uint(request, key) != expected:
        fail(f"MEM_REQ {i} differs from observed segment {leg['segment']}: {key}")
    payload = ""
    if not move["inbound"]:
      start = leg["l2_offset"]
      payload = memoryview(outputs[move["name"]])[start : start + leg["length"]].hex()
    if request["payload_hex"] != payload:
      fail(f"MEM_REQ {i} payload differs from final output or carries data on a read")
    reports.append({"index": i, "move_key": move["move_key"], "remote_req": leg["remote_req"], **request})
  return reports


def _cover(rows: list[dict], start: int, size: int, label: str) -> None:
  cursor = start
  for row in rows:
    if row["offset"] != cursor or row["length"] > start + size - cursor:
      fail(f"wrong or repeated {label} range")
    cursor += row["length"]
  if cursor != start + size:
    _missing(f"missing vector coverage for {label}")


def _matrix(
  chain: dict,
  mac: list[int],
  rows: list[dict],
  loads: list[list[dict]],
  y: dict,
  scratch: list[dict],
  inplace: bool,
) -> dict:
  if not mac:
    _missing("no effective PE work for chain")
  reads: list[dict] = []
  stores: list[dict] = []
  for row in rows:
    if row["accepted"] <= chain["accepted"] or row["closed"] >= chain["published"]:
      fail("matrix vector access outside chain lifetime")
    (stores if row["write"] else reads).append(row)
  witnesses = []
  for initial, *refetches in loads:
    start = initial["frame_offset"]
    old = [r for r in reads if start <= r["offset"] < start + initial["length"]]
    _cover(old, start, initial["length"], initial["name"])
    if initial["published"] >= old[0]["accepted"]:
      fail("operand consumed before inbound completion")
    if old[0]["closed"] >= mac[0] or old[-1]["closed"] >= mac[-1]:
      fail("PE work precedes corresponding operand response")
    for move in refetches:
      if move["accepted"] <= old[-1]["closed"]:
        fail("inbound overwrite before last old vector read closed (WAR)")
    witnesses.append(
      {"move_key": initial["move_key"], "reads": old, "refetches": [m["move_key"] for m in refetches]}
    )
  if sum(len(w["reads"]) for w in witnesses) != len(reads):
    fail("matrix input read outside its own block")
  if not stores:
    _missing("no C drain stores")
  c = stores[0]["offset"]
  if inplace:
    if c != y["frame_offset"]:
      fail("in-place C differs from Y")
  elif not any(r["offset"] == c and r["size_bytes"] == y["length"] for r in scratch):
    fail("non-in-place C is not a separate scratch block")
  _cover(stores, c, y["length"], "C drain")
  if stores[0]["accepted"] <= mac[-1]:
    fail("C drain before final PE work")
  return {"chain": chain, "mac_edges": mac, "operands": witnesses, "drain_stores": stores}


def _post(
  rows: list[dict], y: dict, ready: int, scratch: list[dict], *, stripe: dict | None = None
) -> list[dict]:
  # The sealed programs widen BF16 with scalar loads/stores. The P1 vector tap
  # sees FP32 scratch reads and aligned store *bus spans*, not scalar accesses or
  # active byte masks. Check the containing span and pair each narrowing store
  # with its own fresh read. Only the wire/output comparison proves actual bytes.
  if stripe is None:
    wide_size = 2 * y["length"]
    wide = [r["offset"] for r in scratch if r["size_bytes"] >= wide_size]
    if len(wide) != 1:
      fail("ambiguous FP32 work area")
    start = wide[0]
  else:
    # A strip-mined kernel reuses one small work area for every fresh
    # narrowing. Its bounds and visit count come from the audited ELF.
    start = stripe["min"]
    wide_size = stripe["end"] - start
    if not any(r["offset"] == start and r["size_bytes"] == wide_size for r in scratch):
      fail("stripe is not the sealed FP32 work area")
  reads: list[dict] = []
  pairs: list[dict] = []
  cursor = y["frame_offset"]
  for row in rows:
    addr = row["offset"]
    end = addr + row["length"]
    if not row["write"]:
      if start <= addr < start + wide_size:
        if row["accepted"] <= ready:
          fail("postprocessing before input or chain closure")
        reads.append(row)
      elif not any(r["offset"] <= addr and end <= r["offset"] + r["size_bytes"] for r in scratch):
        fail("postprocessing read outside scratch")
      continue
    if len(reads) != len(pairs) + 1:
      fail("Y store without a fresh vector read")
    read = reads[-1]
    size = read["length"] // 2
    if not addr <= cursor < cursor + size <= end:
      fail("Y store does not span the required output")
    if not read["closed"] < row["accepted"] < row["closed"] < y["accepted"]:
      fail("Y egress before final vector store closed (RAW)")
    pairs.append({"read": read, "store": row})
    cursor += size
  if stripe is None:
    _cover(reads, start, wide_size, "postprocessing")
  elif len(reads) != stripe["count"] or any(
    r["offset"] != start or r["length"] != wide_size for r in reads
  ):
    fail("postprocessing stripe address, length or count changed")
  if len(pairs) != len(reads) or cursor != y["frame_offset"] + y["length"]:
    _missing("missing Y store closure")
  return pairs


def _overlap(moves: list[dict], compute: dict[int, int]) -> dict:
  hits: dict[str, list[dict]] = {"inbound": [], "outbound": []}
  for move in moves:
    incoming = move["inbound"]
    for leg in move["legs"]:
      if not leg["beats"]:
        _missing("missing actual Frame bank beats")
      for edge in leg["beats"]:
        block = compute.get(edge)
        if block is None or not (block < move["block"] if incoming else block > move["block"]):
          continue
        hits["inbound" if incoming else "outbound"].append(
          {"edge": edge, "compute_block": block, "move_block": move["block"], "segment": leg["segment"]}
        )
  for name, edges in hits.items():
    if not edges:
      _missing(f"no {name} bank beat coincides with effective PE work on a disjoint block")
  return hits


def check_execution(
  facts: dict,
  admission: dict,
  kernel: dict,
  *,
  blocks: int,
  inplace: bool,
  incarnations: dict[str, int],
  outputs: dict[str, bytes],
  external: list[dict],
) -> dict:
  """Join check_n1's done facts to the loaded kernel, audited counts and all T2G MEM_REQs."""
  try:
    policy = kernel["setup_policy"]
    inputs = len(kernel["ins"])
    if len(kernel["outs"]) != 1 or inputs != (2 if blocks else 1) or (not blocks and inplace):
      fail("unexpected input/output geometry")
    output = policy["bindings"][inputs]
    if set(outputs) != {output["name"]} or len(outputs[output["name"]]) != output["byte_length"]:
      fail("final output differs from sealed binding or extent")
    parts = blocks or incarnations[str(policy["actions"][0]["event"])]
    if not blocks and parts < 2:
      fail("dynamic carrier did not traverse distinct subranges")
    moves, chains = _bind(facts, admission, kernel, incarnations, blocks, parts)
    groups: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for move in moves:
      groups[move["name"], move["block"]].append(move)
    starts = [chain["accepted"] for chain in chains]
    if not chains:
      starts = [m["accepted"] for m in moves if m["inbound"]]
    if len(starts) != parts:
      fail("missing or repeated block start")
    vectors: list[list[dict]] = [[] for _ in starts]
    ctx = admission["owner"]["ctx_slot"]
    frame_base = facts["frame_bases"][ctx]
    for v in facts["vectors"]:
      block = max(0, bisect_right(starts, v["accepted"]) - 1)
      vectors[block].append({**v, "offset": v["address"] - frame_base})
    compute = {}
    macs: list[list[int]] = [[] for _ in starts]
    for edge in facts["mac_edges"][ctx]:
      block = bisect_right(starts, edge) - 1
      if not chains or block < 0 or edge > chains[block]["published"]:
        fail("PE edge outside matrix chain")
      compute[edge] = block
      macs[block].append(edge)
    scratch = [r for r in kernel["frame_envelope"]["regions"] if r["kind"] == "scratch"]
    witnesses = []
    for block, rows in enumerate(vectors):
      loads = [groups[b["name"], block] for b in policy["bindings"][:inputs]]
      stores = groups[output["name"], block]
      if not all(loads) or len(stores) != 1:
        fail("missing input or repeated/missing Y subrange")
      y = stores[0]
      ready = max(group[0]["published"] for group in loads)
      witness = {"block": block, "output_move_key": y["move_key"]}
      if chains:
        chain = chains[block]
        ready = chain["published"]
        split = bisect_right(rows, ready, key=lambda r: r["accepted"])
        witness.update(_matrix(chain, macs[block], rows[:split], loads, y, scratch, inplace))
        rows = rows[split:]
      witness["postprocessing"] = _post(rows, y, ready, scratch)
      witnesses.append(witness)
    return {
      "owner": admission["owner"],
      "input_released": facts["phases"][0]["edge"],
      "output_ready": facts["phases"][1]["edge"],
      "moves": moves,
      "blocks": witnesses,
      "overlap": _overlap(moves, compute) if blocks >= 2 else None,
      "requests": _pair_requests(moves, admission, outputs, external),
    }
  except (KeyError, IndexError) as exc:
    raise CaptureError("INCOMPLETE", f"missing execution evidence: {exc}") from exc


def _r5_waits(common: list[dict], actions: list[dict], policy: dict) -> dict[int, int]:
  """Join the multi-instance terminal bus by live event identity, not by response order."""
  active = {}
  chains = {}
  for a in actions:
    ctx, gen = owner_key(a["owner"])[1:3]
    key = ctx, gen, a["logical_slot"], a["frame_generation"], a["incarnation"]
    active[key] = a
    if a["stage"] == "chain_open":
      chains[a["move_key"]] = a
  waits: dict[int, int] = {}
  releases: dict[int, int] = {}
  stored = set()
  for row in common:
    edge = row["edge"]
    for event in events(row, "closure"):
      stage = event["stage"]
      if stage == "sf":
        chain = chains.pop(uint(event, "move_key"), None)
        if chain is None:
          fail("unowned or duplicate chain settlement")
        rule = policy["actions"][chain["action"]]
        if (
          uint(event, "abort", 1)
          or uint(event, "ctx_slot") != chain["owner"]["ctx_slot"]
          or uint(event, "ctx_generation") != chain["owner"]["ctx_generation"]
          or uint(event, "phase_generation") != chain["grant_generation"]
          or uint(event, "logical_chain") != chain["logical_chain"]
          or uint(event, "logical_slot") != rule["logical_slot"]
          or uint(event, "am_bank") != rule["bank"]
          or not chain["accepted"] < edge < chain["published"]
        ):
          fail("stale or misordered chain settlement")
      if stage not in ("w6", "wait", "wait_release"):
        continue
      key = (
        uint(event, "ctx_slot"),
        uint(event, "ctx_generation"),
        uint(event, "logical_slot"),
        uint(event, "frame_generation"),
        uint(event, "incarnation"),
      )
      action = active.get(key)
      if action is None or uint(event, "tile_id") or uint(event, "scope"):
        fail("foreign Task, event or generation at W6")
      tag, published = action["move_key"], action["published"]
      if stage == "w6":
        if (
          tag in stored
          or uint(event, "move_key") != tag
          or edge != published
          or not uint(event, "apply", 1)
          or uint(event, "error_code")
        ):
          fail("stale or repeated W6 terminal")
        stored.add(tag)
      elif stage == "wait":
        if (
          tag in waits
          or edge <= action["accepted"]
          or uint(event, "fail", 1)
          or uint(event, "park", 1) != int(edge < published)
          or uint(event, "ok", 1) != int(edge >= published)
        ):
          fail("wrong incarnation or result of WAIT")
        waits[tag] = edge
      else:
        if tag in releases or not uint(event, "ok", 1):
          fail("duplicate or unsuccessful wakeup")
        releases[tag] = edge
  if chains or stored != releases.keys() or stored != waits.keys() or len(stored) != len(actions):
    _missing("missing chain, W6 or matched WAIT proof")
  # Same-edge events are a set. An immediate release can precede WAIT in the serialized row.
  for action in actions:
    tag = action["move_key"]
    if releases[tag] != max(waits[tag], action["published"]):
      fail("premature or delayed WAIT release")
  return releases


def _visible_stores(
  move: dict,
  proof: dict,
  vectors: list[dict],
  base: int,
  read_done: int,
  exact: dict[int, dict] | None = None,
) -> int | None:
  """The bus carries aligned spans. Match each exact final store by its own dynamic ordinal."""
  lo = base + move["frame_offset"]
  hi = lo + move["length"]
  stores: dict[int, list[dict]] = defaultdict(list)
  for v in vectors:
    if not v["write"] or v["address"] >= hi or v["address"] + v["length"] <= lo:
      continue
    # In a reuse window the bank strobes authenticate the exact interval.
    # A disjoint scratch write can share this aligned bus row with Y.
    if exact is not None:
      span = exact[v["op_seq"]]
      start = base + span["frame_offset"]
      if start >= hi or start + span["byte_length"] <= lo:
        continue
    if v["closed"] >= move["accepted"] and v["accepted"] <= read_done:
      fail("Frame source reused before local read closure or store not visible before submit")
    if v["closed"] < move["accepted"]:
      stores[v["op_seq"]].append(v)
  last = None
  for run in proof["runs"]:
    if not run["vector_store"]:
      # Scalar stores have no vector response tap. Never credit a different covering store.
      continue
    start = lo + run["l2_offset"] - proof["l2_offset"]
    # A packed short row can straddle two aligned bank spans. Both must
    # belong to this exact store; a peer write to the same line is not coverage.
    end = start + run["byte_length"]
    for store in sorted(stores[run["store_seq"] - 1], key=lambda s: s["address"]):
      if store["address"] <= start < store["address"] + store["length"]:
        start = store["address"] + store["length"]
        last = max(last or 0, store["closed"])
    if start < end:
      fail("missing visible final store for the delivered value version")
  return last


def _store_masks(
  observed: list[dict],
  planned: list[dict],
  bases: dict[int, int],
  owners: dict[int, int],
  text: int,
) -> None:
  """Match every SRAM byte enable, including across row boundaries, by dynamic store."""
  remaining = {}
  for ctx, gen in owners.items():
    for write in planned:
      addr = bases[ctx] + write["frame_offset"]
      stop = addr + write["byte_length"]
      while addr < stop:
        line = addr & ~31
        hi = min(stop, line + 32)
        key = (ctx, gen, write["seq"] - 1, text + write["pc"], line)
        remaining[key] = ((1 << (hi - addr)) - 1) << (addr - line)
        addr = hi
  for beat in observed:
    key = tuple(beat[k] for k in ("ctx_slot", "ctx_generation", "op_seq", "pc", "addr"))
    mask = remaining.get(key, 0)
    if not beat["enables"] or beat["enables"] & ~mask:
      fail("duplicate, foreign or inactive Frame store lane")
    remaining[key] = mask & ~beat["enables"]
  if any(remaining.values()):
    fail("missing active Frame store bytes")


def _pe_masks(rows: list[dict], progress: dict, policy: dict, owners: dict[int, int], multi: bool) -> None:
  """Check all four 8x8 blocks. A strip spans two rows, each cell has four byte strobes."""
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key

  masks = {}
  for step in progress["mac_steps"]:
    chain = policy["chains"][step["chain"]]
    for block in range(4):
      cols = min(8, max(0, chain["n"] - (block & 1) * 8))
      cell = (1 << (2 * step["tk"])) - 1
      half = sum(cell << (4 * j) for j in range(cols))
      for strip in range(4):
        start = (block // 2) * 8 + strip * 2
        mask = sum(half << (32 * i) for i in range(2) if start + i < chain["m"])
        if mask:
          for ctx, gen in owners.items():
            masks[ctx, gen, step["seq"] - 1, block, strip] = mask
  for row in rows:
    for pe in events(row, "compute"):
      if multi:
        ctx, gen, seq = _tag_key(uint(pe, "tag"))
        if owner_key(row["owner"])[1:3] != (ctx, gen):
          fail("PE owner differs from active lease")
      else:
        ctx, gen, seq = uint(pe, "ctx_slot"), uint(pe, "ctx_generation"), uint(pe, "op_seq")
      key = ctx, gen, seq, uint(pe, "pe_block", 2), uint(pe, "strip", 2)
      expected = masks.pop(key, 0)
      if (
        pe["stage"] != "bf16_pe_accept"
        or not expected
        or (multi and uint(pe, "mask") != expected)
        or uint(pe, "valid_lanes") * 2 != expected.bit_count()
      ):
        fail("unowned, repeated or incorrectly masked BF16 MAC")
  if masks:
    _missing("missing active matrix lanes")


def check_r5_delivery(
  rows: list[dict],
  window: dict,
  launch: InputLaunch,
  external: list[dict],
  retired: list[tuple[int, NativeRetirement]],
  passive: Path,
  plans: dict[int, Selection],
) -> tuple[list[dict], dict | None, dict | None]:
  """After read_pair: reconcile proved value intervals with real P1 and Group delivery."""
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _window
  from hardware.coral_nexus.verification.checkers.cu_pipeline_check import check_r5_slices

  program, progress = launch.program, launch.progress
  instances = program.target["capabilities"]["physical_instance_count"]
  multi = instances > 1
  kernel = program.image.view["binding_manifest"]["kernels"][0]
  policy = kernel["setup_policy"]
  if policy["schema"] != R5_SCHEMA:
    fail("expected a verified R5 release")
  common = rows
  rejected = any(p.rejected for p in plans.values())
  work = 0
  if multi:
    common = _window(rows, window["first_edge"], window["status"]["0"]["posedge_count"], instances)
  elif not rejected:
    for chain in progress["output_chains"]:
      spec = policy["chains"][chain["logical_chain"]]
      work += spec["m"] * spec["n"] * spec["k"]
  tasks = window["admissions"]
  demands = {t["owner"]["ctx_slot"]: work for t in tasks}
  if any(uint(r, "ctx_slot") not in demands for r in external):
    fail("external request from unscheduled Context")
  # This authenticates the live owner, credit and every leg through local response,
  # remote ACK, move terminal and durable publication, including the segment generations.
  facts = _check_services(common, tasks, work=demands, outcome="fault" if rejected else "done", multi=multi)
  if rejected and multi:
    check_isolation(common, tasks[0], facts, retired)
  preload = multi and not rejected and bool(progress.get("operand_slices"))
  short = not rejected and any(chain["family"] == "c048_tm12" for chain in policy["chains"])
  reuse = not rejected and "frame_reuse" in progress
  reuse_ranges = []
  if preload or short or reuse:
    owners = {t["owner"]["ctx_slot"]: t["owner"]["ctx_generation"] for t in tasks}
  if preload or short:
    _pe_masks(rows, progress, policy, owners, multi)
  if short or reuse:
    writes = read_r5_entry(
      passive.parent / "probe/r5_entry.jsonl",
      instances=instances,
      last_edge=window["status"]["0"]["posedge_count"],
    )[1]
    _store_masks(writes, progress["vector_stores"], facts["frame_bases"], owners, program.setup.text_base)
  exact = {s["seq"] - 1: s for s in progress["vector_stores"]} if reuse else None
  releases = _r5_waits(common, facts["actions"], policy) if multi else {}
  result = []
  for task in tasks:
    owner = owner_key(task["owner"])
    ctx, gen = owner[1:3]
    views = _admitted_views(task, kernel)
    signals = [s["edge"] for s in facts["phases"] if owner_key(s["owner"]) == owner]
    path = plans[ctx].progress if plans else progress
    if rejected:
      if signals:
        fail("phase publication on rejected selection")
    elif len(signals) != 2:
      fail("incomplete R5 phase publication")
    else:
      input_released, ready = signals
    actions = [a for a in facts["actions"] if owner_key(a["owner"]) == owner]
    actions.sort(key=lambda a: a["accepted"])
    if len(actions) != len(path["submissions"]):
      fail("action count differs from linked path")
    moves = []
    chain_done = {}
    for action, submitted in zip(actions, path["submissions"], strict=True):
      index = submitted["action"]
      rule = policy["actions"][index]
      event = rule["event"]
      stage = {"phase": "phase_open", "chain": "chain_open", "move": "submit"}[rule["kind"]]
      settled = releases[action["move_key"]] if multi else action["published"]
      if (
        action["stage"] != stage
        or action["action"] != index
        or action["op_seq"] != submitted["seq"] - 1
        or action["logical_slot"] != event
        or action["incarnation"] != submitted["incarnation"]
        or (not rejected and (not input_released < ready or settled >= ready))
      ):
        fail("unexpected action identity or premature OUTPUT_READY")
      if stage == "chain_open":
        ordinal = submitted["chain"]
        if multi and action["logical_chain"] != ordinal:
          fail("chain differs from linked submit")
        chain_done[ordinal, action["incarnation"]] = settled if multi else action["released"]
      if stage != "submit":
        continue
      view = views[rule["binding"]]
      if (
        action["binding"] != view["binding_id"]
        or action["binding_generation"] != view["binding_generation"]
        or action["inbound"] != view["dir_in"]
        or any(action[k] != submitted[k] for k in ("frame_offset", "l2_offset", "length"))
        or (not rejected and action["inbound"] and settled >= input_released)
      ):
        fail("move differs from admitted binding, generation, executed extent or phase")
      moves.append({**action, "name": policy["bindings"][rule["binding"]]["name"]})
    requests = [r for r in external if r["ctx_slot"] == ctx]
    outputs = {}
    for binding in policy["bindings"]:
      if not rejected and binding["access"] == "w":
        name = binding["name"]
        label = f"ctx{ctx}_{name}" if multi else name
        outputs[name] = (passive / f"{label}.bin").read_bytes()
    _pair_requests(moves, task, outputs, requests)
    vectors = [v for v in facts["vectors"] if (v["ctx_slot"], v["ctx_generation"]) == (ctx, gen)]
    if plans:
      check_selection(plans[ctx], ctx, policy, facts, actions, vectors, releases, retired)
    if rejected:
      continue
    if reuse:
      reuse_ranges.extend(
        check_frame_reuse(
          path["frame_reuse"], program, task, common, facts, moves, releases, vectors, writes, retired
        )
      )
    outgoing = [m for m in moves if not m["inbound"]]
    if len(outgoing) != len(path["deliveries"]):
      fail("missing or extra output transfer")
    for move, proof in zip(outgoing, path["deliveries"], strict=True):
      if (
        move["action"] != proof["action"]
        or move["incarnation"] != proof["incarnation"]
        or move["op_seq"] + 1 != proof["submit_seq"]
        or any(chain_done.get(tuple(key), ready) >= move["accepted"] for key in proof["chains"])
      ):
        fail("output transfer preceded its producing chain's settlement")
      legs = move["legs"]
      read_done = max(leg["local_rsp"] for leg in legs)
      ack = max(leg["remote_ack"] for leg in legs)
      if not read_done < ack < move["terminal"] < move["published"] < ready:
        fail("premature output delivery")
      visible = _visible_stores(move, proof, vectors, facts["frame_bases"][ctx], read_done, exact)
      result.append({
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "frame_generation": task["frame_generation"],
        "binding_generation": move["binding_generation"],
        "action": move["action"],
        "incarnation": move["incarnation"],
        "last_vector_store_closed": visible,
        "accepted": move["accepted"],
        "source_read_done": read_done,
        "last_remote_ack": ack,
        "published": move["published"],
        "wait_release": releases.get(move["move_key"]),
        "output_ready": ready,
      })
  slices = None
  if preload:
    slices = check_r5_slices(rows, common, facts, program, progress, launch.inputs, retired)
  reuse_report = None
  if reuse_ranges:
    reuse_report = {
      "schema": "cn_cu_frame_reuse_execution/v1",
      "run": rows[0]["run"],
      "ranges": reuse_ranges,
    }
  return result, slices, reuse_report


def v4_source_lock_summary(policy: dict) -> dict[str, int]:
  """Count external_move vs local_frame source locks projected for a V4 setup_policy."""
  from pipeline_validator.package.cu_policy_contract import project_v4_source_locks

  locks = project_v4_source_locks(policy)
  external = sum(1 for lk in locks if int(lk["producer_kind"]) == 0)
  local = sum(1 for lk in locks if int(lk["producer_kind"]) == 1)
  return {
    "total_locks": len(locks),
    "external_move_locks": external,
    "local_frame_locks": local,
    "expected_reads_total": sum(int(lk["expected_reads"]) for lk in locks),
  }
