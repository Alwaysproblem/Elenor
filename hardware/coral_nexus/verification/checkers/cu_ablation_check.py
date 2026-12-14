"""T013 fixed-instance-count four-cell double-buffering ablation offline grader.

Grades the four pre-registered fixed-N ablation cells (`cu_prereg.yaml`):
  - `serial`:               groups=(0,0,0), single L1 half, strictly serialized AM & moves
  - `operand_double_only`:  groups=(0,1,0), dual L1 halves, cross-block |L∩M|>0, |M∩D|==0
  - `am_double_only`:       groups=(0,0,0), single L1 half, cross-block |L∩M|==0, |M∩D|>0
  - `both_double`:          groups=(0,1,0), dual L1 halves, |L(C2)∩M(C1)∩D(C0)|>0 (`cu_pipeline3`)

All four cells execute on the identical `cu_c2_n3` R3 operand-stream hardware datapath with
`task_pairs=1` (1 physical VME instance leased), identical 3-block inputs, identical C047 raw
FP32 D words, identical TK2/RVV flags, and bit-identical final Y output (1536 B).
Because R3 single-phase slot keepalive (`cu_progress.py:237-241`, `716-717`) requires opening the
next chain on the alternate bank across `CHAIN_END`, `serial` and `operand_double_only` open the
alternate bank strictly *after* all 16 drain rows finish and wait for the old chain *before*
seeding the next chain (`wait(i) < seed(i+1)` and `|M(j)∩D(i)| == 0`).

Facts-only (`threshold_evaluated: false`, `perf_verdict: "facts_only"`). Never invents thresholds.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_closure import check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  read_pair,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing, _pair_requests
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _chain_report,
  _drain_digest,
  _physical,
  _window,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import (
  Phase,
  bind_phase,
  replay_instructions,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _LINE, _SIDE, _reference
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract
from pipeline_validator.package import PackageError, parse_strict

ABLATION_CELLS = ("serial", "operand_double_only", "am_double_only", "both_double")
CELL_REPORT_SCHEMA = "cn_cu_ablation_cell/v1"
SUITE_REPORT_SCHEMA = "cn_cu_ablation_suite/v1"
EXPECTED_BANKS = (0, 1, 0)
EXPECTED_GROUPS: dict[str, tuple[int, int, int]] = {
  "serial": (0, 0, 0),
  "operand_double_only": (0, 1, 0),
  "am_double_only": (0, 0, 0),
  "both_double": (0, 1, 0),
}
EXPECTED_HALF_MODE: dict[str, str] = {
  "serial": "single_half",
  "operand_double_only": "dual_half",
  "am_double_only": "single_half",
  "both_double": "dual_half",
}


def _sha(path: Path) -> str:
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _load_json_strict(path: Path) -> dict[str, Any]:
  try:
    obj = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, ValueError, PackageError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed JSON {path.name}: {exc}") from exc
  if not isinstance(obj, dict):
    raise CaptureError("INCOMPLETE", f"expected JSON object in {path.name}")
  return obj


def _enforce_governance(*, threshold_evaluated: bool, design_only: bool) -> None:
  obs_contract.check_contract_has_no_threshold()
  if design_only:
    fail("CU_DESIGN_AS_MEASURED: design declarations are not measured ablation evidence")
  if threshold_evaluated:
    fail("CU_THRESHOLD_INVENTED: ablation grading is facts-only (no approved threshold)")


def _bind_ablation_moves(
  facts: dict[str, Any],
  admission: dict[str, Any],
  kernel: dict[str, Any],
  incarnations: dict[str, int],
  blocks: int,
  *,
  single_half: bool,
) -> list[dict[str, Any]]:
  """Strict ablation move binder preserving every `_bind` invariant for single- or dual-half L1."""
  policy = kernel["setup_policy"]
  owner = owner_key(admission["owner"])
  if owner[0] != 0 or owner[1] not in (0, 1) or set(facts["frame_bases"]) != {owner[1]}:
    fail("expected one admitted C2 Context on Tile 0")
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
    if h["stage"] == "half_wait":
      half_waits[h["op_seq"], h["action"]].append(h["edge"])
      continue
    if h["stage"] != "order_wait":
      fail("unexpected helper fault on positive run")
    waits[h["op_seq"], h["action"]].append(h["edge"])

  counts: Counter[str] = Counter()
  moves: list[dict[str, Any]] = []
  phases: list[dict[str, Any]] = []
  chains: list[dict[str, Any]] = []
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
    buffered = bool(view["dir_in"])
    size, remainder = divmod(view["bytes"], blocks if buffered else 1)
    if remainder or not size or action["length"] != size:
      fail("move does not cover one complete logical subrange")
    offset = action["l2_offset"] - view["binding_offset"]
    local = 0 if (buffered and single_half) else (offset % (2 * size) if buffered else offset)
    if (
      action["binding"] != view["binding_id"]
      or action["binding_generation"] != view["binding_generation"]
      or action["inbound"] != view["dir_in"]
      or action["inbound"] != int(rule["direction"] == "l2_to_frame")
      or rule["carrier"] != "static_index"
      or rule["byte_length"] != size
      or action["l2_offset"] != rule["l2_offset"]
      or action["frame_offset"] != rule["frame_offset"]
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
    held = half_waits.pop((action["op_seq"], idx), [])
    if held and (not buffered or held[-1] >= action["accepted"]):
      fail("half wait outside inbound move offer")
    moves.append(
      {
        **action,
        "name": binding["name"],
        "block": offset // size,
        "order_wait_edges": waiting,
        "half_wait_edges": held,
      }
    )
  if waits or half_waits:
    fail("unmatched helper stall")
  if counts != incarnations:
    _missing("missing sealed event incarnations")
  if len(phases) != 1 or len(chains) != blocks:
    fail("matrix lease count differs from expected blocks")
  for chain in chains:
    if phases[0]["published"] >= chain["accepted"]:
      fail("chain before phase grant")
  return moves


def _verify_numeric_blocks(
  phase: Phase,
  case: Any,
  moves: list[dict[str, Any]],
  facts: dict[str, Any],
  common: list[dict[str, Any]],
  output: bytes,
) -> list[dict[str, Any]]:
  """Independently verify all 3 blocks against C047 (VLE16 reads, raw FP32 D words, flags, Y)."""
  first = common[0]["edge"]
  reads = [v for v in facts["vectors"] if not v["write"] and v["accepted"] <= phase.released]
  by_seq = {v["op_seq"]: v for v in reads}
  if len(reads) != 192 or len(by_seq) != 192 or by_seq.keys() != phase.loads.keys():
    fail(f"expected 192 distinct VLE16 producers before release, got {len(reads)}")
  inbound = {}
  for m in moves:
    if m["inbound"]:
      side = 0 if m["name"] == "A" else 1 if m["name"] == "B" else -1
      key = (m["block"], side)
      if side not in (0, 1) or key in inbound or m["length"] != _SIDE:
        fail("expected one 1024 B A/B move per ablation block")
      inbound[key] = m
  if len(inbound) != 6:
    fail(f"expected 6 inbound A/B moves, got {len(inbound)}")
  base = facts["frame_bases"][phase.grant.context.ctx_slot]
  numeric: list[dict[str, Any]] = []
  for block in range(3):
    chain = phase.chains[block]
    macs = [p for p in chain.parents if p.matrix.step == "mac"]
    if len(macs) != 16:
      fail(f"block {block}: expected 16 TK2 MAC parents, got {len(macs)}")
    payloads: list[bytes] = []
    for side in range(2):
      m = inbound[block, side]
      data = case.inputs[m["name"]]
      if len(data) != 3 * _SIDE:
        fail("wrong K-major 3-block input extent")
      block_bytes = data[block * _SIDE : (block + 1) * _SIDE]
      payloads.append(block_bytes)
      wait = phase.waits[m["logical_slot"]]
      for row in range(32):
        seq = macs[row // 2].sources[side * 2 + row % 2]
        if seq not in by_seq:
          fail(f"block {block}: missing retired VLE16 producer op_seq={seq}")
        read = by_seq.pop(seq)
        closed = read["closed"]
        if (
          read["subop"] != 0
          or read["length"] != _LINE.size
          or read["address"] != base + m["frame_offset"] + row * _LINE.size
          or not wait["success"] < read["accepted"] < closed <= phase.loads[seq]
          or wait["op_seq"] >= seq
        ):
          fail(f"block {block}: VLE16 read differs from waited MOVE span or K row")
        rsp = common[closed - first]["vector"]
        if uint(rsp, "mask", 32) != 0xFFFFFFFF:
          fail("incomplete W4 vector response mask")
        expected_words = _LINE.unpack_from(block_bytes, row * _LINE.size)
        if tuple(rsp["data"]) != expected_words:
          fail(f"block {block}: VLE16 response words differ from sealed input")
    tile, tk2_flags, _bf16, expected_y, expected_rvv = _reference(
      payloads[0], payloads[1], case.chain_last_tn[block]
    )
    if tuple(p.flags for p in macs) != tk2_flags:
      fail(f"block {block}: TK2 parent flags differ from C047 oracle")
    if any(tuple(words) != ref for words, ref in zip(chain.drain_words, tile, strict=True)):
      fail(f"block {block}: raw FP32 D words differ from C047 ROD accumulator")
    actual_y = output[512 * block : 512 * (block + 1)]
    if actual_y != expected_y or case.chain_rvv_flags[block] != expected_rvv:
      fail(f"block {block}: post-ReLU Y bytes or RVV flags differ from C047 oracle")
    numeric.append(
      {
        "block": block,
        "last_tn": case.chain_last_tn[block],
        "fp32_sha256": hashlib.sha256(
          b"".join(w.to_bytes(4, "little") for r in tile for w in r)
        ).hexdigest(),
        "y_sha256": hashlib.sha256(expected_y).hexdigest(),
        "rvv_flags": expected_rvv,
        "tk2_flags": list(tk2_flags),
      }
    )
  return numeric


def _extract_lmd_sets(rows: list[dict[str, Any]], phase: Phase, owner: dict[str, Any]) -> dict[str, Any]:
  """Collect exact per-block DUT edge sets L(b), M(b), D(b) on the single granted VME instance."""
  (inst,) = phase.grant.instances
  grant_gen = phase.grant.phase_generation
  tag_to_block: dict[int, int] = {}
  for block, chain in phase.chains.items():
    for parent in chain.parents:
      if parent.matrix.step == "mac" and parent.tag is not None:
        tag_to_block[parent.tag] = block

  l_edges: dict[int, dict[int, int]] = {0: {}, 1: {}, 2: {}}
  m_edges: dict[int, dict[int, tuple[int, int]]] = {0: {}, 1: {}, 2: {}}
  d_edges: dict[int, dict[int, int]] = {0: {}, 1: {}, 2: {}}
  l_fires = 0
  m_fires = 0
  d_fires = 0
  m_valid_lanes = 0

  for index, row in enumerate(rows):
    if row["instance"] != inst:
      continue
    edge = row["edge"]
    if row["l_fire"]:
      item = row["L"][0]
      blk = uint(item, "block", 6)
      if blk not in l_edges:
        fail(f"unexpected L block {blk}")
      l_edges[blk][edge] = index
      l_fires += 1
    for pos, event in enumerate(row["compute"]):
      if event["stage"] == "bf16_pe_accept" and event["valid_lanes"] > 0 and event["mask"] != 0:
        tag = uint(event, "tag")
        if tag not in tag_to_block:
          fail(f"unknown MAC tag {tag} at edge {edge}")
        blk = tag_to_block[tag]
        m_edges[blk].setdefault(edge, (index, pos))
        m_fires += 1
        m_valid_lanes += int(event["valid_lanes"])
    if row["D"] and row["owner"] == owner and row["phase_generation"] == grant_gen:
      blk = uint(row["D"][0], "logical_chain", 6)
      if blk not in d_edges:
        fail(f"unexpected D logical_chain {blk}")
      d_edges[blk][edge] = index
      d_fires += 1

  for blk in range(3):
    if not l_edges[blk] or not m_edges[blk] or not d_edges[blk]:
      fail(f"block {blk}: incomplete L/M/D hardware activity on granted instance {inst}")

  return {
    "instance": inst,
    "l_edges": l_edges,
    "m_edges": m_edges,
    "d_edges": d_edges,
    "l_fires": l_fires,
    "m_fires": m_fires,
    "d_fires": d_fires,
    "m_valid_lanes": m_valid_lanes,
  }


def _witness_rows(
  edges: list[int],
  *,
  l_map: dict[int, int] | None = None,
  m_map: dict[int, tuple[int, int]] | None = None,
  d_map: dict[int, int] | None = None,
  limit: int = 8,
) -> list[dict[str, int]]:
  out: list[dict[str, int]] = []
  for edge in edges[:limit]:
    entry: dict[str, int] = {"edge": edge}
    idx: int | None = None
    if l_map is not None:
      idx = l_map[edge]
      entry["L"] = 0
    if m_map is not None:
      m_idx, pos = m_map[edge]
      if idx is not None and idx != m_idx:
        fail(f"L/M attributed to different raw rows at edge {edge}")
      idx = m_idx
      entry["compute"] = pos
    if d_map is not None:
      d_idx = d_map[edge]
      if idx is not None and idx != d_idx:
        fail(f"M/D attributed to different raw rows at edge {edge}")
      idx = d_idx
      entry["D"] = 0
    assert idx is not None
    entry["row_index"] = idx
    entry["line"] = idx + 2
    out.append(entry)
  return out


def grade_ablation_cell(
  normal: Path,
  passive: Path,
  *,
  cell: str,
  case: Any,
  program: Any,
  kernel: dict[str, Any],
  progress: dict[str, Any],
  expected_identity: Mapping[str, Any],
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Grade one paired normal/passive fixed-N ablation cell on `cu_c2_n3`."""
  _enforce_governance(threshold_evaluated=threshold_evaluated, design_only=design_only)
  if cell not in ABLATION_CELLS:
    raise CaptureError("input_error", f"unknown ablation cell {cell!r}")

  rows, window = read_pair(normal, passive, instances=3)
  if (normal / "services.json").read_bytes() != (passive / "services.json").read_bytes():
    fail(f"{cell}: passive observation changed services.json")
  services = _load_json_strict(passive / "services.json")
  if services.get("unclosed") or services.get("residual_pending") or services.get("faults"):
    fail(f"{cell}: unclosed, residual_pending, or fault records present")
  for path in (normal, passive):
    manifest = _load_json_strict(path / "manifest.json")
    expected_m = dict(expected_identity) | {
      "mode": path.name,
      "nonce": manifest.get("nonce"),
      "admissions": window["admissions"],
    }
    if manifest != expected_m:
      raise CaptureError("input_error", f"{cell}/{path.name}: manifest differs from expected run identity")

  first = uint(window, "first_edge", 32)
  last = uint(window["status"]["0"], "posedge_count", 32)
  task_win = services.get("task_window")
  if not isinstance(task_win, dict):
    raise CaptureError("INCOMPLETE", f"{cell}: missing task_window L2-ACK edge mapping in services.json")
  adm_edge = uint(task_win, "admission_edge", 32)
  ack_edge = uint(task_win, "final_l2_ack_edge", 32)
  if not (first <= adm_edge < ack_edge <= last):
    fail(f"{cell}: invalid task_window edges [{adm_edge}..{ack_edge}] outside [{first}..{last}]")
  task_window_edges = ack_edge - adm_edge + 1

  expected_retires = sum(progress["effective_forms"].values())
  if uint(services, "retirements", 32) != expected_retires:
    fail(f"{cell}: retirement count {services['retirements']} != ELF proof {expected_retires}")

  common = _window(rows, first, last, 3)
  facts = _check_services(common, window["admissions"], work={0: case.pairs}, outcome="done", multi=True)
  if len(window["admissions"]) != 1 or window["admissions"][0]["owner"]["ctx_slot"] != 0:
    fail(f"{cell}: expected single ctx0 admission")
  adm = window["admissions"][0]
  owner = adm["owner"]

  expected_y = case.outputs["Y"]
  actual_y = (passive / "ctx0_Y.bin").read_bytes()
  if actual_y != expected_y or window["outputs"] != {"ctx0_Y": hashlib.sha256(expected_y).hexdigest()}:
    fail(f"{cell}: output Y bytes differ from independent C047 oracle")
  flags_list = events(window, "flags")
  if flags_list != [
    {"ctx_slot": 0, "ctx_generation": owner["ctx_generation"], "vme": case.vme_flags, "rvv": case.rvv_flags}
  ]:
    fail(f"{cell}: flag snapshot differs from independent C047 oracle")

  policy = kernel["setup_policy"]
  if policy["task_pairs"] != 1:
    fail(f"{cell}: fixed-N ablation requires task_pairs=1")
  moves = _bind_ablation_moves(
    facts,
    adm,
    kernel,
    progress["event_incarnations"],
    case.blocks,
    single_half=(EXPECTED_HALF_MODE[cell] == "single_half"),
  )
  phase = bind_phase(adm, facts["actions"], kernel, program, progress, 3, 1, stream=True)
  _pair_requests(moves, adm, case.outputs, services["requests"])

  retire_path = passive / "retirements.jsonl"
  retire_id = replay_instructions(
    retire_path, {0: phase}, {0: program}, {0: kernel}, {0: progress}, first, last
  )
  counts = Counts()
  _physical(rows, common, {0: phase}, 3, counts)
  check_success(common, {0: phase}, window["admissions"], facts["actions"], {0: progress})

  chains_report = [
    _chain_report(chain, case.chain_pairs[i], case.chain_vme_flags[i], case.chain_last_tn[i])
    for i, chain in sorted(phase.chains.items())
  ]
  drain_sha = _drain_digest(phase.chains)
  if drain_sha != case.drain_sha256:
    fail(f"{cell}: pre-ReLU drain digest differs from independent C047 oracle")
  numeric = _verify_numeric_blocks(phase, case, moves, facts, common, actual_y)

  # Structural policy & hardware L/M/D verification
  banks = tuple(phase.chains[b].binding.bank for b in range(3))
  groups = tuple(
    next(op["operand_group"] for op in policy["operations"] if op["chain"] == b and op["step"] == "mac")
    for b in range(3)
  )
  a_offsets = tuple(m["frame_offset"] for m in sorted(moves, key=lambda x: x["block"]) if m["name"] == "A")
  half_mode = "single_half" if len(set(a_offsets)) == 1 else "dual_half"
  if banks != EXPECTED_BANKS:
    fail(f"{cell}: expected R3 slot-keepalive banks {EXPECTED_BANKS}, got {banks}")
  if groups != EXPECTED_GROUPS[cell]:
    fail(f"{cell}: expected operand groups {EXPECTED_GROUPS[cell]}, got {groups}")
  if half_mode != EXPECTED_HALF_MODE[cell]:
    fail(f"{cell}: expected L1 half mode {EXPECTED_HALF_MODE[cell]}, got {half_mode} ({a_offsets})")

  lmd = _extract_lmd_sets(rows, phase, owner)
  l_e, m_e, d_e = lmd["l_edges"], lmd["m_edges"], lmd["d_edges"]

  cross_lm: dict[str, list[int]] = {}
  cross_md: dict[str, list[int]] = {}
  cross_lmd: dict[str, list[int]] = {}
  for j in range(3):
    for i in range(3):
      if j != i:
        lm = sorted(l_e[j].keys() & m_e[i].keys())
        md = sorted(m_e[j].keys() & d_e[i].keys())
        if lm:
          cross_lm[f"L{j}_M{i}"] = lm
        if md:
          cross_md[f"M{j}_D{i}"] = md
  for k in range(3):
    for j in range(3):
      for i in range(3):
        if len({k, j, i}) == 3:
          tri = sorted(l_e[k].keys() & m_e[j].keys() & d_e[i].keys())
          if tri:
            cross_lmd[f"L{k}_M{j}_D{i}"] = tri

  total_cross_lm = sum(len(v) for v in cross_lm.values())
  total_cross_md = sum(len(v) for v in cross_md.values())
  total_cross_lmd = sum(len(v) for v in cross_lmd.values())

  # Chain seed & wait edges for serialized AM / move lifetime proof
  wait_edges = {b: phase.waits[phase.chains[b].entry["logical_slot"]]["success"] for b in range(3)}
  seed_edges = {
    b: next(p.checked for p in phase.chains[b].parents if p.matrix.step == "seed") for b in range(3)
  }

  witnesses: dict[str, Any] = {}
  if cell == "serial":
    if total_cross_lm != 0 or total_cross_md != 0 or total_cross_lmd != 0:
      fail(f"serial cell must have zero cross-block overlap, got LM={total_cross_lm}, MD={total_cross_md}")
    if not (
      max(d_e[0]) < min(l_e[1])
      and wait_edges[0] < seed_edges[1]
      and max(d_e[1]) < min(l_e[2])
      and wait_edges[1] < seed_edges[2]
    ):
      fail("serial cell failed strict serialized block lifetime ordering")
  elif cell == "operand_double_only":
    lm10 = cross_lm.get("L1_M0", [])
    lm21 = cross_lm.get("L2_M1", [])
    if not lm10 or not lm21:
      fail(f"operand_double_only missing L∩M overlap: |L1∩M0|={len(lm10)}, |L2∩M1|={len(lm21)}")
    if total_cross_md != 0 or total_cross_lmd != 0:
      fail(f"operand_double_only must have zero M∩D and triple overlap, got MD={total_cross_md}")
    if not (wait_edges[0] < seed_edges[1] and wait_edges[1] < seed_edges[2]):
      fail("operand_double_only violated serialized AM wait < next seed invariant")
    witnesses["L1_M0"] = _witness_rows(lm10, l_map=l_e[1], m_map=m_e[0])
    witnesses["L2_M1"] = _witness_rows(lm21, l_map=l_e[2], m_map=m_e[1])
  elif cell == "am_double_only":
    md10 = cross_md.get("M1_D0", [])
    md21 = cross_md.get("M2_D1", [])
    if total_cross_lm != 0 or total_cross_lmd != 0:
      fail(f"am_double_only must have zero cross-block L∩M and triple overlap, got LM={total_cross_lm}")
    if not md10 or not md21:
      fail(f"am_double_only missing M∩D overlap: |M1∩D0|={len(md10)}, |M2∩D1|={len(md21)}")
    witnesses["M1_D0"] = _witness_rows(md10, m_map=m_e[1], d_map=d_e[0])
    witnesses["M2_D1"] = _witness_rows(md21, m_map=m_e[2], d_map=d_e[1])
  else:  # both_double
    lm21 = cross_lm.get("L2_M1", [])
    md10 = cross_md.get("M1_D0", [])
    tri = cross_lmd.get("L2_M1_D0", [])
    if not lm21 or not md10 or not tri:
      fail(
        f"both_double missing triple pipeline overlap: "
        f"|L2∩M1|={len(lm21)}, |M1∩D0|={len(md10)}, |L2∩M1∩D0|={len(tri)}"
      )
    witnesses["L2_M1_D0"] = _witness_rows(tri, l_map=l_e[2], m_map=m_e[1], d_map=d_e[0])

  obs_edges = last - first + 1
  useful_macs = int(case.pairs)
  return {
    "schema": CELL_REPORT_SCHEMA,
    "verdict": "PASS",
    "cell": cell,
    "target": "cu_c2_n3",
    "granted_instance": lmd["instance"],
    "task_pairs": 1,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "banks": list(banks),
    "r3_slot_keepalive_note": (
      "R3 single-phase keepalive uses banks=[0,1,0]; AM serialization in serial/operand_double_only "
      "is enforced and verified by |M(j)∩D(i)|==0 and wait(i) < seed(i+1)."
    ),
    "operand_groups": list(groups),
    "l1_half_mode": half_mode,
    "first_edge": first,
    "last_edge": last,
    "observation_window_edges": obs_edges,
    "admission_edge": adm_edge,
    "final_l2_ack_edge": ack_edge,
    "task_window_edges": task_window_edges,
    "group_cycles": uint(services, "cycles", 32),
    "retirements": expected_retires,
    "retirement_identity_sha256": retire_id,
    "useful_macs": useful_macs,
    "effective_macs_per_task_edge": round(useful_macs / task_window_edges, 6),
    "effective_macs_per_observation_edge": round(useful_macs / obs_edges, 6),
    "l_fires": lmd["l_fires"],
    "m_fires": lmd["m_fires"],
    "d_fires": lmd["d_fires"],
    "m_valid_lanes": lmd["m_valid_lanes"],
    "cross_block_counts": {
      "total_cross_L_M": total_cross_lm,
      "total_cross_M_D": total_cross_md,
      "total_cross_L_M_D": total_cross_lmd,
      "by_pair_L_M": {k: len(v) for k, v in sorted(cross_lm.items())},
      "by_pair_M_D": {k: len(v) for k, v in sorted(cross_md.items())},
      "by_triple_L_M_D": {k: len(v) for k, v in sorted(cross_lmd.items())},
    },
    "chain_waits": {str(k): v for k, v in wait_edges.items()},
    "chain_seeds": {str(k): v for k, v in seed_edges.items()},
    "block_edge_spans": {
      str(b): {
        "L": [min(l_e[b]), max(l_e[b])],
        "M": [min(m_e[b]), max(m_e[b])],
        "D": [min(d_e[b]), max(d_e[b])],
      }
      for b in range(3)
    },
    "witnesses": witnesses,
    "chains": chains_report,
    "numeric": numeric,
    "drain_sha256": drain_sha,
    "y_sha256": hashlib.sha256(actual_y).hexdigest(),
    "vme_flags": case.vme_flags,
    "rvv_flags": case.rvv_flags,
    "edges_sha256": _sha(passive / "edges.jsonl"),
    "retirements_sha256": _sha(retire_path),
  }


