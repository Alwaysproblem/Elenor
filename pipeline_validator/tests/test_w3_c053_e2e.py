"""C053 / W3-05 E2E unit & contract tests (host-side, deterministic, zero RTL fabrication)."""

from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
VERIF = H / "verification"
ORACLE = VERIF / "oracle"
SCRIPTS = H / "scripts"

for _p in (VERIF, ORACLE, SCRIPTS):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

import w3_aggregate_manifests as w3_agg  # noqa: E402
import w3_malignant_scenarios as w3_mal  # noqa: E402
from checkers import c4_numeric, g3_region_terminal as g3_chk  # noqa: E402

from pipeline_validator.config import HardwareConfig  # noqa: E402
from pipeline_validator.cosim import (  # noqa: E402
  abi as cn_abi,
  c041_trace,
  native_vme_w3,
  w3_trace_capture,
)
from pipeline_validator.trace import Tracer  # noqa: E402

MATRIX_YAML = VERIF / "matrix/w3_scenarios.yaml"
MALIGNANT_YAML = VERIF / "scenarios/w3_vme_malignant_numeric.yaml"


def _csrrwi(csr: int, uimm: int = 0) -> int:
  return (csr << 20) | (uimm << 15) | (0b101 << 12) | 0x73


def _retire_row(
  ctx: int, edge: int, lane: int, word: int, *, op_seq: int = 1, pc: int = 0x10
) -> dict[str, Any]:
  words = [0] * 16
  words[g3_chk.W_CTX_SLOT] = ctx
  words[g3_chk.W_OP_SEQ] = op_seq
  words[g3_chk.W_PC] = pc
  words[g3_chk.W_INSN] = word
  return {"tile": 0, "lane": lane, "edge_ordinal": edge, "words": words}


def _valid_vme_stream(ctx: int, base_edge: int) -> list[dict[str, Any]]:
  return [
    _retire_row(ctx, base_edge + 0, 0, _csrrwi(g3_chk.CSR_MREGION_START, 0), op_seq=1),
    _retire_row(ctx, base_edge + 2, 0, 0x43E06057, op_seq=2),  # VTZERO 0
    _retire_row(ctx, base_edge + 4, 0, _csrrwi(g3_chk.CSR_MREGION_FIRST, 0), op_seq=3),
    _retire_row(ctx, base_edge + 6, 0, 0xF28810F7, op_seq=4),  # VTFMM_ALT 0, 8, 16
    _retire_row(ctx, base_edge + 8, 0, _csrrwi(g3_chk.CSR_MREGION_FINAL, 0), op_seq=5),
    _retire_row(ctx, base_edge + 10, 0, 0xF28810F7, op_seq=6),  # VTFMM_ALT 0, 8, 16
    _retire_row(ctx, base_edge + 12, 0, 0x43F2E257, op_seq=7),  # VTMV_V_T
    _retire_row(ctx, base_edge + 14, 0, _csrrwi(g3_chk.CSR_MREGION_END, 0), op_seq=8),
    _retire_row(ctx, base_edge + 16, 0, _csrrwi(g3_chk.CSR_TASK_RET, 0), op_seq=9),
  ]


# ---------------------------------------------------------------------------
# 1. Passive trace capture & CN_REC_VME_RESULT handling
# ---------------------------------------------------------------------------


def test_probe_env_restores_previous_value(tmp_path: Path) -> None:
  key = w3_trace_capture.PROBE_ENV
  prev = os.environ.get(key)
  os.environ[key] = "/sentinel/prev"
  try:
    with w3_trace_capture.probe_env(tmp_path / "pdir") as p:
      assert p.is_dir()
      assert os.environ[key] == str((tmp_path / "pdir").resolve())
    assert os.environ[key] == "/sentinel/prev"
  finally:
    if prev is None:
      os.environ.pop(key, None)
    else:
      os.environ[key] = prev


