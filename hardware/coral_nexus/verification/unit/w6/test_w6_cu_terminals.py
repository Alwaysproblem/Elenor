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
QUAD_KILLS = {
  "cu-quad-01-lane-loss.patch": "four-way-return",
  "cu-quad-02-tag-alias.patch": "old-tag-alias",
  "cu-quad-03-flag-alias.patch": "old-flag-alias",
  "cu-quad-04-write-alias.patch": "old-write-alias",
  "cu-quad-05-cross-cancel.patch": "cancel isolated peer",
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
  quad = bench.top == "tb_cu_quad"
  card = "T014" if quad else "T010"
  reasons = QUAD_KILLS if quad else {p: r for p, r in KILLS.items() if (r == "advance-early") == reuse}
  mutations = tuple(reasons)
  fragments = w6_scenario_io.fragment_receipts(FRAGMENTS, SEAL, REPO)
  vectors = w6_scenario_io.vectors(rows, ("hold_cycles",), UNIT_KEYS, seed_name="inject") if rows else ""

  @contextmanager
  def stage(out: Path, _labels: Sequence[str]) -> Iterator[None]:
    for header in headers:
      (out / header.name).write_bytes(header.read_bytes())
    if rows:
      (out / "t010-vectors.txt").write_text(vectors)
      (out / "t010-scenarios.json").write_text(json.dumps(rows, indent=2) + "\n")
    yield
    if rows:
      assert (out / "t010-vectors.txt").read_text() == vectors
    for header in headers:
      assert _digest(out / header.name) == _digest(header)

  evidence = run_slice(
    Slice(
      name="t014-quad" if quad else "t010-reuse" if reuse else "t010-terminals",
      benches=(bench,),
      mutant_globs=mutations,
      mutant_bench=bench,
      min_mutants=len(mutations),
      assert_markers=(f"{card}_ASSERT",),
      post_toolchain_steps=()
      if reuse
      else (
        "sed -n '/^module cn_cu_return_mux /,/^endmodule/p' "
        "hdl/verilog/rvv/design/rvv_backend.sv > /out/return_mux.sv",
        "test -s /out/return_mux.sv",
      ),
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
        *(CASES[row["case"]] for row in rows),
        *headers,
        *host_sources,
      ),
    ),
    tmp_path_factory,
  )
  check_verdicts(evidence, pass_marker=f"{card}_PASS")
  root: Path = evidence["path"]
  inputs = json.loads((root / "source-sha256.json").read_bytes())
  assert all(inputs[row["file"]] == row["sha256"] for row in rows)
  assert [case["patch"] for case in evidence["negative"]] == list(mutations)
  kills = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    marker = f"{card}_ASSERT {reasons[patch]} "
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


def _terminals(tmp_path_factory: pytest.TempPathFactory, *, quad: bool) -> tuple[Path, str, dict[str, Any]]:
  address = json.loads(CORPUS.read_bytes())["address"]
  bench = Bench(
    "tb_cu_quad" if quad else "tb_cu_terminals",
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
      f"+define+CN_CU_INSTANCES={4 if quad else 3}",
      *(("+define+CN_CU_QUAD",) if quad else ()),
      "+define+CN_CU_TERMINALS",
      f"+define+CN_SELECT_ADDRESS={address}",
      "-I/out",
      "-I/rtl/w6/tb",
      "/out/return_mux.sv",
      "-MAKEFLAGS",
      "OPT_FAST=-O0 OPT_SLOW=-O0",
    ),
    run_args=() if quad else ("+VECTORS=/out/t010-vectors.txt",),
  )
  return _accept(
    tmp_path_factory,
    bench,
    [] if quad else _scenarios(),
    (CARRIERS, OFFSETS),
    (
      W3 / "test_w3_cu_inst.py",
      CORPUS,
      H / "patches/w3/0601-cu-zvt-pool.patch",
      H / "rtl/w6/tb/tb_cu_terminals.svh",
      *((H / "rtl/w6/tb/tb_cu_quad.svh",) if quad else ()),
    ),
  )


