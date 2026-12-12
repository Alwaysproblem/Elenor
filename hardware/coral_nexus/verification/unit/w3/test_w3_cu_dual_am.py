"""T008: post-series Zvt x2, real MT/PE overlap, and matched W3 negative controls."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, NamedTuple

import pytest

H = Path(__file__).resolve().parents[3]
ORACLE = H / "verification/oracle"
if str(ORACLE) not in sys.path:
  sys.path.insert(0, str(ORACLE))

import bitwise_rvv_fp32 as rvv  # noqa: E402
import bitwise_vme_matmul as matrix  # noqa: E402
import cu_scenarios as cases  # noqa: E402
from bitwise_scalar import FRM_RNE  # noqa: E402
from w3_malignant_scenarios import BF16_SNAN  # noqa: E402

TB = H / "rtl/vme/unit/tb_cu_dual_am.sv"
W3_DRIVER = H / "rtl/vme/percontext/tb_driver.py"
MUTANTS = H / "patches/w3/mutants"
KILLS = {
  "0701-restore-global-pebusy.patch": "NO_MD",
  "0702-free-before-delivery.patch": "EARLY_REUSE",
  "0703-snapshot-rewrite.patch": "SNAPSHOT",
  "0704-mt-last-writer-wins.patch": "MT_COLLISION",
  "0705-drain-drop-on-backpressure.patch": "DRAIN_HOLD",
}


class Answer(NamedTuple):
  tn: int
  flags: list[int]
  fp32: bytes
  bf16: bytes
  rne_flags: int


def _pack(values: tuple[int, ...] | list[int], width: int) -> bytes:
  return b"".join(x.to_bytes(width, "little") for x in values)


def _vectors(root: Path) -> dict[tuple[int, int], Answer]:
  """Use T005/T007's directed ROD, NV, overflow and masked-sNaN operands.

  Keep full FP32 oracle bits, before either BF16 rounding or ReLU. Generate
  the wire words from exactly the same K-major halves supplied to C047.
  """
  answers = {}
  for i in range(2):
    operands: list[str] = []
    fp32: list[str] = []
    tails: list[str] = []
    for c in range(8):
      seed = 8 + 2 * c + i
      if (i, c) in {(0, 0), (1, 1)}:
        data, tn = cases._active_nan(seed), 16
      elif (i, c) in {(1, 0), (0, 1), (1, 2)}:
        tn = 12
        data = cases._overflow_operands(0xC008_0001 + 2 * seed, tn)
        if c == 2:
          data["MAT_B"][30 * 16 + 8] = BF16_SNAN  # NV in addition to OF
      else:
        data, tn = cases._operands(seed), (8 if c == 2 else 16)
      a, b = data["MAT_A"], data["MAT_B"]
      acc = ((0,) * 16,) * 16
      flags = []
      for k in range(0, 32, 2):
        for src in (a, b):
          for j in range(k * 16, (k + 2) * 16, 8):
            operands.append(_pack(src[j : j + 8], 2)[::-1].hex())
        step = matrix.vtfmm_tile(
          acc,
          [a[k * 16 + r : (k + 2) * 16 : 16] for r in range(16)],
          [b[k * 16 + col : (k + 2) * 16 : 16] for col in range(16)],
          tm=16,
          tn=tn if k == 30 else 16,
          tk=2,
          frm=FRM_RNE,
        )
        acc = step.tile
        flags.append(step.fflags_delta)
      cells = [word for row in acc for word in row]
      narrowed = rvv.vfncvtbf16_f_f_w(cells, frm=FRM_RNE)
      answers[i, c] = Answer(tn, flags, _pack(cells, 4), _pack(narrowed.lanes, 2), narrowed.fflags_delta)
      fp32.extend(f"{word:08x}" for word in cells)
      tails.append(f"{tn:02x}")
    for name, rows in (("operands", operands), ("fp32", fp32), ("tn", tails)):
      (root / f"{name}{i}.hex").write_text("\n".join(rows) + "\n")
  return answers


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _driver() -> Any:
  spec = importlib.util.spec_from_file_location("t008_w3_driver", W3_DRIVER)
  assert spec and spec.loader
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  assert module.IMAGE == json.loads((H / "env/image.lock").read_bytes())["tag"]
  return module


def _build_script(driver: Any) -> str:
  # The C042 manifest supplies the vendor packages, RVV types, primitives
  # and Zvt itself. No second RvvCore, patched source substitute or DPI PE.
  flags = " ".join(f for f in driver.VERILATOR_WARN_FLAGS if f != "-Wno-MULTIDRIVEN")
  return (
    "set -euo pipefail\n"
    + driver._pcctx_sources_bash()
    + f"\nWARN=({flags})\n"
    + r"""