def test_tee_tracer_and_trace_summary_schema(tmp_path: Path) -> None:
  hw = HardwareConfig().with_overrides(num_tiles=1)
  seen_a: list[str] = []
  seen_b: list[str] = []

  class _Rec(Tracer):
    def __init__(self, target: list[str]) -> None:
      super().__init__(hw)
      self._t = target

    def instant(self, track: str, thread: str, name: str, cycle: int, args: dict | None = None) -> None:
      self._t.append(f"{thread}:{name}@{cycle}")

  tee = w3_trace_capture._TeeTracer(_Rec(seen_a), _Rec(seen_b), hw)
  tee.instant("t", "Boundary:Retirement", "task_completion", 42, {"status": "DONE"})
  assert seen_a == ["Boundary:Retirement:task_completion@42"]
  assert seen_b == ["Boundary:Retirement:task_completion@42"]

  res = c041_trace.ArchiveResult(
    dir=tmp_path / "trace",
    paths={},
    window_sha256="a" * 64,
    evidence_sha256="b" * 64,
    record_count=12,
    report={
      "t_verdict": "PASS",
      "g2_pass": True,
      "probe_status": "ok",
      "checker": [
        {"name": "C1", "status": "PASS"},
        {"name": "C2", "status": "PASS"},
        {"name": "C3", "status": "PASS"},
      ],
    },
  )
  summ = w3_trace_capture.trace_summary(res)
  assert summ["checker_verdict"] == "PASS"
  assert summ["g2_pass"] is True
  assert summ["probe_status"] == "ok"
  assert summ["checker_statuses"] == {"C1": "PASS", "C2": "PASS", "C3": "PASS"}


def test_c041_trace_emits_vme_result_on_ctrl_not_debug(tmp_path: Path) -> None:
  hw = HardwareConfig().with_overrides(num_tiles=1)
  obs = c041_trace.C041TraceObserver(
    out_dir=tmp_path / "trace", hw=hw, run_id="r0", window_id="w0", scenario_id="s0", t_id="T-29"
  )
  words = [0] * 32
  words[0] = 0  # ctx_slot
  words[1] = 1  # ctx_generation
  words[2] = 1  # flags_valid
  words[3] = 0x14  # vme_flags
  words[4] = 0x05  # rvv_flags
  words[26] = 1  # vme_valid
  payload = struct.pack("<32I", *words)
  rec = cn_abi.CollectedRecord(
    slot_id=0,
    kind=cn_abi.CN_REC_VME_RESULT,
    byte_len=cn_abi.CN_VME_RESULT_BYTES,
    metadata_kind=cn_abi.CN_META_VME_RESULT_EDGE,
    metadata_value=77,
    data=payload,
  )
  obs._vme_result({"cycle": 80, "phase": "P1", "tile": 0}, rec)
  assert len(obs._records) == 1
  emitted = obs._records[0]
  assert emitted["protocol"] == "CTRL"
  assert emitted["kind"] == c041_trace.KIND_VME_RESULT
  assert emitted["reliability"] == "R1"
  assert obs._meta[0]["record_kind"] == "abi_other"
  assert obs._meta[0]["edge_ordinal"] == 77


# ---------------------------------------------------------------------------
# 2. C047 malignant oracle & native_vme_w3 helpers
# ---------------------------------------------------------------------------


def test_malignant_oracle_pins_and_kd01_divergence(tmp_path: Path) -> None:
  assert w3_mal.check_malignant_pins(MALIGNANT_YAML) == []
  cases = {c.name: c for c in w3_mal.derive_malignant_cases()}
  assert set(cases) == {"matmul_kblock_malignant", "matmul_kblock_tail_malignant"}
  for cname, case in cases.items():
    assert case.vme_flags_delta == 0x14, cname
    assert (case.rvv_flags_delta & 0x05) == 0x05, cname
    assert len(case.kd01_divergent_cells) >= 2, cname
    coords = {
      (row["row"], row["col"]): (row["normative_bf16_hex"], row["raw_spike_bf16_hex"])
      for row in case.kd01_divergent_cells
    }
    assert coords[(0, 1)] == ("7b80", "7f80")
    assert coords[(1, 1)] == ("fb80", "ff80")

  # Tampering 1 bit in pinned YAML MUST be caught by check_malignant_pins.
  doc = yaml.safe_load(MALIGNANT_YAML.read_text(encoding="utf-8"))
  hex_s = doc["cases"][0]["expect"]["output_bf16_hex"]
  doc["cases"][0]["expect"]["output_bf16_hex"] = ("0" if hex_s[0] != "0" else "1") + hex_s[1:]
  bad = tmp_path / "bad_malignant.yaml"
  bad.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
  assert w3_mal.check_malignant_pins(bad) != []