def test_cu_terminals(tmp_path_factory: pytest.TempPathFactory) -> None:
  root, text, receipt = _terminals(tmp_path_factory, quad=False)
  rows = _scenarios()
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


def test_cu_quad(tmp_path_factory: pytest.TempPathFactory) -> None:
  root, text, receipt = _terminals(tmp_path_factory, quad=True)
  passed = re.search(
    r"^T014_PASS tb_cu_quad accepted=28 stored=28 released=16 failed=8 late=6 stale_rsp=1 writes=2 "
    r"checks=[1-9]\d*$",
    text,
    re.M,
  )
  assert passed, text[-2000:]
  observations = re.findall(r"^T014_REPLAY lane=(\d+) old=([0-9a-f]+) fresh=([0-9a-f]+)$", text, re.M)
  assert [lane for lane, _, _ in observations] == list("0123")
  for _, old, fresh in observations:
    assert int(fresh, 16) == int(old, 16) + (1 << 45)
  pattern = r"^T014_SINGLE high=([01]) victim=([01]) peer=([01]) peer_flags=(\d+)"
  single = re.findall(pattern + r" read=(isolated|completed)$", text, re.M)
  assert [row[0] for row in single] == ["1", "0"], single
  for high, victim, peer, flags, read in single:
    assert {victim, peer} == {"0", "1"}
    assert (read, int(flags)) == (("isolated", 4) if high == "1" else ("completed", 20))
  receipt["observed"] = {"replay": observations, "single": single, "pass": passed.group()}
  (root / "quad.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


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


def test_terminal_credit_boundary(tmp_path_factory: pytest.TempPathFactory) -> None:
  """N4 ledger, event table and Task terminal store in one continuous C2 run."""
  kills = {
    "t035-class.patch": "foreign terminal class",
    "t035-owner.patch": "published foreign owner",
    "t035-release.patch": "foreign WAIT release",
    "t035-full.patch": "overbooked Task credit",
    "t035-wrap.patch": "tag wrapped",
  }
  bench = Bench(
    "tb_cu_terminal_credit",
    (
      "w6/c033_event_pkg.sv",
      "w6/completion_bus.sv",
      "w6/wait_record.sv",
      "w6/event_table.sv",
      "w6/terminal_store.sv",
      "top/cu_move_ledger.sv",
      "w6/tb/tb_cu_terminal_credit.sv",
      "w6/tb/terminal_credit_seed.cc",
    ),
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_R5_EXEC",
      "--vpi",
      "--public-flat-rw",
      "-MAKEFLAGS",
      "OPT_FAST=-O0 OPT_SLOW=-O0",
    ),
  )
  evidence = run_slice(
    Slice(
      "t035-credit",
      (bench,),
      tuple(kills),
      bench,
      min_mutants=len(kills),
      rtl_dir=H / "rtl",
      mutants_dir=W6 / "mutants",
      assert_markers=("T035_ASSERT",),
      host_sources=(Path(__file__), *FRAGMENTS, SEAL),
    ),
    tmp_path_factory,
  )
  check_verdicts(evidence, pass_marker="T035_PASS")
  path = evidence["path"]
  text = (path / f"green-{bench.top}.log").read_text()
  assert re.search(
    r"^T035_PASS tb_cu_terminal_credit peak=16 actions=17 stored=17 consumed=17 "
    r"tasks=2 wrap=blocked checks=[1-9]\d*$",
    text,
    re.M,
  )
  results = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    log = (path / f"{label}.log").read_text()
    marker = f"T035_ASSERT {kills[patch]} "
    matches = [line for line in log.splitlines() if marker in line and "%Fatal:" in line]
    assert matches, f"{patch} did not exercise {marker}: {log[-1000:]}"
    results[patch] = {"label": label, "assertion": matches[0]}
  (path / "credit.json").write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
