"""T-09: compare an accepted scalar load response, physical ROB head and native retire lanes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .abi import NativeRetirement


def check_retire_head(path: Path, cycles: int, lanes: list[tuple[int, NativeRetirement]]) -> dict[str, Any]:
  """Return observed facts or reject the witness; a parked Context or an empty ROB is not a stalled head."""
  loads: dict[tuple[int, int], int] = {}
  first = last = released = None
  sample: tuple[int, int, int, int] | None = None
  count = 0
  trailer = False
  sha = hashlib.sha256()
  with path.open("rb") as stream:
    for number, line in enumerate(stream, 1):
      sha.update(line)
      row = json.loads(line)
      if number == 1:
        if row.get("schema") != "cn_probe_issue/v1" or row.get("tile") != 0:
          raise ValueError("T09: wrong issue probe header")
        continue
      if trailer:
        raise ValueError("T09: records after probe trailer")
      event = row.get("event")
      if event == "end":
        if row.get("complete") is not True or row.get("records") != number:
          raise ValueError("T09: incomplete issue stream")
        trailer = True
      elif event == "scalar_load_accepted":
        identity = (row["key"], row["pc"])
        if identity in loads:
          raise ValueError("T09: duplicate accepted load identity")
        loads[identity] = row["edge"]
      elif event == "scalar_head_hold":
        edge, stage = row["edge"], row["stage"]
        key, pc, inst, data = row["rsp_key"], row["rsp_pc"], row["inst"], row["data"]
        if (
          row["head_live"] != 1
          or row["head_key"] != key
          or row["head_pc"] != pc
          or key >> 56 != 0
          or inst & 0x707F != 0x2003
        ):
          raise ValueError(f"T09: edge {edge} does not hold the matching live lw at the ROB head")
        if first is None:
          if stage != 1 or (key, pc) not in loads or loads[key, pc] >= edge:
            raise ValueError("T09: no matching accepted scalar request before holding its completion")
          sample = (key, pc, inst, data)
          first = edge
        elif (
          released is not None
          or stage not in (2, 6)
          or last is None
          or edge != last + 1
          or sample != (key, pc, inst, data)
        ):
          raise ValueError(f"T09: head/response changed or missing hold edge at {edge}")
        if stage == 6:
          released = edge
        last = edge
        count += 1
  if not trailer or sample is None or first is None or released is None or released - first != cycles:
    raise ValueError("T09: unproven hold length or missing completion delivery")
  key, pc, inst, data = sample
  gen, seq, subop = (key >> 40) & 0xFFFF, (key >> 8) & 0xFFFFFFFF, key & 0xFF
  peers: list[int] = []
  retired = []
  for tile, lane in lanes:
    if tile != 0:
      raise ValueError("T09: unexpected Tile")
    edge = lane.edge_ordinal
    ctx = lane.field("ctx_slot")
    if first < edge < released:
      if ctx == 0:
        raise ValueError("T09: A retired while its matching load was still held")
      if ctx == 1:
        peers.append(edge)
    if (ctx, lane.field("ctx_generation"), lane.field("op_seq"), lane.field("subop_id")) == (
      0,
      gen,
      seq,
      subop,
    ):
      if (
        edge < released
        or lane.field("pc") != pc
        or lane.field("instruction") != inst
        or lane.field("trap")
        or lane.field("raw_debug_idx") != (inst >> 7 & 31)
        or lane.field("scalar_data_low32") != data
      ):
        raise ValueError("T09: held load retired early or with incorrect writeback")
      retired.append(edge)
  if len(retired) != 1:
    raise ValueError("T09: held load did not retire exactly once")
  return {
    "request_edge": loads[key, pc],
    "accept_completion_edge": first,
    "deliver_to_core_edge": released,
    "retire_edge": retired[0],
    "head_live_samples": count,
    "ctx_slot": 0,
    "ctx_generation": gen,
    "op_seq": seq,
    "subop_id": subop,
    "pc": pc,
    "instruction": inst,
    "data": data,
    "peer_retire_count": len(peers),
    "peer_first_edge": min(peers, default=None),
    "peer_last_edge": max(peers, default=None),
    "issue_sha256": sha.hexdigest(),
  }
