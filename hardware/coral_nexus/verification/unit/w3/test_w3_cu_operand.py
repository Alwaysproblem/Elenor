"""T009: W4 vector returns through two physical operand groups, up to the RS boundary."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

W3 = Path(__file__).resolve().parent
H = W3.parents[2]
sys.path.insert(0, str(W3.parent / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

KILLS = {
  "0801-serialize-preload.patch": "SERIALIZE_PRELOAD",
  "0802-refill-before-last-consume.patch": "REFILL_BEFORE_LAST_CONSUME",
  "0803-tag-on-submit.patch": "TAG_ON_SUBMIT",
  "0804-lsource-l1-response.patch": "LSOURCE_L1_RESPONSE",
  "0805-halfregion-single-release.patch": "HALFREGION_SINGLE_RELEASE",
}
RTL = ("memory/cu_operand_ingress.sv", "vme/cu_operand_gate.sv", "vme/cu_operand_store.sv")
BENCH = Bench(
  "tb_cu_operand",
  (*RTL, "vme/unit/tb_cu_operand.sv"),
  extra_sources=("+define+CN_CU_MULTI", "-MAKEFLAGS", "OPT_FAST=-O0 OPT_SLOW=-O0"),
)
SPEC = Slice(
  "t009-operand",
  (BENCH,),
  tuple(KILLS),
  BENCH,
  min_mutants=len(KILLS),
  rtl_dir=H / "rtl",
  mutants_dir=H / "patches/w3/mutants",
  post_toolchain_steps=tuple(f"cmp nexus/{src} /rtl/{src}" for src in RTL),
  host_sources=(Path(__file__), W3.parent / "w4/w4_rtl_harness.py"),
  assert_markers=("T009_ASSERT",),
)

Events = dict[str, list[tuple[int, ...]]]


def _block(events: Events) -> dict[str, Any]:
  """Reconstruct all writes and both 512-bit MAC inputs from the accepted vector bytes."""
  assert set(events) == {"S", "F", "L", "C", "R"}
  [(submit_a, side_a), (submit_b, side_b)] = events["S"]
  assert (side_a, side_b) == (0, 1) and submit_a < submit_b < events["F"][0][0]
  rows: list[dict[int, int]] = [{}, {}]
  halves = []
  writes = []
  for edge, side, row, last, data in events["F"]:
    assert side in (0, 1) and 0 <= row < 32 and row not in rows[side]
    rows[side][row] = data
    assert last == (len(rows[side]) == 32)
    if last:
      halves.append((side, edge))
    for word in range(8):
      writes.append((edge + 1 + word, side, row, word, (data >> (32 * word)) & 0xFFFFFFFF))
  assert len(halves) == 2 and events["L"] == writes
  assert len({w[-1] for w in writes}) == 512, "fixture must distinguish every word"
  assert [k for _, k, _, _ in events["C"]] == list(range(16))
  for _, k, a, b in events["C"]:
    for side, actual in enumerate((a, b)):
      assert actual == rows[side][2 * k] | (rows[side][2 * k + 1] << 256)
  [(release,)] = events["R"]
  steps = [e for e, *_ in events["C"]]
  assert writes[-1][0] < steps[0] < steps[-1] < release
  payload = b"".join(side[r].to_bytes(32, "little") for side in rows for r in range(32))
  return {
    "payload_sha256": hashlib.sha256(payload).hexdigest(),
    "bytes": len(payload),
    "submit": [submit_a, submit_b],
    "half_release": [e for _, e in sorted(halves)],
    "first_fill": events["F"][0][0],
    "last_write": writes[-1][0],
    "consume": steps,
    "group_release": release,
  }


def _grade(log: str) -> dict[str, Any]:
  records: dict[tuple[int, int], Events] = defaultdict(lambda: defaultdict(list))
  for line in log.splitlines():
    if not line.startswith("T009 "):
      continue
    _, mode, tick, kind, block, group, *args = line.split()
    serial, edge, chain = int(mode), int(tick), int(block)
    assert int(group) == (not serial and chain == 1)
    hex_fields = {"C": 2, "F": 1, "L": 1}.get(kind, 0)
    fields = tuple(int(x, 16 if i >= len(args) - hex_fields else 10) for i, x in enumerate(args))
    records[serial, chain][kind].append((edge, *fields))
  assert set(records) == {(s, c) for s in range(2) for c in range(3)}
  [(half, group_wait, staging)] = re.findall(r"T009_STALL half=(\d+) group=(\d+) staging=(\d+)", log)
  stalls = {"half": int(half), "group": int(group_wait), "staging": int(staging)}
  assert min(stalls.values()) > 0
  result: dict[str, Any] = {"stalls": stalls}
  for s, name in enumerate(("dual", "serial")):
    blocks = [_block(records[s, c]) for c in range(3)]
    zero, one, two = blocks
    writes = {t for t, *_ in records[s, 2]["L"]}
    shared = sorted(writes.intersection(one["consume"]))
    assert bool(shared) == (not s)
    if s:
      assert zero["group_release"] < one["first_fill"]
      assert one["group_release"] < two["first_fill"]
    else:
      assert one["last_write"] < zero["consume"][0], "both full groups must coexist"
      for side in (0, 1):
        assert zero["half_release"][side] < two["submit"][side] < zero["consume"][-1]
      assert zero["group_release"] < two["first_fill"]
    result[name] = {"blocks": blocks, "write_and_consume_edges": shared}
  hashes = [b["payload_sha256"] for b in result["dual"]["blocks"]]
  assert len(set(hashes)) == 3 and hashes == [b["payload_sha256"] for b in result["serial"]["blocks"]]
  return result


def test_cu_operand(tmp_path_factory: pytest.TempPathFactory) -> None:
  evidence = run_slice(SPEC, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T009_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("T009_PASS tb_cu_operand ") == 1 and "T009_ASSERT" not in log
  result = {"schema": "cn_t009_operand/v1", "green": green["label"], **_grade(log)}
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    log = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*T009_ASSERT (\w+) ", log)
    assert hits == [KILLS[patch]] and "T009_PASS" not in log, (patch, hits, log[-2000:])
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(KILLS)
  result["mutants"] = matrix
  (root / "operand.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
