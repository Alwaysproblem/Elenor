"""CU terminal acceptance: real W3/MFE/W6 paths and the C2 launch reuse edge."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

W6 = Path(__file__).resolve().parent
W3 = W6.parent / "w3"
W4 = W6.parent / "w4"
H = W6.parents[2]
REPO = W6.parents[4]
sys.path.insert(0, str(W3))
sys.path.insert(0, str(W4))

import w6_scenario_io  # noqa: E402
from test_w3_cu_inst import SOURCES  # noqa: E402
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

from pipeline_validator.cosim.cu_terminals import CASES, load_case  # noqa: E402

CORPUS = H / "protocol/cu_operation_known_vectors_v2.json"
OFFSETS = H / "protocol/generated/cn_offsets.svh"
CARRIERS = H / "protocol/generated/cu_exec_carriers.svh"
SEAL = H / "protocol/PROTOCOL_FREEZE.json"
FRAGMENTS = (H / "protocol/w6_event_facility.contract.yaml", H / "protocol/w6_terminal_reset.contract.yaml")
UNIT_KEYS = ("failed_chains", "late_drops")
KILLS = {
  f"cu-term-{index:02}-{reason}.patch": reason
  for index, reason in enumerate(
    (
      "failterm-with-unsettled",
      "release-on-state-free",
      "double-terminal",
      "global-mfe-gate",
      "late-oldgen-settle",
      "advance-early",
      "settle-without-accept-dropped",
      "scoped-gate-leak",
      "release-on-transport-ack",
      "key-mismatch-applied",
    ),
    start=1,
  )
}
CASE_RE = re.compile(
  r"^T010_CASE (U4-[a-d]) hold=(\d+) failed_chains=(\d+) late_drops=(\d+) "
  r"accepted=(\d+) stored=(\d+) releases=(\d+) live=(\d+)$",
  re.M,
)
REUSE_SOURCES = (
  "memory/c029_params_pkg.sv",
  "memory/c031_lsu_pkg.sv",
  "memory/c032_mfe_pkg.sv",
  "w6/c033_event_pkg.sv",
  "w6/c034_reset_pkg.sv",
  "w1/c040_endpoint_pkg.sv",
  "w1/cn_t2g_fifo.sv",
  "memory/slot_frame.sv",
  "memory/arena_ledger.sv",
  "memory/l1_bank.sv",
  "w6/terminal_store.sv",
  "w6/reset_endpoint.sv",
  "w1/tile_ctrl_endpoint.sv",
  "vme/cu_owner_gate.sv",
  "top/launch_ctl.sv",
  "top/tb/tb_cu_reuse.sv",
)


def _digest(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _scenarios() -> list[dict[str, Any]]:
  names = [f"U4-{letter}" for letter in "abcd"]
  assert set(CASES) == set(names)
  assert set((H / "verification/scenarios/w6").glob("u4?_*.yaml")) == set(CASES.values())
  rows = []
  for name in names:
    path = CASES[name]
    doc = load_case(path)
    assert doc["case"] == name and set(doc) == {"case", "inject", "expect"}
    expect = doc["expect"]["unit"]
    assert set(expect) == set(UNIT_KEYS)
    rows.append(
      {
        "case": name,
        "file": str(path.relative_to(REPO)),
        "sha256": _digest(path),
        "inject": {"hold_cycles": doc["inject"]["hold_cycles"]},
        "expect": {key: w6_scenario_io.word(expect[key], f"{name}: {key}") for key in UNIT_KEYS},
      }
    )
  return rows


def _accept(
  tmp_path_factory: pytest.TempPathFactory,
  bench: Bench,
  rows: list[dict[str, Any]],
  headers: tuple[Path, ...],
  host_sources: tuple[Path, ...] = (),
) -> tuple[Path, str, dict[str, Any]]:
  reuse = bench.top == "tb_cu_reuse"
  mutations = tuple(p for p, reason in KILLS.items() if (reason == "advance-early") == reuse)
  fragments = w6_scenario_io.fragment_receipts(FRAGMENTS, SEAL, REPO)
  vectors = w6_scenario_io.vectors(rows, ("hold_cycles",), UNIT_KEYS, seed_name="inject")

  @contextmanager
  def stage(out: Path, _labels: Sequence[str]) -> Iterator[None]:
    for header in headers:
      (out / header.name).write_bytes(header.read_bytes())
    (out / "t010-vectors.txt").write_text(vectors)
    (out / "t010-scenarios.json").write_text(json.dumps(rows, indent=2) + "\n")
    yield
    assert (out / "t010-vectors.txt").read_text() == vectors
    for header in headers:
      assert _digest(out / header.name) == _digest(header)

  evidence = run_slice(
    Slice(
      name="t010-reuse" if reuse else "t010-terminals",
      benches=(bench,),
      mutant_globs=mutations,
      mutant_bench=bench,
      min_mutants=len(mutations),
      assert_markers=("T010_ASSERT",),
      rtl_dir=H / "rtl",
      mutants_dir=W6 / "mutants",
      service=stage,
      host_sources=(
        Path(__file__),
        W6 / "w6_scenario_io.py",
        W4 / "w4_rtl_harness.py",
        REPO / "pipeline_validator/cosim/cu_terminals.py",
        SEAL,
        *FRAGMENTS,
        *CASES.values(),
        *headers,
        *host_sources,
      ),
    ),
    tmp_path_factory,
  )
  check_verdicts(evidence, pass_marker="T010_PASS")
  root: Path = evidence["path"]
  inputs = json.loads((root / "source-sha256.json").read_bytes())
  assert all(inputs[row["file"]] == row["sha256"] for row in rows)
  assert [case["patch"] for case in evidence["negative"]] == list(mutations)
  kills = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    marker = f"T010_ASSERT {KILLS[patch]} "
    log = (root / f"{label}.log").read_text()
    hits = [s for s in log.splitlines() if ("%Error:" in s or "%Fatal:" in s) and marker in s]
    assert hits, f"{patch}: expected {marker}\n{log[-2000:]}"
    kills[patch] = {"label": label, "assertion": hits[0]}
  (green,) = evidence["positive"]
  text = (root / f"{green['label']}.log").read_text()
  evidence_files = [p for p in root.iterdir() if p.is_file()]
  return (
    root,
    text,
    {
      "target": evidence["requested_target"],
      "seal_sha256": evidence["seal_sha256"],
      "fragments": fragments,
      "green": green,
      "kills": kills,
      "sha256": {p.name: _digest(p) for p in sorted(evidence_files)},
    },
  )


def test_cu_terminals(tmp_path_factory: pytest.TempPathFactory) -> None:
  rows = _scenarios()
  address = json.loads(CORPUS.read_bytes())["address"]
  bench = Bench(
    "tb_cu_terminals",
    (
      *SOURCES[:-1],
      "memory/transfer_cancel_tracker.sv",
      "memory/mfe_top.sv",
      "w6/c034_reset_pkg.sv",
      "w6/first_fault_latch.sv",
      "vme/cu_owner_gate.sv",
      SOURCES[-1],
    ),
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_MULTI",
      "+define+CN_CU_INSTANCES=3",
      "+define+CN_CU_TERMINALS",
      f"+define+CN_SELECT_ADDRESS={address}",
      "-I/out",
      "-I/rtl/w6/tb",
      "-MAKEFLAGS",
      "OPT_FAST=-O0 OPT_SLOW=-O0",
    ),
    run_args=("+VECTORS=/out/t010-vectors.txt",),
  )
  root, text, receipt = _accept(
    tmp_path_factory,
    bench,
    rows,
    (CARRIERS, OFFSETS),
    (W3 / "test_w3_cu_inst.py", CORPUS, H / "rtl/w6/tb/tb_cu_terminals.svh"),
  )
  assert re.search(r"^T010_PASS tb_cu_terminals checks=[1-9]\d*$", text, re.M)
  assert "T010_CAPACITY stalls=1 overflow=1 released=4 live=0" in text
  observed = []
  for row, match in zip(rows, CASE_RE.finditer(text), strict=True):
    name, hold, failed, late, accepted, stored, releases, live = match.groups()
    assert name == row["case"] and int(hold) == row["inject"]["hold_cycles"]
    assert (int(failed), int(late)) == tuple(row["expect"][key] for key in UNIT_KEYS)
    assert int(accepted) == int(stored) >= int(releases) > 0 and int(live) == 0
    observed.append(match.group())
  receipt["observed"] = observed
  (root / "terminals.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


def test_cu_reuse(tmp_path_factory: pytest.TempPathFactory) -> None:
  rows = _scenarios()
  hold = next(row["inject"]["hold_cycles"] for row in rows if row["case"] == "U4-c")
  bench = Bench(
    "tb_cu_reuse",
    REUSE_SOURCES,
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "-GCONTEXT_COUNT=2",
      "-I/out",
      "-MAKEFLAGS",
      "OPT_FAST=-O0 OPT_SLOW=-O0",
    ),
    run_args=(f"+U4C_HOLD={hold}",),
  )
  root, text, receipt = _accept(tmp_path_factory, bench, rows, (OFFSETS,))
  passed = re.search(r"^T010_PASS tb_cu_reuse hold=(\d+)\b.*$", text, re.M)
  assert passed and int(passed.group(1)) == hold, text[-2000:]
  receipt["observed"] = [passed.group()]
  (root / "reuse.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