def grade_ablation_suite(
  cell_reports: Mapping[str, dict[str, Any]],
  *,
  library_sha256: str,
  threshold_evaluated: bool = False,
  design_only: bool = False,
) -> dict[str, Any]:
  """Cross-verify all four ablation cells share identical outputs/MACs and compute facts-only ratios."""
  _enforce_governance(threshold_evaluated=threshold_evaluated, design_only=design_only)
  if set(cell_reports) != set(ABLATION_CELLS):
    fail(f"incomplete ablation suite: expected {ABLATION_CELLS}, got {sorted(cell_reports)}")
  y_digests = {rep["y_sha256"] for rep in cell_reports.values()}
  mac_counts = {rep["useful_macs"] for rep in cell_reports.values()}
  flags_set = {(rep["vme_flags"], rep["rvv_flags"]) for rep in cell_reports.values()}
  if len(y_digests) != 1 or len(mac_counts) != 1 or len(flags_set) != 1:
    fail("ablation cells disagree on final Y digest, useful MACs, or (VME, RVV) flags")
  for cell, rep in cell_reports.items():
    if rep.get("verdict") != "PASS" or rep.get("cell") != cell:
      fail(f"ablation cell {cell} did not PASS")

  serial = cell_reports["serial"]
  serial_task = serial["task_window_edges"]
  serial_obs = serial["observation_window_edges"]
  comparison = {}
  for cell in ABLATION_CELLS:
    rep = cell_reports[cell]
    comparison[cell] = {
      "task_window_edges": rep["task_window_edges"],
      "observation_window_edges": rep["observation_window_edges"],
      "effective_macs_per_task_edge": rep["effective_macs_per_task_edge"],
      "task_window_speedup_vs_serial": round(serial_task / rep["task_window_edges"], 6),
      "observation_window_speedup_vs_serial": round(serial_obs / rep["observation_window_edges"], 6),
      "total_cross_L_M": rep["cross_block_counts"]["total_cross_L_M"],
      "total_cross_M_D": rep["cross_block_counts"]["total_cross_M_D"],
      "total_cross_L_M_D": rep["cross_block_counts"]["total_cross_L_M_D"],
    }
  return {
    "schema": SUITE_REPORT_SCHEMA,
    "verdict": "PASS",
    "target": "cu_c2_n3",
    "library_sha256": library_sha256,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "shared_y_sha256": next(iter(y_digests)),
    "shared_useful_macs": next(iter(mac_counts)),
    "shared_flags": {"vme": serial["vme_flags"], "rvv": serial["rvv_flags"]},
    "comparison": comparison,
    "cells": {cell: cell_reports[cell] for cell in ABLATION_CELLS},
  }
