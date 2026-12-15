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
R5_KILLS = {
  "t030-release.patch": "release:",
  "t030-tag.patch": "tag:",
  "t030-write.patch": "write:",
  "t030-reader.patch": "reader:",
  "t031-before-consume.patch": "release:",
  "t033-store-lock.patch": "scratch:",
  "t033-stale-view.patch": "scratch:",
  "t033-cancel-drain.patch": "scratch:",
  "t033-drop-after-cancel.patch": "scratch:",
}
R5_RTL = (
  "memory/cu_operand_ingress.sv",
  "vme/cu_operand_gate.sv",
  "vme/cu_r5_slice_release_gate.sv",
  "vme/cu_operand_store.sv",
)
R5_BENCH = Bench(
  "tb_cu_operand",
  (*R5_RTL, "vme/unit/tb_cu_operand.sv"),
  extra_sources=(
    "+define+CN_CU_R5_EXEC",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)
R5_SPEC = Slice(
  "t030-operand",
  (R5_BENCH,),
  tuple(R5_KILLS),
  R5_BENCH,
  min_mutants=len(R5_KILLS),
  rtl_dir=H / "rtl",
  mutants_dir=W3 / "mutants",
  post_toolchain_steps=tuple(
    f"cmp nexus/{src} /rtl/{src}" for src in (*R5_RTL, "scalar/cu_r5_slice.svh")
  ),
  host_sources=(
    Path(__file__),
    W3.parent / "w4/w4_rtl_harness.py",
    H / "rtl/scalar/cu_r5_slice.svh",
  ),
  assert_markers=("T030_ASSERT",),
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


def _grade_r5(log: str) -> dict[str, Any]:
  """Independently reconstruct R5 fills, active word writes, 512-bit MAC inputs and releases."""
  fills: dict[tuple[int, int, int, int, int, int], tuple[int, int, int, int]] = {}
  writes: dict[tuple[int, int, int, int, int, int], list[tuple[int, int, int]]] = defaultdict(list)
  consumes: list[tuple[int, int, int, int, int, int, int, int, int]] = []
  releases: list[tuple[int, int, int, int]] = []
  for line in log.splitlines():
    if not line.startswith("T030 "):
      continue
    parts = line.split()
    edge, kind = int(parts[1]), parts[2]
    if kind == "F":
      inst, blk, inc, sidx, side, row, nbytes, half_rel = map(int, parts[3:11])
      data = int(parts[11], 16)
      key = (inst, blk, inc, sidx, side, row)
      assert key not in fills, f"duplicate fill {key}"
      assert 1 <= nbytes <= 32 and (data >> (8 * nbytes)) == 0, f"upper pad non-zero {key}"
      fills[key] = (edge, nbytes, half_rel, data)
    elif kind == "L":
      inst, blk, inc, sidx, side, row, word = map(int, parts[3:10])
      word_val = int(parts[10], 16)
      writes[inst, blk, inc, sidx, side, row].append((edge, word, word_val))
    elif kind == "C":
      inst, blk, inc, sidx, row, tk = map(int, parts[3:9])
      a_val, b_val = int(parts[9], 16), int(parts[10], 16)
      consumes.append((edge, inst, blk, inc, sidx, row, tk, a_val, b_val))
    elif kind == "R":
      inst, grp, blk = map(int, parts[3:6])
      releases.append((edge, inst, grp, blk))

  [(alias_s, staging_s, reader_s)] = re.findall(
    r"T030_STALL alias=(\d+) staging=(\d+) reader=(\d+)", log
  )
  stalls = {"alias": int(alias_s), "staging": int(staging_s), "reader": int(reader_s)}
  assert min(stalls.values()) > 0, stalls
  # A held younger fill must span the older slice's final consumption, its
  # out-of-order returns, and the release edge itself (not just an idle cycle).
  alias = [int(e) for e in re.findall(r"^T031_ALIAS (\d+) 2 1 2$", log, re.MULTILINE)]
  last_use = max(e for e, i, b, inc, s, *_ in consumes if (i, b, inc, s) == (0, 2, 1, 0))
  freed = next(e for e, i, g, b in releases if (i, g, b) == (0, 0, 2))
  assert alias and alias[0] < last_use < freed
  assert alias == list(range(alias[0], freed + 1))
  assert fills[0, 2, 1, 2, 0, 0][0] == freed + 1
  final, = map(int, re.findall(r"^T033_FINAL (\d+)$", log, re.MULTILINE))
  reuse, = map(int, re.findall(r"^T033_REUSE (\d+)$", log, re.MULTILINE))
  assert final == fills[2, 1, 1, 2, 0, 0][0] and reuse == final + 1

  assert writes.keys() == fills.keys()
  assert len(fills) == 52 and len(releases) == 10, (len(fills), len(releases))
  last_write: dict[tuple[int, int, int, int, int, int], int] = {}
  for key, (f_edge, nbytes, _, data) in fills.items():
    seq = writes[key]
    min_words = (nbytes + 3) // 4
    assert len(seq) == min_words, (key, nbytes, len(seq))
    for w_idx, (w_edge, word, word_val) in enumerate(seq):
      assert word == w_idx and w_edge == f_edge + 1 + w_idx, (key, seq)
      assert word_val == ((data >> (32 * w_idx)) & 0xFFFFFFFF), (key, w_idx)
    last_write[key] = seq[-1][0]

  # Shared A between Chain 0 (inst 0) and Chain 1 (inst 2): identical 24B payloads,
  # half_release only on Chain 1's final A row (slice 2, row 0).
  for sidx, rcount in ((0, 2), (1, 2), (2, 1)):
    for r in range(rcount):
      f0 = fills[0, 0, 1, sidx, 0, r]
      f1 = fills[2, 1, 1, sidx, 0, r]
      assert f0[1] == 24 and f1[1] == 24 and f0[3] == f1[3], (sidx, r)
      assert f0[2] == 0, f"shared A released early on chain 0 ({sidx},{r})"
      assert f1[2] == int(sidx == 2 and r == 0), f"shared A half_release wrong on chain 1 ({sidx},{r})"

  # Every MAC consume must strictly follow the last write of all required rows and deliver exact data.
  assert len(consumes) == 14, len(consumes)
  for c_edge, inst, blk, inc, sidx, row, tk, a_val, b_val in consumes:
    assert tk in (1, 2)
    a0 = fills[inst, blk, inc, sidx, 0, row][3]
    b0 = fills[inst, blk, inc, sidx, 1, row][3]
    req_done = max(last_write[inst, blk, inc, sidx, 0, row], last_write[inst, blk, inc, sidx, 1, row])
    if tk == 2:
      a1 = fills[inst, blk, inc, sidx, 0, row + 1][3]
      b1 = fills[inst, blk, inc, sidx, 1, row + 1][3]
      req_done = max(
        req_done,
        last_write[inst, blk, inc, sidx, 0, row + 1],
        last_write[inst, blk, inc, sidx, 1, row + 1],
      )
      exp_a, exp_b = a0 | (a1 << 256), b0 | (b1 << 256)
    else:
      exp_a, exp_b = a0, b0
    assert req_done < c_edge, (inst, blk, inc, sidx, row, req_done, c_edge)
    assert (a_val, b_val) == (exp_a, exp_b), (inst, blk, inc, sidx, row, tk)

  # Reconstruct every group's full lifetime, including re-entry of the same
  # static chain. A younger fill may not take the physical group on its last
  # return edge, and a different group's release cannot settle this one.
  remaining = list(releases)
  previous: dict[tuple[int, int], int] = {}
  starts = sorted((info[0], key[:4]) for key, info in fills.items() if key[4:] == (0, 0))
  for first, identity in starts:
    inst, blk, _, sidx = identity
    group = sidx % 2
    assert first > previous.get((inst, group), -1)
    last = max(c[0] for c in consumes if c[1:5] == identity)
    release = next(r for r in remaining if r[1:] == (inst, group, blk))
    assert release[0] > last
    previous[inst, group] = release[0]
    remaining.remove(release)
  assert not remaining

  return {
    "stalls": stalls,
    "fills": len(fills),
    "consumes": len(consumes),
    "releases": len(releases),
  }


def test_cu_r5_operand(tmp_path_factory: pytest.TempPathFactory) -> None:
  evidence = run_slice(R5_SPEC, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T030_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("T030_PASS tb_cu_operand ") == 1 and "T030_ASSERT" not in log
  result = {"schema": "cn_t030_operand/v1", "green": green["label"], **_grade_r5(log)}
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    log = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*T030_ASSERT ([^\n]+)", log)
    assert hits and hits[0].startswith(f"{R5_KILLS[patch]} ") and "T030_PASS" not in log, (
      patch,
      hits,
      log[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(R5_KILLS)
  result["mutants"] = matrix
  (root / "r5_operand.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