cd /work/build
export VERILATOR_ROOT=/opt/verilator CCACHE_DIR=/work/build/ccache CCACHE_COMPILERCHECK=content
mkdir -p /tmp/ccbin
ln -s /usr/bin/ccache /tmp/ccbin/g++
ln -s /usr/bin/ccache /tmp/ccbin/c++
export PATH="/tmp/ccbin:$PATH"
sources=()
for src in "${PCCTX_SRCS[@]}"; do
  case "$src" in
    */design/Zvt/*) ;;
    */design/*|/work/tb/*) continue ;;
  esac
  sources+=("$src")
done
/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j 8 -O1 \
  -MAKEFLAGS 'OPT_FAST=-O0 OPT_SLOW=-O0' "${WARN[@]}" \
  --Mdir obj --top-module tb_cu_dual_am -I. -I"$RVV/inc" -I"$CC/include" -y "$RVV/design/Zvt" \
  +define+CN_CU_EXEC_N1 +define+CN_CU_MULTI +define+CN_CU_INSTANCES=2 \
  "${sources[@]}" /work/coralnpu/nexus/vme/cu_am_{gate,readout}.sv /work/tb/unit/tb_cu_dual_am.sv
"""
  )


def _apply(tree: Path, patch: Path, *, reverse: bool) -> None:
  result = subprocess.run(
    ["git", "apply", "--verbose", *(["-R"] if reverse else []), str(patch)],
    cwd=tree,
    env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent)},
    capture_output=True,
    text=True,
    check=False,
  )
  assert not result.returncode and "Skipped patch" not in result.stderr, result.stderr


def _run_binary(
  driver: Any, tree: Path, build: Path, evidence: Path, label: str, marker: str | None
) -> dict[str, Any]:
  args = " +serial" if label == "serial" else ""
  sim = driver._run_in_container(tree, build, f"cd /work/build && exec ./obj/Vtb_cu_dual_am{args}")
  log = sim.stdout + sim.stderr
  (evidence / f"{label}.log").write_text(log)
  record = {
    "rc": sim.returncode,
    "log": f"{label}.log",
    "sha256": hashlib.sha256(log.encode()).hexdigest(),
  }
  if marker is None:
    assert sim.returncode == 0, log[-2000:]
    assert log.count(f"T008_PASS tb_cu_dual_am serial={int(label == 'serial')}") == 1, log[-2000:]
    assert log.count("T008_COLLISION ") == 1 and "T008_ASSERT" not in log, log[-2000:]
  else:
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*T008_ASSERT (\w+)\b", log)
    assert sim.returncode != 0 and hits == [marker] and "T008_PASS" not in log, (label, hits, log[-2000:])
    record["assertion"] = hits[0]
  return record


# Each line is one observed event, never a verdict. Tuple element 0 is the
# common DUT edge; all joins below are within this single binary invocation.
Events = dict[str, list[tuple[int, ...]]]


def _chain(c: int, events: Events, answer: Answer, serial: bool) -> dict[str, Any]:
  [(begin, owner, gen, txn, bank)] = events["B"]
  assert bank == int(c == 1 and not serial)
  canceled, cut = c == 3, c in (5, 6)
  a, rt, q, y, d, m = (events[key] for key in ("A", "R", "Q", "Y", "D", "M"))
  [(end, admitted, retired, requests, outputs, words, stalls)] = events["TOTAL"]
  assert admitted == retired == len(a) == len(rt) == 17
  assert requests == len(q) == (4 if canceled or cut else 64)
  assert outputs == len(y) == (0 if cut else requests)
  assert words == len(d) and 0 < words <= 256 and stalls > 0
  assert [row[1] for row in a] == list(range(17))
  assert [row[1:] for row in rt] == [row[1:] for row in a]
  assert all(x[0] < z[0] for x, z in zip(a, rt, strict=True))
  assert begin <= a[0][0] < rt[-1][0] < q[0][0] < end
  tags = [row[2] for row in a] + [row[2] for row in q[::4]]
  assert len(set(tags)) == len(tags)
  # NativeRobIdentity: the C2 owner occupies bit 0; generation begins at
  # 1 + 4 (native ROB slot) + 8 (slot generation) + 32 (owner op_seq).
  assert all(tag & 1 == owner and (tag >> 45) & 0xFFFF == gen for tag in tags)
  assert all(row[4] == bank * 4 for row in a)
  assert all(row[3] == 0x1000 + 4 * ((row[2] >> 13) & 0xFFFFFFFF) for row in a + q)
  assert [row[1] for row in q] == list(range(requests))
  assert all(row[2:] == q[n & ~3][2:] for n, row in enumerate(q))
  assert [row[1:4] for row in y] == [row[1:] for row in q[:outputs]]
  assert all(req[0] < out[0] for req, out in zip(q[:outputs], y, strict=True))
  expected_strips: Counter[tuple[int, ...]] = Counter()
  for k, (_, _, tag, _, mt) in enumerate(a[1:]):
    tn = 16 if k < 15 else answer.tn
    for block in range(4):
      cols = min(8, tn - 8 * (block % 2))
      if cols:
        for strip in range(4):
          expected_strips[tag, mt, block, strip, 2 * cols * 2] += 1
  assert Counter(row[1:] for row in m) == expected_strips
  assert rt[0][0] < m[0][0] <= m[-1][0] < rt[-1][0]
  flags = dict.fromkeys((row[2] for row in a[1:]), 0)
  aggregate = 0
  for edge, tag, block, bits in events["F"]:
    assert rt[0][0] < edge <= rt[-1][0] and 0 <= block < 4 and bits
    flags[tag] |= bits
    aggregate |= bits
  assert list(flags.values()) == answer.flags
  cells = set()
  for edge, dt, db, r, col, word in d:
    index = r * 16 + col
    assert (dt, db) == (txn, bank) and q[0][0] <= edge and index not in cells
    assert word.to_bytes(4, "little") == answer.fp32[4 * index : 4 * index + 4]
    cells.add(index)
  fp32 = _pack([row[4] for row in y], 16)
  bf16 = _pack([row[5] for row in y], 8)
  assert fp32 == answer.fp32[: outputs * 16] and bf16 == answer.bf16[: outputs * 8]
  if cut:
    [(closed, isolated)] = events["CUT"]
    assert not events["W"] and isolated == requests and closed > d[-1][0]
  else:
    [(closed, wtxn, failure)] = events["W"]
    assert wtxn == txn and failure == canceled and closed > y[-1][0]
    if not canceled:
      assert cells == set(range(256)) and d[-1][0] <= y[-1][0]
  return {
    "chain": c,
    "owner": owner,
    "generation": gen,
    "txn": txn,
    "bank": bank,
    "last_tn": answer.tn,
    "begin": begin,
    "closed": closed,
    "disposition": {3: "cancel", 5: "flush", 6: "reset"}.get(c, "complete"),
    "admitted": admitted,
    "retired": retired,
    "requests": requests,
    "outputs": outputs,
    "stalled_edges": stalls,
    "d_words": words,
    "m_strips": len(m),
    "pairs": sum(row[-1] for row in m),
    "vme_flags": aggregate,
    "flags_by_tk2": list(flags.values()),
    "fp32_sha256": hashlib.sha256(fp32).hexdigest(),
    "bf16_sha256": hashlib.sha256(bf16).hexdigest(),
    "c047_full_block_rne_flags": answer.rne_flags,
  }


def _grade(log: Path, answers: dict[tuple[int, int], Answer], *, serial: bool) -> dict[str, Any]:
  raw: dict[tuple[int, int], Events] = defaultdict(lambda: defaultdict(list))
  refused: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
  for line in log.read_text().splitlines():
    if not line.startswith("T008 "):
      continue
    _, instance, chain, edge, kind, *args = line.split()
    i, c, t = int(instance), int(chain), int(edge)
    if kind == "N":
      refused[i].append((c, t, args[0]))
    else:
      raw[i, c][kind].append((t, *map(int, args)))
  count = 3 if serial else 8
  assert set(raw) == {(i, c) for i in range(2) for c in range(count)}
  instances: list[dict[str, Any]] = []
  shared: list[set[int]] = []
  for i in range(2):
    chains = [_chain(c, raw[i, c], answers[i, c], serial) for c in range(count)]
    zero, one, two = chains[:3]
    assert {x["owner"] for x in chains[:3]} == {i} and len({x["generation"] for x in chains[:3]}) == 1
    assert zero["closed"] < two["begin"]
    m = {row[0] for row in raw[i, 1]["M"]}
    d = {row[0] for row in raw[i, 0]["D"]}
    md = m & d
    expected = ["MISALIGNED", "NO_SEED", "WRONG_TXN", "WRONG_OWNER"]
    if serial:
      assert not md and zero["closed"] < one["begin"] < one["closed"] < two["begin"]
    else:
      expected += ["EARLY_REUSE", "EARLY_REUSE", "STALE_GENERATION"]
      y = raw[i, 0]["Y"]
      assert md and max(md) < y[0][0] and one["begin"] < zero["closed"]
      assert refused[i][4][1] < y[0][0] <= y[-1][0] < refused[i][5][1] < zero["closed"]
      assert chains[4]["generation"] == chains[3]["generation"] + 1
      assert chains[4]["owner"] == i and chains[5]["owner"] == 1 - i
      assert chains[4]["closed"] < chains[5]["begin"] <= raw[i, 5]["A"][0][0]
      assert chains[7]["owner"] == chains[5]["owner"]
    assert [entry[2] for entry in refused[i]] == expected
    shared.append(md)
    instances.append({"id": i, "chains": chains, "md_edges": sorted(md), "refusals": refused[i]})
  common = shared[0] & shared[1]
  assert bool(common) != serial
  if not serial:
    for i in range(2):
      assert raw[i, 4]["W"][0][0] < raw[1 - i, 5]["A"][0][0]
  assert len({ch["txn"] for inst in instances for ch in inst["chains"]}) == 2 * count
  for c in range(3):
    left, right = (inst["chains"][c] for inst in instances)
    assert left["vme_flags"] != right["vme_flags"] and left["fp32_sha256"] != right["fp32_sha256"]
  return {"instances": instances, "shared_md_edges": sorted(common)}


def _run(root: Path, *, preflight: bool) -> None:
  driver = _driver()
  evidence, work = root / "evidence", root / "work"
  evidence.mkdir(parents=True)
  driver._materialize_coralnpu(work)
  tree, build = work / "coralnpu", work / "build"
  build.mkdir()
  shutil.copyfile(work / "materialize_manifest.json", evidence / "materialize_manifest.json")
  answers = _vectors(evidence)
  for pack in evidence.glob("*.hex"):
    shutil.copyfile(pack, build / pack.name)
  (build / "rvv_backend_config.svh").write_text(driver.RVV_CONFIG_SVH)
  script = _build_script(driver)
  (evidence / "build.sh").write_text(script)
  host = [
    TB,
    W3_DRIVER,
    Path(__file__).resolve(),
    H / "env/image.lock",
    H / "protocol/w3_numeric_profile_v1.yaml",
    ORACLE / "cu_scenarios.py",
    ORACLE / "bitwise_vme_matmul.py",
    ORACLE / "bitwise_rvv_fp32.py",
    ORACLE / "bitwise_bf16_f32.py",
    ORACLE / "bitwise_scalar.py",
    ORACLE / "vme_kernel_scenarios.py",
    ORACLE / "w3_malignant_scenarios.py",
  ]
  if not preflight:
    host.extend(MUTANTS / name for name in KILLS)
  sources = {str(path.relative_to(H)): _sha(path) for path in host}
  rtl = [
    *sorted((tree / "hdl/verilog/rvv/design/Zvt").glob("*.sv")),
    tree / "nexus/vme/cu_am_gate.sv",
    tree / "nexus/vme/cu_am_readout.sv",
  ]
  clean = {str(path.relative_to(tree)): _sha(path) for path in rtl}
  report: dict[str, Any] = {
    "schema": "cn_t008_dual_am/v1",
    "preflight": preflight,
    "sources": sources,
    "materialized": clean,
    "vectors": {path.name: _sha(path) for path in evidence.glob("*.hex")},
    "mutants": {},
  }
  variants = ["green"] if preflight else ["green", *KILLS]
  for variant in variants:
    label = Path(variant).stem
    patch = MUTANTS / variant
    if variant != "green":
      _apply(tree, patch, reverse=False)
    try:
      changed = {
        name: actual for name, digest in clean.items() if (actual := _sha(tree / name)) != digest
      }
      assert bool(changed) == (variant != "green")
      compile_run = driver._run_in_container(tree, build, script, timeout_s=600)
      compile_log = compile_run.stdout + compile_run.stderr
      (evidence / f"{label}.build.log").write_text(compile_log)
      assert compile_run.returncode == 0, compile_log[-4000:]
      binary = _sha(build / "obj/Vtb_cu_dual_am")
      record = _run_binary(driver, tree, build, evidence, label, KILLS.get(variant))
      if variant == "green":
        for mode in ("dual", "serial"):
          if mode == "serial":
            record = _run_binary(driver, tree, build, evidence, mode, None)
          graded = _grade(evidence / record["log"], answers, serial=mode == "serial")
          report[mode] = {**record, "binary_sha256": binary, **graded}
      else:
        assert binary != report["dual"]["binary_sha256"]
        report["mutants"][variant] = {**record, "binary_sha256": binary, "changed": changed}
      # A fresh Mdir on every build; only ccache is shared across variants.
      (build / "obj").rename(build / f"obj-{label}")
    finally:
      if variant != "green":
        _apply(tree, patch, reverse=True)
        assert {name: _sha(tree / name) for name in clean} == clean
  assert sources == {str(path.relative_to(H)): _sha(path) for path in host}
  assert preflight or set(report["mutants"]) == set(KILLS)
  (evidence / "dual_am.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")


def test_cu_dual_am(tmp_path_factory: pytest.TempPathFactory) -> None:
  dest = os.environ.get("CN_W3_T008_OUT")
  _run(Path(dest).resolve() if dest else tmp_path_factory.mktemp("t008-dual-am"), preflight=False)


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description="Debug the positive builds only; not T008 acceptance")
  parser.add_argument("--green-only", required=True, type=Path, metavar="FRESH_DIR")
  _run(parser.parse_args().green_only.resolve(), preflight=True)
