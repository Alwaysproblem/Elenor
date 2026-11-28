from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_retire_head import check_retire_head


@pytest.mark.parametrize(
  "defect", ["none", "empty", "different_generation", "missing_edge", "early_retire"]
)
def test_only_the_accepted_load_at_the_same_live_head_counts(tmp_path: Path, defect: str) -> None:
  key = 2 << 8  # ctx0/generation 0/op_seq 2/subop 0
  inst = 0x00052283  # lw x5, 0(a0)
  rows = [
    {"schema": "cn_probe_issue/v1", "tile": 0},
    {"event": "scalar_load_accepted", "edge": 10, "key": key, "pc": 8},
  ]
  for edge, stage in ((12, 1), (13, 2), (14, 2), (15, 6)):
    if defect == "missing_edge" and edge == 13:
      continue
    rows.append(
      {
        "event": "scalar_head_hold",
        "edge": edge,
        "stage": stage,
        "rsp_key": key,
        "rsp_pc": 8,
        "data": 123,
        "head_live": int(not (defect == "empty" and edge == 13)),
        "head_key": key + ((1 << 40) if defect == "different_generation" and edge == 13 else 0),
        "head_pc": 8,
        "inst": inst,
      }
    )
  rows.append({"event": "end", "complete": True, "records": len(rows) + 1})
  path = tmp_path / "issue_raw.jsonl"
  path.write_text("".join(json.dumps(r) + "\n" for r in rows))
  a = NativeRetirement(0, 13 if defect == "early_retire" else 17, (0, 0, 2, 0, 8, inst, 5, 123, *([0] * 8)))
  b = NativeRetirement(8, 13, (1, 0, 9, 0, 4096, inst, 5, 456, *([0] * 8)))
  if defect != "none":
    with pytest.raises(ValueError, match="T09"):
      check_retire_head(path, 3, [(0, b), (0, a)])
  else:
    witness = check_retire_head(path, 3, [(0, b), (0, a)])
    assert (witness["peer_retire_count"], witness["head_live_samples"], witness["retire_edge"]) == (
      1,
      4,
      17,
    )
