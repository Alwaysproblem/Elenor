"""T005 positive-run witnesses, after check_n1 has authenticated the cold P1 window.

The loaded policy authorizes ranges. The sealed ELF audit determines how often each
slot executes. Neither proves what the Tile actually submitted or sent to Group.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from typing import NoReturn

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, owner_key, uint
from pipeline_validator.cosim.memory_service import MEM_OP_READ, MEM_OP_WRITE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH


def _missing(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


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
) -> tuple[list[dict], list[dict]]:
  """Join action selectors to policy ordinals and then to W1's live binding IDs."""
  owner = owner_key(admission["owner"])
  if owner[0] != 0 or owner[1] not in (0, 1) or set(facts["frame_bases"]) != {owner[1]}:
    fail("expected one admitted C2 Context on Tile 0")
  policy = kernel["setup_policy"]
  bindings = policy["bindings"]
  views = {v["desc_index"]: v for v in admission["bindings"]}
  regions = {r["name"]: r for r in kernel["frame_envelope"]["regions"]}
  if len(views) != len(bindings) or len({v["binding_id"] for v in views.values()}) != len(bindings):
    fail("W1 descriptor set differs from sealed bindings")
  for i, operand in enumerate([*kernel["ins"], *kernel["outs"]]):
    region, view = regions[operand["actual_view"]], views[i]
    if (
      view["frame_offset"] != region["offset"]
      or view["bytes"] != region["size_bytes"]
      or view["bytes"] != bindings[i]["byte_length"]
      or view["dir_in"] != int(i < len(kernel["ins"]))
    ):
      fail("admitted operand layout differs from sealed Frame")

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
      or action["incarnation"] != counts[slot]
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
    # The K-major L2 view is linear. The two live Frame halves are
    # independently recycled; the third input overwrites the first half.
    local = offset % (2 * size) if buffered else offset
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
