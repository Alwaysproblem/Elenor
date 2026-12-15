"""T041: fixed-N schedule evidence from one authenticated R3 Task, in original file order."""

from __future__ import annotations

from itertools import pairwise

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import Parent, Phase

_BLOCKS = range(3)
_LM = {"L1_M0", "L2_M1"}
_MD = {"M1_D0", "M2_D1"}
_LD = {"L1_D0", "L2_D1"}


def _crossings(cell: str, hits: dict[str, dict[str, list[dict]]]) -> dict:
  lm, md, ld, triple = (hits[k] for k in ("L_M", "M_D", "L_D", "L_M_D"))
  # MT prefetch can be concurrent with *loads* of the next block in the AM-only
  # schedule. Disclose this separately: it proves neither MAC service nor a triple.
  allowed_ld = _LD | {"L2_D0"} if cell == "both_double" else _LD
  if (
    lm.keys() - _LM
    or md.keys() - _MD
    or ld.keys() - allowed_ld
    or triple.keys() - {"L2_M1_D0"}
    or (cell in ("serial", "operand_double_only") and (md or ld))
    or (cell in ("serial", "am_double_only") and lm)
  ):
    fail(f"{cell}: forbidden cross-block intersection or direction")
  if cell == "operand_double_only" and lm.keys() != _LM:
    fail("operand_double_only missing L∩M overlap at an adjacent handoff")
  if cell == "am_double_only" and md.keys() != _MD:
    fail("am_double_only missing M∩D overlap at an adjacent handoff")
  if cell == "both_double" and not triple:
    fail("both_double missing triple pipeline overlap L2∩M1∩D0 on one physical row")
  counts: dict = {}
  for kind, groups in hits.items():
    by = "by_triple" if kind == "L_M_D" else "by_pair"
    sizes = {name: len(records) for name, records in groups.items()}
    counts[f"{by}_{kind}"] = sizes
    counts[f"total_cross_{kind}"] = sum(sizes.values())
  return counts


def _common(rows: list[dict], edge: int, offset: int) -> tuple[dict, int]:
  # The frontend/W6 tap is on instance zero, not necessarily the first file row
  # of this edge or the instance granted to the Task.
  start = (edge - rows[0]["edge"]) * 3
  if 0 <= start <= len(rows) - 3:
    for index in range(start, start + 3):
      if rows[index]["instance"] == 0 and rows[index]["edge"] == edge:
        return rows[index], offset + index + 2
  raise CaptureError("INCOMPLETE", f"missing Tile row for seed or WAIT at edge {edge}")


def _schedule(cell: str, phase: Phase, rows: list[dict], offset: int, spans: dict, ack: int) -> dict:
  seeds: dict[str, int] = {}
  waits: dict[str, int] = {}
  seed_lines: dict[str, int] = {}
  wait_lines: dict[str, int] = {}
  ctx = phase.grant.context
  for block in _BLOCKS:
    key = str(block)
    chain = phase.chains[block]
    entry = chain.entry
    seed = chain.parents[0]
    wait = phase.waits.get(entry["logical_slot"])
    if not wait or "success" not in wait:
      raise CaptureError("INCOMPLETE", f"C{block}: missing successful chain WAIT")
    success = uint(wait, "success", 32)
    # _physical and check_success joined the retired WAIT and its full W6 key.
    # RSP_PARK can retire before wakeup: only the matching release closes reuse.
    if wait["action"] != entry or entry["terminal_state"] != "done":
      fail(f"C{block}: WAIT belongs to another or unsuccessful action")
    row, wait_lines[key] = _common(rows, success, offset)
    fields = {
      "ctx_slot": ctx.ctx_slot,
      "ctx_generation": ctx.ctx_generation,
      "logical_slot": entry["logical_slot"],
      "frame_generation": entry["frame_generation"],
      "incarnation": entry["incarnation"],
    }
    release = {**fields, "stage": "wait_release", "tile_id": ctx.tile_id, "scope": 0, "ok": 1}
    if (
      events(row, "closure").count(release) != 1
      or events(row, "frontend").count({**fields, "stage": "wait_success"}) != 1
    ):
      fail(f"C{block}: WAIT lacks its own successful W6 release")
    row, seed_lines[key] = _common(rows, seed.checked, offset)
    if seed.matrix.step != "seed" or not any(
      event["stage"] == "mode" and event["tag"] == seed.tag and uint(event, "accepted", 1)
      for event in events(row, "frontend")
    ):
      fail(f"C{block}: missing checked physical seed")
    load, mac, drain = (spans[key][stage] for stage in "LMD")
    if not (
      load[0] < mac[0] <= mac[1] < drain[0] <= drain[1] < chain.ended < entry["published"] <= success < ack
      and load[1] < mac[1]
      and entry["accepted"] < seed.accepted < seed.checked <= seed.vmert < mac[0]
    ):
      fail(f"C{block}: misordered load, seed, MAC, drain, END, publication, WAIT or ACK")
    seeds[key], waits[key] = seed.checked, success
    if not block:
      continue
    prev = str(block - 1)
    prior = phase.chains[block - 1]
    if not (
      prior.entry["accepted"] < entry["accepted"] < prior.ended
      and waits[prev] < drain[0]
      and (block != 2 or waits["0"] < entry["accepted"])
    ):
      fail(f"C{block}: invalid R3 keepalive, WAIT or AM bank reuse")
    if cell in ("serial", "operand_double_only") and not (
      spans[prev]["D"][1] < entry["accepted"] and waits[prev] < seed.accepted
    ):
      fail(f"{cell}: expected full prior drain before open and WAIT before next seed")
    if cell == "serial" and waits[prev] >= load[0]:
      fail("serial: forbidden block overlap before closing WAIT")
    if cell == "am_double_only" and spans[prev]["M"][1] >= load[0]:
      fail("am_double_only: forbidden next load before previous MAC completion")
  intervals = {}
  for name, stage, end in (("first_load", "L", 0), ("first_mac", "M", 0), ("last_drain", "D", 1)):
    deltas = [spans[str(b)][stage][end] - spans[str(a)][stage][end] for a, b in pairwise(_BLOCKS)]
    if min(deltas) <= 0:
      fail(f"{cell}: misordered {name} across output blocks")
    intervals[name] = deltas
  return {
    "chain_seeds": seeds,
    "chain_waits": waits,
    "chain_seed_lines": seed_lines,
    "chain_wait_lines": wait_lines,
    "intervals": intervals,
  }