def test_strip_block_mset_preamble_and_opcode_matchers() -> None:
  msetmtype = (0b1000010 << 25) | (6 << 15) | (7 << 20) | (0b111 << 12) | 0x57
  msettn = (0b1000100 << 25) | (6 << 15) | (0b111 << 12) | (31 << 7) | 0x57
  text = struct.pack("<6I", 0x00000013, 0x00000013, msetmtype, msettn, 0x00000013, 0x00000013)
  patched, info = native_vme_w3.strip_block_mset_preamble(text, ((0, 8), (8, 20)), block_index=1)
  assert len(info) == 2
  assert struct.unpack_from("<I", patched, 8)[0] == native_vme_w3.RISCV_NOP
  assert struct.unpack_from("<I", patched, 12)[0] == native_vme_w3.RISCV_NOP
  assert native_vme_w3.is_vme_decl_first(_csrrwi(g3_chk.CSR_MREGION_FIRST, 0))
  assert native_vme_w3.is_vme_decl_end(_csrrwi(g3_chk.CSR_MREGION_END, 0))
  assert native_vme_w3.is_vtfmm(0xF28810F7)
  with pytest.raises(native_vme_w3.CosimInputError):
    native_vme_w3.strip_block_mset_preamble(text, ((0, 8),), block_index=2)


# ---------------------------------------------------------------------------
# 3. Scenario matrix completeness & repo-relative path discipline
# ---------------------------------------------------------------------------


def test_w3_scenario_matrix_complete_and_repo_relative() -> None:
  matrix = yaml.safe_load(MATRIX_YAML.read_text(encoding="utf-8"))
  assert matrix["schema"] == "cn_w3_scenario_matrix/v1"
  assert matrix["card"] == "C053"
  assert set(matrix["deferred_to_cs2"]) == {"T-28/n2", "T-31/cs2_completion", "T-68/n2"}

  scenarios = matrix["scenarios"]
  assert len(scenarios) == 11
  observed_families: set[str] = set()
  for scen in scenarios:
    rel = scen["path"]
    assert not rel.startswith("/")
    spath = REPO / rel
    assert spath.is_file(), f"missing committed scenario {rel}"
    sdoc = yaml.safe_load(spath.read_text(encoding="utf-8"))
    for path_key in ("package_root", "oracle_scenario", "kernel_mlir", "release_scenario"):
      if path_key in sdoc:
        assert not str(sdoc[path_key]).startswith("/"), f"{rel}.{path_key} must be repo-relative"
    if scen["name"] == "w3_vme_dual_contention":
      assert sdoc["modes"] == ["ctx1", "ctx0", "dual"], "ctx1 solo must run first"
    for sub in scen["subcases"]:
      observed_families.add(sub["family"])

  expected_families = set()
  for grp in matrix["family_coverage"].values():
    expected_families.update(grp)
  assert len(expected_families) == 16  # 15 compute families + scalar_ctl_v1
  assert observed_families == expected_families


# ---------------------------------------------------------------------------
# 4. Aggregator fail-closed & G3 checker T-62 / T-68 / policy checks
# ---------------------------------------------------------------------------


def test_aggregator_fails_closed_on_missing_or_incomplete(tmp_path: Path) -> None:
  cosim_root = tmp_path / "cosim"
  cosim_root.mkdir()
  with pytest.raises(RuntimeError, match="fail-closed"):
    w3_agg.aggregate_manifests(cosim_root=cosim_root, out_path=tmp_path / "m.json")


