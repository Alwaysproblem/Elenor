"""Card V4-18 live N=4 RTL acceptance: Ex1 (`cu_n4_pow`) and Ex2 (`cu_n4_matmul`).

Executes real `cn package`-equivalent dual-slot releases on the synchronized V4-16 `v4_n4` RTL
library (`builds_sync/v4_n4/libcn_cosim.so`, zero RTL/C-ABI/freeze changes):
- Ex1 `cu_n4_pow`: `ctx0` (Slot A), `ctx1` (Slot B), `dual` (`ctx0->A, ctx1->B`), `slot_swap`
  (`ctx0->B, ctx1->A`), verifying zero matrix grants/L/M/D/`vme_flags`, exact 8 FMA + 8 CVT RVV
  active elements, mutually incomparable disjoint per-Context `rvv_flags` (`OF|NX` vs `NV`), and
  exact logical oracle equality.
- Ex2 `cu_n4_matmul`: `ctx0` (Slot A), `ctx1` (Slot B), `dual` (`ctx0->A, ctx1->B`), `slot_swap`
  (`ctx0->B, ctx1->A`), using `cu_v4_adapter` pack/unpack cross-checked against the independent
  logical oracle `eval_logical_matmul_bf16`, verifying 16,384 MACs/owner (`{0: 8192, 1: 8192}`),
  full-width `valid_lanes == 16`, single-move + single-L1-read A sharing, 2 distinct VMEs/owner
  (4 distinct VMEs in `dual`), mutually incomparable `(vme=FLAG_OF, rvv=0)` vs `(vme=0, rvv=FLAG_NX)`,
  zero FP/non-FP identity post-op, and `check_v4_last_use_quota` conservation.
- Tampered-capture counterexample tests covering every Ex1 & Ex2 counterexample listed in
  `cu_v4_traceability.yaml`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_dual_block_matmul_a_sharing,
  verify_pure_vector_zero_matrix,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_run
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  pack_a,
  pack_b,
  pack_identity,
  pack_y,
  unpack_identity,
  unpack_y,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_NEG_ONE,
  BF16_ONE,
  BF16_POS_ZERO,
  BF16_QUARTER,
  BF16_SNAN,
  BF16_TWO,
  FLAG_NV,
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  eval_logical_matmul_bf16,
  eval_logical_pow_bf16,
  make_asymmetric_bf16_lanes,
  make_expected,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _v4_lib_and_receipt, requires_v4_builds

_SCRIPTS_LIB_DIR = H / "scripts/lib"
if str(_SCRIPTS_LIB_DIR) not in sys.path:
  sys.path.insert(0, str(_SCRIPTS_LIB_DIR))

import cu_kernel_build  # noqa: E402

import tempfile

V4_18_OUT_ROOT = Path(
  os.environ.get("CN_PYTEST_LIVE_ROOT", str(Path(tempfile.gettempdir()) / f"cn_v4_18_live_{os.getpid()}"))
)
_CFG_N4 = H / "configs/cu_c2_n4.yaml"


def _fresh_dir(name: str) -> Path:
  out = V4_18_OUT_ROOT / name
  if out.exists():
    shutil.rmtree(out)
  out.mkdir(parents=True, exist_ok=True)
  return out


def _package_formal(stem: str, dest: Path) -> Path:
  if dest.exists():
    shutil.rmtree(dest)
  binding = yaml.safe_load((H / f"kernels/bindings/{stem}.yaml").read_bytes())
  cfg = yaml.safe_load(_CFG_N4.read_bytes())
  rep = cu_kernel_build.build(binding, cfg, dest)
  assert rep["reload_identical"] is True
  return dest


def _ex1_inputs() -> tuple[bytes, bytes]:
  """Mutually incomparable nonzero RVV flags: ctx0=(0, OF|NX=0x05), ctx1=(0, NV=0x10)."""
  # ctx0: finite asymmetric + 0x7F00 (overflow -> +Inf, OF|NX)
  x0 = bf16_pack(
    [
      BF16_ONE,
      BF16_TWO,
      bf16_from_int_quarter(-3),  # -0.75
      bf16_from_int_quarter(10),  # 2.5
      0x7F00,  # 2^127 -> square overflows to +Inf (FLAG_OF | FLAG_NX)
      BF16_QUARTER,
      bf16_from_int_quarter(-12),  # -3.0
      bf16_from_int_quarter(5),  # 1.25
    ]
  )
  # ctx1: exact power-of-2 finite squares (0 flags) + BF16_SNAN (FLAG_NV only = 0x10!)
  x1 = bf16_pack(
    [
      BF16_ONE,
      BF16_TWO,
      0x3F00,  # 0.5
      BF16_NEG_ONE,
      BF16_SNAN,  # sNaN * sNaN -> qNaN (FLAG_NV only)
      0x4080,  # 4.0
      BF16_QUARTER,
      0xC000,  # -2.0
    ]
  )
  return x0, x1


def _ex2_inputs() -> tuple[tuple[bytes, bytes], tuple[bytes, bytes]]:
  """Mutually incomparable nonzero flags: ctx0=(vme=OF, rvv=0), ctx1=(vme=0, rvv=NX)."""
  # ctx0: exact small integers in {-2,-1,1,2} -> exact BF16 dot products (rvv_flags=0),
  # PLUS one multiply-stage overflow cell (OVF-MUL-01: 0x7F00 * 0x7F00 -> +Inf, vme=OF, rvv=0)!
  a0_lanes = [
    bf16_from_int_quarter(4 * ((((r * 5 + kk * 3 + 1) % 5) - 2) or 1))
    for r in range(16)
    for kk in range(32)
  ]
  b0_lanes = [
    bf16_from_int_quarter(4 * ((((kk * 7 + c * 3 + 2) % 5) - 2) or -1))
    for kk in range(32)
    for c in range(32)
  ]
  # Isolate k=5 row/col so ONLY (r=3, c=21) hits 0x7F00 * 0x7F00 -> +Inf!
  for r in range(16):
    a0_lanes[r * 32 + 5] = 0x7F00 if r == 3 else BF16_POS_ZERO
  for c in range(32):
    b0_lanes[5 * 32 + c] = 0x7F00 if c == 21 else BF16_POS_ZERO
  a0_log = bf16_pack(a0_lanes)
  b0_log = bf16_pack(b0_lanes)

  # ctx1: asymmetric finite BF16 with guaranteed fractional low-16-bit FP32 sum -> rvv=FLAG_NX, vme=0
  a1_lanes = list(make_asymmetric_bf16_lanes(16, 32, seed=41))
  b1_lanes = list(make_asymmetric_bf16_lanes(32, 32, seed=53))
  # Ensure (r=0, c=0) accumulates an exact FP32 value with bit 6 below BF16 LSB set -> NX on narrow!
  a1_lanes[0 * 32 + 0] = BF16_ONE
  b1_lanes[0 * 32 + 0] = BF16_ONE
  a1_lanes[0 * 32 + 1] = 0x3A80  # 2^-10
  b1_lanes[1 * 32 + 0] = BF16_ONE
  a1_log = bf16_pack(a1_lanes)
  b1_log = bf16_pack(b1_lanes)
  return (a0_log, b0_log), (a1_log, b1_log)


def _write_and_run_v4_pair(
  *,
  run_dir: Path,
  release_dir: Path,
  mode: str,
  slots_by_context: dict[int, str],
  inputs_by_name: dict[str, bytes],
  profile_id: str,
  max_cycles: int = 250000,
) -> tuple[Path, V4Launch, Path, Path]:
  lib, receipt_sha = _v4_lib_and_receipt(4)
  inp_dir = run_dir / "inputs"
  inp_dir.mkdir(parents=True, exist_ok=True)
  inputs_spec: dict[str, dict[str, str]] = {}
  for name, data in inputs_by_name.items():
    p = inp_dir / f"{name}.bin"
    p.write_bytes(data)
    inputs_spec[name] = {
      "path": p.relative_to(REPO_ROOT).as_posix(),
      "sha256": hashlib.sha256(data).hexdigest(),
    }

  pins = [0] if mode == "ctx0" else ([1] if mode == "ctx1" else [0, 1])
  scen = {
    "schema": V4_SCHEMA,
    "target": "cu_c2_n4",
    "release": release_dir.relative_to(REPO_ROOT).as_posix(),
    "receipt_sha256": receipt_sha,
    "program_epoch": 1,
    "mode": mode,
    "pins": pins,
    "slots_by_context": dict(slots_by_context),
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(4, include_rvv=True),
    "oracle_profile": {"id": profile_id, "numeric_profile": "w3_bf16_fp32_rod_v1"},
    "witness": None,
  }
  scen_path = run_dir / "scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  cap_dir = run_dir / "capture"
  rc = native_cu.run_v4_scenario(scen, scen_path, _CFG_N4, lib, 1, cap_dir)
  assert rc == 1, f"oracle-free run_v4_scenario must return EXIT_FAIL=1, got {rc}"
  launch = prepare_v4_launch(scen, scen_path, _CFG_N4, lib, mask=1)
  return cap_dir, launch, scen_path, lib


def _read_w1_rows(cap_dir: Path, report: Mapping[str, Any]) -> list[dict[str, Any]]:
  probe_dir = cap_dir / "passive/probe"
  req_path = probe_dir / "probe_request.json"
  if not req_path.is_file():
    req_path = probe_dir / "request.json"
  req = json.loads(req_path.read_text(encoding="utf-8"))
  return list(
    iter_v4_probe_stream(
      probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=req["streams"]["w1_budget"],
      run=str(report["probe_bundle"]["run"]),
      instances=int(report["probe_bundle"]["instances"]),
      last_edge=int(report["probe_bundle"]["last_edge"]),
    )
  )


def _renumber_v4_stream_seq(lines: list[str]) -> list[str]:
  """Contiguously renumber `seq` (0..N-1) across V4 probe stream data rows and update trailer."""
  header = lines[0]
  trailer = json.loads(lines[-1])
  data_rows: list[str] = []
  for seq_idx, ln in enumerate(lines[1:-1]):
    row = json.loads(ln)
    row["seq"] = seq_idx
    data_rows.append(json.dumps(row, separators=(",", ":")))
  trailer["records"] = len(data_rows)
  return [header, *data_rows, json.dumps(trailer, separators=(",", ":"))]


# ---------------------------------------------------------------------------
# 1. Ex1 `cu_n4_pow` Live RTL: ctx0, ctx1, dual, slot_swap
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_ex1_pow_live_ctx0_ctx1_dual_and_slot_swap() -> None:
  root = _fresh_dir("ex1_pow_suite")
  rel = _package_formal("cu_n4_pow", root / "rel_pow")
  dis = verify_slot_disasm_zero_unknown(rel, ("A", "B"))
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  x0_log, x1_log = _ex1_inputs()
  px0 = pack_identity(x0_log, shape=(8,), tensor_name="X0")
  px1 = pack_identity(x1_log, shape=(8,), tensor_name="X1")
  assert px0.zero_copy and px1.zero_copy

  led0, led1 = OracleLedger(), OracleLedger()
  y0_ref = eval_logical_pow_bf16(x0_log, led0)
  y1_ref = eval_logical_pow_bf16(x1_log, led1)
  assert led0.vme_flags == 0 and led0.rvv_flags == (FLAG_OF | FLAG_NX)
  assert led1.vme_flags == 0 and led1.rvv_flags == FLAG_NV
  assert (led0.rvv_flags & led1.rvv_flags) == 0

  single_outputs: dict[int, bytes] = {}
  single_flags: dict[int, tuple[int, int]] = {}
  single_dirs: dict[int, Path] = {}

  # ctx0 -> A, ctx1 -> B, dual (ctx0->A, ctx1->B), slot_swap (ctx0->B, ctx1->A)
  cases = [
    ("ctx0", "ctx0", {0: "A"}, {"X": px0.physical_bytes}, False),
    ("ctx1", "ctx1", {1: "B"}, {"ctx1_X": px1.physical_bytes}, False),
    ("dual", "dual", {0: "A", 1: "B"}, {"X": px0.physical_bytes, "ctx1_X": px1.physical_bytes}, True),
    ("slot_swap", "dual", {0: "B", 1: "A"}, {"X": px0.physical_bytes, "ctx1_X": px1.physical_bytes}, True),
  ]
  for name, mode, slots_map, inps, is_dual in cases:
    cap_dir, _launch, scen_path, lib = _write_and_run_v4_pair(
      run_dir=root / name,
      release_dir=rel,
      mode=mode,
      slots_by_context=slots_map,
      inputs_by_name=inps,
      profile_id=f"ex1_pow_{name}",
    )

    def _oracle(_raw: Mapping[str, bytes], *, _slots: dict[int, str] = slots_map) -> dict[int, CuExpected]:
      out_map: dict[int, CuExpected] = {}
      if 0 in _slots:
        out_map[0] = make_expected({"Y": y0_ref}, led0)
      if 1 in _slots:
        out_map[1] = make_expected({"Y": y1_ref}, led1)
      return out_map

    owners_expected_macs: dict[tuple[int, int], dict[int, int]] = {(ctx, 0): {} for ctx in slots_map}
    owners_expected_seeds: dict[tuple[int, int], int] = {(ctx, 0): 0 for ctx in slots_map}
    owners_expected_banks: dict[tuple[int, int], set[int]] = {(ctx, 0): set() for ctx in slots_map}
    report = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib,
      cap_dir,
      oracle=_oracle,
      expected_chain_macs_by_owner=owners_expected_macs,
      expected_seed_count_by_owner=owners_expected_seeds,
      expected_reused_banks_by_owner=owners_expected_banks,
      forbid_intermediate_l2_writes=True,
    )
    assert report["verdict"] == "PASS"
    assert report["executed_slots"]["by_context"] == {f"ctx{c}": s for c, s in sorted(slots_map.items())}
    for ctx, slot in slots_map.items():
      meta = report["executed_slots"]["by_owner"][f"ctx{ctx}_gen0"]
      assert meta["slot"] == slot
      assert meta["slot_address"] == (0x0 if slot == "A" else 0x1000)

    ex_rep = verify_pure_vector_zero_matrix(
      cap_dir,
      report,
      expected_in_bytes=16,
      expected_out_bytes=16,
      expected_fma_elems=8,
      expected_cvt_elems=8,
      require_dual_overlap=is_dual,
    )
    assert ex_rep["zero_matrix_verified"] is True

    # Unpack through adapter & check single-vs-dual exact equality
    for ctx in slots_map:
      raw_y = (cap_dir / f"passive/ctx{ctx}_Y.bin").read_bytes()
      uy = unpack_identity(raw_y, shape=(8,), tensor_name=f"Y_ctx{ctx}")
      assert uy.zero_copy is True
      assert uy.logical_bytes == (y0_ref if ctx == 0 else y1_ref)
      frow = next(f for f in report["flags"] if f["ctx_slot"] == ctx)
      f_tup = (int(frow["vme"]), int(frow["rvv"]))
      if not is_dual:
        single_outputs[ctx] = uy.logical_bytes
        single_flags[ctx] = f_tup
        single_dirs[ctx] = cap_dir
      else:
        assert uy.logical_bytes == single_outputs[ctx]
        assert f_tup == single_flags[ctx]

  # --- Ex1 Traceability Counterexamples (all 7 counterexamples from cu_v4_traceability.yaml) ---
  dual_dir = root / "dual/capture"
  dual_scen = root / "dual/scenario.yaml"
  lib, _ = _v4_lib_and_receipt(4)
  dual_oracle = lambda _r: {0: make_expected({"Y": y0_ref}, led0), 1: make_expected({"Y": y1_ref}, led1)}
  dual_rep = check_v4_general_run(dual_scen, _CFG_N4, lib, dual_dir, oracle=dual_oracle)

  # C1: nonzero_vme_grant_or_lmd_on_pow
  bad_lmd = copy.deepcopy(dual_rep)
  bad_lmd["streaming_edges"]["compute_events"] = 1
  with pytest.raises(
    CaptureError, match=r"pure-vector run observed forbidden matrix activity in edges\.jsonl"
  ) as c1:
    verify_pure_vector_zero_matrix(
      dual_dir,
      bad_lmd,
      expected_in_bytes=16,
      expected_out_bytes=16,
      expected_fma_elems=8,
      expected_cvt_elems=8,
    )
  assert c1.value.verdict == "FAIL"

  # C2: swapped_output_bytes / C7: swapped_ctx0_ctx1_outputs
  with pytest.raises(CaptureError, match=r"output mismatch|Y") as c2:
    check_v4_general_run(
      dual_scen,
      _CFG_N4,
      lib,
      dual_dir,
      oracle=lambda _r: {0: make_expected({"Y": y1_ref}, led0), 1: make_expected({"Y": y0_ref}, led1)},
    )
  assert c2.value.verdict == "FAIL"

  # C3: tampered_rvv_flags / C5: cross_context_rvv_flag_leak
  with pytest.raises(CaptureError, match=r"flag") as c3:
    check_v4_general_run(
      dual_scen,
      _CFG_N4,
      lib,
      dual_dir,
      oracle=lambda _r: {
        0: CuExpected({"Y": y0_ref}, 0, led0.rvv_flags | led1.rvv_flags),
        1: make_expected({"Y": y1_ref}, led1),
      },
    )
  assert c3.value.verdict == "FAIL"

  # C4: wrong_slot_relocation_pc (expect Slot A when ctx1 ran Slot B)
  with pytest.raises(CaptureError, match=r"slot") as c4:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      root / "ctx1/capture",
      oracle=lambda _r: {1: make_expected({"Y": y1_ref}, led1)},
      expected_slots_by_owner={(1, 0): "A"},
    )
  assert c4.value.verdict == "FAIL"

  # C6: synthesized_from_single_runs (splicing ctx0 and ctx1 single captures into fake dual dir)
  synth = root / "synth_pow_dual"
  shutil.copytree(single_dirs[0], synth)
  shutil.copyfile(single_dirs[1] / "passive/ctx1_Y.bin", synth / "passive/ctx1_Y.bin")
  with pytest.raises(CaptureError, match=r"digest|context|owner|slot|manifest|window|expected|dual"):
    check_v4_general_run(dual_scen, _CFG_N4, lib, synth, oracle=dual_oracle)

  # C6b: sequential non-co-resident dual w1_budget tamper -> rejected by require_dual_overlap=True
  seq_pow = root / "neg_seq_pow_dual"
  shutil.copytree(dual_dir, seq_pow)
  w1_p = seq_pow / "passive/probe/w1_budget.jsonl"
  w1_lines = w1_p.read_text(encoding="utf-8").splitlines()
  patched_w1 = []
  for ln in w1_lines:
    if '"event_kind":"group_admit"' in ln and '"ctx_slot":1' in ln:
      row = json.loads(ln)
      row["host_cycle"] = 1200  # strictly after ctx0 group_retire (~1090) -> zero co-residency!
      ln = json.dumps(row, separators=(",", ":"))
    patched_w1.append(ln)
  w1_p.write_text("\n".join(patched_w1) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match=r"ZERO W1 co-residency overlap") as c6b:
    verify_pure_vector_zero_matrix(
      seq_pow,
      dual_rep,
      expected_in_bytes=16,
      expected_out_bytes=16,
      expected_fma_elems=8,
      expected_cvt_elems=8,
      require_dual_overlap=True,
    )
  assert c6b.value.verdict == "FAIL"


# ---------------------------------------------------------------------------
# 2. Ex2 `cu_n4_matmul` Live RTL: ctx0, ctx1, dual, slot_swap + counterexamples
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_ex2_matmul_live_ctx0_ctx1_dual_and_slot_swap() -> None:
  root = _fresh_dir("ex2_matmul_suite")
  rel = _package_formal("cu_n4_matmul", root / "rel_matmul")
  dis = verify_slot_disasm_zero_unknown(rel, ("A", "B"))
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  (a0_log, b0_log), (a1_log, b1_log) = _ex2_inputs()
  pa0, pb0 = pack_a(a0_log, m=16, k=32, tensor_name="A0"), pack_b(b0_log, k=32, n=32, tensor_name="B0")
  pa1, pb1 = pack_a(a1_log, m=16, k=32, tensor_name="A1"), pack_b(b1_log, k=32, n=32, tensor_name="B1")

  # Independent logical oracle (NEVER shares adapter indexing!)
  tk_sched = (2,) * 16
  led0, led1 = OracleLedger(), OracleLedger()
  y0_log_ref = eval_logical_matmul_bf16(a0_log, b0_log, m=16, n=32, k=32, tk_schedule=tk_sched, ledger=led0)
  y1_log_ref = eval_logical_matmul_bf16(a1_log, b1_log, m=16, n=32, k=32, tk_schedule=tk_sched, ledger=led1)
  assert led0.vme_flags == FLAG_OF and led0.rvv_flags == 0
  assert led1.vme_flags == 0 and led1.rvv_flags == FLAG_NX
  assert y0_log_ref != y1_log_ref

  # Physical expected bytes for regrade_v4_pair; logical verification checks unpack_y vs y*_log_ref!
  y0_phys_bytes = pack_y(y0_log_ref, m=16, n=32).physical_bytes
  y1_phys_bytes = pack_y(y1_log_ref, m=16, n=32).physical_bytes

  single_outputs: dict[int, bytes] = {}
  single_flags: dict[int, tuple[int, int]] = {}
  single_dirs: dict[int, Path] = {}

  cases = [
    ("ctx0", "ctx0", {0: "A"}, {"A": pa0.physical_bytes, "B": pb0.physical_bytes}, False),
    ("ctx1", "ctx1", {1: "B"}, {"ctx1_A": pa1.physical_bytes, "ctx1_B": pb1.physical_bytes}, False),
    (
      "dual",
      "dual",
      {0: "A", 1: "B"},
      {
        "A": pa0.physical_bytes,
        "B": pb0.physical_bytes,
        "ctx1_A": pa1.physical_bytes,
        "ctx1_B": pb1.physical_bytes,
      },
      True,
    ),
    (
      "slot_swap",
      "dual",
      {0: "B", 1: "A"},
      {
        "A": pa0.physical_bytes,
        "B": pb0.physical_bytes,
        "ctx1_A": pa1.physical_bytes,
        "ctx1_B": pb1.physical_bytes,
      },
      True,
    ),
  ]

  launches: dict[str, V4Launch] = {}
  reports: dict[str, dict[str, Any]] = {}
  for name, mode, slots_map, inps, is_dual in cases:
    cap_dir, launch, scen_path, lib = _write_and_run_v4_pair(
      run_dir=root / name,
      release_dir=rel,
      mode=mode,
      slots_by_context=slots_map,
      inputs_by_name=inps,
      profile_id=f"ex2_matmul_{name}",
    )
    launches[name] = launch

    def _oracle(_raw: Mapping[str, bytes], *, _slots: dict[int, str] = slots_map) -> dict[int, CuExpected]:
      out_map: dict[int, CuExpected] = {}
      if 0 in _slots:
        out_map[0] = make_expected({"Y": y0_phys_bytes}, led0)
      if 1 in _slots:
        out_map[1] = make_expected({"Y": y1_phys_bytes}, led1)
      return out_map

    expected_chain_macs = {(ctx, 0): {0: 8192, 1: 8192} for ctx in slots_map}
    expected_seeds = {(ctx, 0): 2 for ctx in slots_map}
    expected_banks = {(ctx, 0): {0} for ctx in slots_map}
    report = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib,
      cap_dir,
      oracle=_oracle,
      expected_chain_macs_by_owner=expected_chain_macs,
      expected_seed_count_by_owner=expected_seeds,
      expected_reused_banks_by_owner=expected_banks,
      forbid_intermediate_l2_writes=True,
    )
    reports[name] = report
    assert report["verdict"] == "PASS"
    assert report["executed_slots"]["by_context"] == {f"ctx{c}": s for c, s in sorted(slots_map.items())}
    for ctx, slot in slots_map.items():
      meta = report["executed_slots"]["by_owner"][f"ctx{ctx}_gen0"]
      assert meta["slot"] == slot
      assert meta["slot_address"] == (0x0 if slot == "A" else 0x1000)

    ex_rep = verify_dual_block_matmul_a_sharing(
      cap_dir,
      launch,
      report,
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
      expected_tn=16,
      require_dual_overlap=is_dual,
    )
    assert ex_rep["a_shared_verified"] is True
    assert ex_rep["full_width_tn"] == 16
    if is_dual:
      assert ex_rep["all_active_instances"] == [0, 1, 2, 3]
    else:
      assert len(ex_rep["all_active_instances"]) == 2

    # V4-15 W1 conservation check under last_use: final_matrix_wait
    w1_rows = _read_w1_rows(cap_dir, report)
    lu_res = check_v4_last_use_quota(w1_rows, instances=4, require_early_overlap=False)
    assert len(lu_res["tile_lu_commits"]) == len(slots_map)
    assert len(lu_res["group_lu_acks"]) == len(slots_map)
    assert lu_res["max_reserved_pairs"] == 2 * len(slots_map)

    # Unpack DUT physical output through adapter and verify bitwise match vs independent logical oracle!
    for ctx in slots_map:
      raw_y = (cap_dir / f"passive/ctx{ctx}_Y.bin").read_bytes()
      uy = unpack_y(raw_y, m=16, n=32, tensor_name=f"Y_ctx{ctx}")
      assert uy.counts_toward_dut_cycles is False
      assert uy.logical_bytes == (y0_log_ref if ctx == 0 else y1_log_ref)
      frow = next(f for f in report["flags"] if f["ctx_slot"] == ctx)
      f_tup = (int(frow["vme"]), int(frow["rvv"]))
      if not is_dual:
        single_outputs[ctx] = uy.logical_bytes
        single_flags[ctx] = f_tup
        single_dirs[ctx] = cap_dir
      else:
        assert uy.logical_bytes == single_outputs[ctx]
        assert f_tup == single_flags[ctx]

  # --- Ex2 Traceability Counterexamples ---
  ctx0_dir = root / "ctx0/capture"
  dual_dir = root / "dual/capture"
  dual_scen = root / "dual/scenario.yaml"
  lib, _ = _v4_lib_and_receipt(4)
  dual_oracle = lambda _r: {
    0: make_expected({"Y": y0_phys_bytes}, led0),
    1: make_expected({"Y": y1_phys_bytes}, led1),
  }

  # E1: duplicate_A_move (renumbered valid mfe_w6 stream -> must reach semantic "A must be moved ONCE"!)
  dup_a = root / "neg_dup_a"
  shutil.copytree(ctx0_dir, dup_a)
  mfe_p = dup_a / "passive/probe/mfe_w6.jsonl"
  mfe_lines = mfe_p.read_text(encoding="utf-8").splitlines()
  dup_row_idx = next(
    i
    for i, ln in enumerate(mfe_lines[1:-1], start=1)
    if '"event_kind":"submit"' in ln and '"direction":"inbound"' in ln and '"frame_offset":0' in ln
  )
  mfe_lines.insert(dup_row_idx + 1, mfe_lines[dup_row_idx])
  mfe_lines = _renumber_v4_stream_seq(mfe_lines)
  mfe_p.write_text("\n".join(mfe_lines) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match=r"A must be moved ONCE") as e1:
    verify_dual_block_matmul_a_sharing(
      dup_a,
      launches["ctx0"],
      reports["ctx0"],
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
    )
  assert e1.value.verdict == "FAIL"

  # E2: swapped_B0_B1_blocks / E5: swapped_Y0_Y1_unpack
  y0_swapped_halves = y0_phys_bytes[512:] + y0_phys_bytes[:512]
  assert unpack_y(y0_swapped_halves, m=16, n=32).logical_bytes != y0_log_ref
  with pytest.raises(CaptureError, match=r"output mismatch|Y") as e2:
    check_v4_general_run(
      root / "ctx0/scenario.yaml",
      _CFG_N4,
      lib,
      ctx0_dir,
      oracle=lambda _r: {0: make_expected({"Y": y0_swapped_halves}, led0)},
    )
  assert e2.value.verdict == "FAIL"

  # E3a: identity_postop_inserted (renumbered valid w4_payload -> must reach "unexpected CPU read from Y"!)
  nonfp_y = root / "neg_nonfp_y_read"
  shutil.copytree(ctx0_dir, nonfp_y)
  w4_p = nonfp_y / "passive/probe/w4_payload.jsonl"
  w4_lines = w4_p.read_text(encoding="utf-8").splitlines()
  sample_req_idx = next(i for i, ln in enumerate(w4_lines[1:-1], start=1) if '"path_kind":"vec_req"' in ln)
  fake_y_read = json.loads(w4_lines[sample_req_idx])
  fake_y_read["addr"] = 0x10000 + 3072
  fake_y_read["byte_enable"] = "0x0"
  fake_y_read["byte_mask"] = "0xffffffff"
  w4_lines.insert(sample_req_idx + 1, json.dumps(fake_y_read, separators=(",", ":")))
  w4_lines = _renumber_v4_stream_seq(w4_lines)
  w4_p.write_text("\n".join(w4_lines) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match=r"unexpected CPU read from Y") as e3a:
    verify_dual_block_matmul_a_sharing(
      nonfp_y,
      launches["ctx0"],
      reports["ctx0"],
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
    )
  assert e3a.value.verdict == "FAIL"

  # E3b: identity_postop_inserted (monotonic rvv_falu_uop -> must reach "identity or extra FP post-op"!)
  fp_post = root / "neg_fp_postop"
  shutil.copytree(ctx0_dir, fp_post)
  uop_p = fp_post / "passive/probe/rvv_falu_uop.jsonl"
  uop_lines = uop_p.read_text(encoding="utf-8").splitlines()
  uop_tr = json.loads(uop_lines[-1])
  last_row = json.loads(uop_lines[-2])
  iss_edge = min(int(last_row["edge"]) + 1, int(uop_tr["last_edge"]) - 1)
  ret_edge = iss_edge + 1
  assert int(last_row["edge"]) <= iss_edge < ret_edge <= int(uop_tr["last_edge"])
  fake_iss = dict(
    json.loads(uop_lines[1]),
    edge=iss_edge,
    event="issue",
    op_seq=999999,
    uop_type=1,  # FALU_FMA
    sew=2,
    active_byte_mask=0xFFFF,
  )
  fake_ret = dict(fake_iss, event="return", edge=ret_edge)
  uop_tr["records"] = int(uop_tr["records"]) + 2
  uop_lines = [
    uop_lines[0],
    *uop_lines[1:-1],
    json.dumps(fake_iss, separators=(",", ":")),
    json.dumps(fake_ret, separators=(",", ":")),
    json.dumps(uop_tr, separators=(",", ":")),
  ]
  uop_p.write_text("\n".join(uop_lines) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match=r"identity or extra FP post-op detected in rvv_falu_uop") as e3b:
    verify_dual_block_matmul_a_sharing(
      fp_post,
      launches["ctx0"],
      reports["ctx0"],
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
    )
  assert e3b.value.verdict == "FAIL"

  # E4: wrong_slot_b_pc_window
  with pytest.raises(CaptureError, match=r"slot") as e4:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      root / "ctx1/capture",
      oracle=lambda _r: {1: make_expected({"Y": y1_phys_bytes}, led1)},
      expected_slots_by_owner={(1, 0): "A"},
    )
  assert e4.value.verdict == "FAIL"

  # E6: bad_vme_or_rvv_flags / E7: swapped_ctx0_ctx1_ledgers / cross_task_am_contamination
  with pytest.raises(CaptureError, match=r"flag") as e6:
    check_v4_general_run(
      dual_scen,
      _CFG_N4,
      lib,
      dual_dir,
      oracle=lambda _r: {
        0: make_expected({"Y": y0_phys_bytes}, led1),  # swapped ledgers!
        1: make_expected({"Y": y1_phys_bytes}, led0),
      },
    )
  assert e6.value.verdict == "FAIL"

  # E8: tn=12 tail-width regression in edges.jsonl compute event (tk=2 * tn=16 = 32 -> tk=2 * tn=12 = 24)
  tail_tn = root / "neg_tn12"
  shutil.copytree(ctx0_dir, tail_tn)
  edges_p = tail_tn / "passive/edges.jsonl"
  e_text = edges_p.read_text(encoding="utf-8")
  assert '"valid_lanes":32' in e_text or '"valid_lanes": 32' in e_text
  if '"valid_lanes":32' in e_text:
    edges_p.write_text(e_text.replace('"valid_lanes":32', '"valid_lanes":24', 1), encoding="utf-8")
  else:
    edges_p.write_text(e_text.replace('"valid_lanes": 32', '"valid_lanes": 24', 1), encoding="utf-8")
  with pytest.raises(CaptureError, match=r"valid_lanes=24 != expected full-width 32") as e8:
    verify_dual_block_matmul_a_sharing(
      tail_tn,
      launches["ctx0"],
      reports["ctx0"],
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
      expected_tn=16,
    )
  assert e8.value.verdict == "FAIL"

  # E9: synthesized_from_single_runs on dual
  synth_mm = root / "synth_matmul_dual"
  shutil.copytree(single_dirs[0], synth_mm)
  shutil.copyfile(single_dirs[1] / "passive/ctx1_Y.bin", synth_mm / "passive/ctx1_Y.bin")
  with pytest.raises(CaptureError, match=r"digest|context|owner|slot|manifest|window|expected|dual"):
    check_v4_general_run(dual_scen, _CFG_N4, lib, synth_mm, oracle=dual_oracle)