def analyze_activity(
  cell: str, rows: list[dict], phase: Phase, owner: dict, *, admission: int, ack: int, row_offset: int
) -> dict:
  """After _window, _physical and check_success, count fires but intersect physical rows, not spans."""
  if cell not in ("serial", "operand_double_only", "am_double_only", "both_double"):
    raise CaptureError("input_error", f"unknown ablation cell {cell!r}")
  if not rows or len(rows) % 3:
    raise CaptureError("INCOMPLETE", "missing N3 activity window")
  if not rows[0]["edge"] <= admission < ack <= rows[-1]["edge"]:
    fail(f"{cell}: admission or ACK outside the captured window")
  grant = phase.grant
  identity = owner_key(owner)
  if (
    len(grant.instances) != 1
    or phase.chains.keys() != set(_BLOCKS)
    or owner != {**grant.context.to_wire_fields(), "task_key": grant.task_key.to_wire_fields()}
  ):
    fail(f"{cell}: expected one granted instance and three chains of the admitted owner")
  (instance,) = grant.instances
  tags: dict[int, Parent] = {}
  sources: dict[int, tuple[int, int, int, int]] = {}
  for block, route in phase.chains.items():
    binding = route.binding
    if (
      binding.grant != grant
      or binding.instance != instance
      or binding.logical_slot != 0
      or binding.chain != block
      or binding.bank != block % 2
      or owner_key(route.entry["owner"]) != identity
    ):
      fail(f"C{block}: foreign owner, phase, instance or R3 AM route")
    step = 0
    for op in route.parents:
      if op.matrix.step != "mac":
        continue
      if op.tag is None or op.tag in tags or op.matrix.binding != binding:
        fail(f"C{block}: missing, duplicate or misrouted MAC tag")
      tags[op.tag] = op
      # Retired TK2 register producers are A[k], A[k+1], B[k], B[k+1].
      # A block alone cannot distinguish a relabeled word within the block.
      if len(op.sources) != 4:
        raise CaptureError("INCOMPLETE", f"C{block}: missing TK2 VLE source")
      for pos, seq in enumerate(op.sources):
        if seq in sources:
          fail("VLE source shared by multiple MAC operands")
        sources[seq] = block, pos // 2, 2 * step + pos % 2, op.group
      step += 1

  next_word = dict.fromkeys(sources, 0)
  spans: dict[str, dict[str, list[int]]] = {str(b): {} for b in _BLOCKS}
  lines: dict[str, dict[str, list[int]]] = {str(b): {} for b in _BLOCKS}
  hits: dict[str, dict[str, list[dict]]] = {kind: {} for kind in ("L_M", "M_D", "L_D", "L_M_D")}
  l_fires = m_fires = d_fires = lanes = 0
  for index, row in enumerate(rows, row_offset):
    if not (row["L"] or row["compute"] or row["D"]):
      continue
    edge = uint(row, "edge", 32)
    if not admission <= edge <= ack:
      fail(f"{cell}: L/M/D outside admission-to-ACK at edge {edge}")
    if (
      row["run"] != rows[0]["run"]
      or row["tile"] != identity[0]
      or row["instance"] != instance
      or owner_key(row["owner"]) != identity
      or uint(row, "phase_generation") != grant.phase_generation
      or uint(row, "logical_slot", 1) != 0
    ):
      fail(f"foreign L/M/D run, Tile, instance, owner or phase at edge {edge}")
    load = mac = drain = None
    if row["L"]:
      item = row["L"][0]
      load = uint(item, "block", 6)
      seq = uint(item, "op_seq", 32)
      source = load, uint(item, "side", 1), uint(item, "row", 5), uint(item, "operand_group", 1)
      if (
        len(row["L"]) != uint(row, "l_fire", 1)
        or uint(item, "valid_bytes") != 4
        or uint(item, "ctx_slot", 1) != identity[1]
        or uint(item, "ctx_generation") != identity[2]
        or uint(item, "phase_generation") != grant.phase_generation
        or sources.get(seq) != source
        or uint(item, "word", 3) != next_word[seq]
      ):
        fail(f"wrong L owner, phase, VLE source or RAM transfer at edge {edge}")
      next_word[seq] += 1
      l_fires += 1
    row_lanes = 0
    for event in row["compute"]:
      parent = tags.get(uint(event, "tag"))
      valid = uint(event, "valid_lanes", 32)
      if (
        parent is None
        or event["stage"] != "bf16_pe_accept"
        or not valid
        or uint(event, "mask").bit_count() != 2 * valid
        or uint(event, "mt_index", 4) != 4 * parent.matrix.binding.bank
        or (mac is not None and mac != parent.matrix.binding.chain)
      ):
        fail(f"unknown or mixed MAC source, bank or invalid PE acceptance at edge {edge}")
      mac = parent.matrix.binding.chain
      row_lanes += valid
      m_fires += 1
    if mac is not None:
      if phase.chains[mac].macs.get(edge) != row_lanes:
        fail(f"MAC lanes differ from physical replay at edge {edge}")
      lanes += row_lanes
    if row["D"]:
      item = row["D"][0]
      drain = uint(item, "logical_chain", 6)
      chain = phase.chains.get(drain)
      if (
        chain is None
        or len(row["D"]) != (uint(row, "d_valid", 1) & uint(row, "d_ready", 1))
        or uint(item, "move_key", 32) != chain.entry["move_key"]
        or uint(item, "am_bank", 1) != chain.binding.bank
        or uint(item, "row_beat", 8) != chain.drain_edges.get(edge)
      ):
        fail(f"D source or handshake differs from physical replay at edge {edge}")
      d_fires += 1
    for stage, ordinal in (("L", load), ("M", mac), ("D", drain)):
      if ordinal is None:
        continue
      key = str(ordinal)
      if stage not in spans[key]:
        spans[key][stage] = [edge, edge]
        lines[key][stage] = [index + 2, index + 2]
      else:
        spans[key][stage][1] = edge
        lines[key][stage][1] = index + 2

    # One M edge may have several PE accepts. All have been checked; reference
    # the first, and never combine records from separate rows of an edge.
    if load is not None and mac is not None and load != mac:
      hits["L_M"].setdefault(f"L{load}_M{mac}", []).append(_ref(edge, index, L=0, compute=0))
    if mac is not None and drain is not None:
      hits["M_D"].setdefault(f"M{mac}_D{drain}", []).append(_ref(edge, index, compute=0, D=0))
    if load is not None and drain is not None:
      hits["L_D"].setdefault(f"L{load}_D{drain}", []).append(_ref(edge, index, L=0, D=0))
      if mac is not None and load != mac:
        name = f"L{load}_M{mac}_D{drain}"
        hits["L_M_D"].setdefault(name, []).append(_ref(edge, index, L=0, compute=0, D=0))

  if any(len(stages) != 3 for stages in spans.values()):
    raise CaptureError("INCOMPLETE", "missing block L/M/D evidence")
  counts = _crossings(cell, hits)
  # One 32-byte VLE supplies eight L words. Keep event totals distinct from
  # the edge counts above and reconcile them with the physical replay.
  if (
    l_fires != 8 * len(sources)
    or m_fires != sum(sum(p.strips) for p in tags.values())
    or lanes != sum(p.pairs for p in tags.values())
    or d_fires != sum(len(c.drain_edges) for c in phase.chains.values())
  ):
    fail(f"{cell}: incomplete L/M/D fire coverage for the replayed sources")
  schedule = _schedule(cell, phase, rows, row_offset, spans, ack)
  first, last = spans["0"]["L"][0], spans["2"]["D"][1]
  return {
    **schedule,
    "granted_instance": instance,
    "l_fires": l_fires,
    "m_fires": m_fires,
    "m_valid_lanes": lanes,
    "d_fires": d_fires,
    "block_edge_spans": spans,
    "block_line_spans": lines,
    "cross_block_counts": counts,
    "witnesses": {name: records for groups in hits.values() for name, records in groups.items()},
    "partition": {
      "admission_edge": admission,
      "first_l_edge": first,
      "last_d_edge": last,
      "ack_edge": ack,
      "prefix_edges": first - admission,
      "stage_edges": last - first + 1,
      "suffix_edges": ack - last,
      "total_edges": ack - admission + 1,
    },
  }


def _ref(edge: int, index: int, **positions: int) -> dict:
  return {"edge": edge, "row_index": index, "line": index + 2, **positions}