def _write_probe(run_dir: Path, events: list[dict[str, Any]]) -> None:
  pdir = run_dir / "probe"
  pdir.mkdir(parents=True, exist_ok=True)
  hdr = {"schema": "cn_probe_vme_region/v1", "tile": 0, "contexts": 2, "instances": 1}
  trailer = {"event": "end", "records": len(events) + 2, "complete": True}
  lines = [json.dumps(hdr, sort_keys=True)]
  lines.extend(json.dumps(e, sort_keys=True) for e in events)
  lines.append(json.dumps(trailer, sort_keys=True))
  (pdir / "vme_region_raw.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _valid_probe_events(ctx: int, base_edge: int, rid: int) -> list[dict[str, Any]]:
  return [
    {"edge": base_edge + 1, "event": "e1_grant", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 2, "event": "e2_accept", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 6, "event": "op_settle", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 14, "event": "end_accept", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 15, "event": "state_free", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 17, "event": "w6_region_done_ack", "ctx": ctx, "region_id": rid},
    {"edge": base_edge + 18, "event": "final_store_visible", "ctx": ctx, "region_id": 0},
    {"edge": base_edge + 19, "event": "mv_output_ready", "ctx": ctx, "region_id": 0},
  ]


def test_g3_region_checker_enforces_t62_and_t68_n1_lease(tmp_path: Path) -> None:
  # Valid single-context VME region passes (both reference and c048_tm12).
  good_single = tmp_path / "single"
  good_single.mkdir()
  (good_single / "retirements.jsonl").write_text(
    "\n".join(json.dumps(r) for r in _valid_vme_stream(0, 100)) + "\n"
  )
  _write_probe(good_single, _valid_probe_events(0, 100, 1))
  assert (
    g3_chk.verify_vme_region_probe_and_retirements(
      good_single, expected_contexts=(0,), mode_table="reference"
    )
    == []
  )
  assert (
    g3_chk.verify_vme_region_probe_and_retirements(
      good_single, expected_contexts=(0,), mode_table="c048_tm12"
    )
    == []
  )

  # Dropped REGION_START fails T-62.
  no_start = tmp_path / "no_start"
  no_start.mkdir()
  (no_start / "retirements.jsonl").write_text(
    "\n".join(json.dumps(r) for r in _valid_vme_stream(0, 100)[1:]) + "\n"
  )
  _write_probe(no_start, _valid_probe_events(0, 100, 1))
  errs = g3_chk.verify_vme_region_probe_and_retirements(no_start, expected_contexts=(0,))
  assert any("T-62" in e for e in errs)

  # Valid dual-context: overall lifetimes interleave while hardware [grant..w6_region_done_ack]
  # regions are strictly disjoint -> PASS!
  dual_good = tmp_path / "dual_good"
  dual_good.mkdir()
  dual_rows = [
    _retire_row(1, 95, 0, 0x00000013, op_seq=0),
    *_valid_vme_stream(0, 100),
    *_valid_vme_stream(1, 130),
  ]
  (dual_good / "retirements.jsonl").write_text("\n".join(json.dumps(r) for r in dual_rows) + "\n")
  dual_probe = sorted(
    _valid_probe_events(0, 100, 1) + _valid_probe_events(1, 130, 2), key=lambda r: int(r["edge"])
  )
  _write_probe(dual_good, dual_probe)
  assert g3_chk.verify_vme_region_probe_and_retirements(dual_good, expected_contexts=(0, 1)) == []

  # Overlapping dual-context hardware VME leases -> FAIL T-68 N=1 exclusivity!
  dual_bad = tmp_path / "dual_bad"
  dual_bad.mkdir()
  bad_rows = [
    *_valid_vme_stream(0, 100),
    *_valid_vme_stream(1, 106),
  ]
  (dual_bad / "retirements.jsonl").write_text("\n".join(json.dumps(r) for r in bad_rows) + "\n")
  bad_probe = sorted(
    _valid_probe_events(0, 100, 1) + _valid_probe_events(1, 106, 2), key=lambda r: int(r["edge"])
  )
  _write_probe(dual_bad, bad_probe)
  errs = g3_chk.verify_vme_region_probe_and_retirements(dual_bad, expected_contexts=(0, 1))
  assert any("N=1 hardware lease overlap" in e for e in errs)


def test_c4_numeric_rejects_kd01_relaxation_and_keeps_legacy_compat(tmp_path: Path) -> None:
  # Legacy manifest without g3_runs still works cleanly.
  ev = tmp_path / "a.txt"
  ev.write_text("ok")
  import hashlib

  m_legacy = tmp_path / "legacy.json"
  m_legacy.write_text(
    json.dumps({"evidence": [{"name": "a", "path": str(ev), "sha256": hashlib.sha256(b"ok").hexdigest()}]})
  )
  rep = c4_numeric.verify_manifest(m_legacy, tmp_path / "out_legacy")
  assert rep["verified"] is True
  assert "g3_summary" not in rep

  # Forbidden KD-01 relaxation key fails with POLICY_VIOLATION.
  m_relax = tmp_path / "relax.json"
  m_relax.write_text(json.dumps({"allow_kd01_relaxation": True, "evidence": []}))
  rep2 = c4_numeric.verify_manifest(m_relax, tmp_path / "out_relax")
  assert rep2["verified"] is False
  assert any("POLICY_VIOLATION" in str(c.get("reason")) for c in rep2["checks"])
