"""V4-23 live N=1..4 RTL concurrent MAC & FOUR_MAC diagnostic suite.

Runs inside the locked `coral-nexus-builder:c002` container against synchronized V4-16 libraries
(`CN_CU_V4_BUILD_ROOT/v4_n{1,2,3,4}/libcn_cosim.so`), strictly honoring
`signoff_scope: diagnostic_completeness_only` (hard capability gate deferred to V4-24).

Covers:
  1. AT-01 single-Context N=1..4 (1 VME on N=1/2, 2 VMEs with true MAC intersection on N=3/4) +
     exact live `bp_cu_exec_attach_v4` refusal of 2-VME request on N=2 (`n2_request_two_vme_rejected`).
  2. AT-02 N=2 (1+1) uninjected full-pool concurrent MAC diagnostics.
  3. AT-02 N=3 (2+1) symmetric (`s2 + s1`) AND asymmetric dual-AM (`s2 + asym_s1`, 4 live AM banks +
     post-short-chain continuation on AM1).
  4. AT-02 N=4 (2+2) uninjected burst-PRELOAD interleaved (`cu_v4_mac_s2_n4`) + Slot Swap control.
  5. Plan §7.3(6) 3-schedule comparison on uninjected N=4 (2+2): paired VRF (`Ex2 cu_n4_matmul`) and
     streaming K-loop PRELOAD (`Ex3 cu_n4_matmul_kloop`) alongside burst-PRELOAD (`cu_v4_mac_s2_n4`).
  6. AT-02 N=4 (2+2) reverse-submit fairness (`pins=[1, 0]`, MAT-19 physical grant-mask flip) AND
     context-scoped single-side backpressure (`delay_read` on `ctx_slot=1`, zero peer delays,
     bit-exact peer progress, and `injected=True`/`injected=False` FOUR_MAC refusal).
"""

from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import os
import shutil
import struct
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_multi_check, cu_v4_regrade
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import _load_policies_from_release
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import CuExpected
from hardware.coral_nexus.verification.oracle import cu_v4_oracle
from pipeline_validator.cosim import abi as cn_abi, cu_exec_abi as cu_exec, native_cu
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.cu_launch import prepare_v4_launch
from pipeline_validator.cosim.cu_plan import default_v4_capture

REPO_ROOT = Path(__file__).resolve().parents[2]
H = REPO_ROOT / "hardware/coral_nexus"

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_V4_16_SYNC_ROOT = (REPO_ROOT / "out/coral_nexus/V4-16/attempt-001/builds_sync").resolve()


def _resolve_v4_23_out_root() -> Path:
  env_diag = os.environ.get("CN_CU_V4_DIAG_OUT_ROOT")
  if env_diag:
    return Path(env_diag) / "v4_23"
  env_build = os.environ.get("CN_CU_V4_BUILD_ROOT")
  if env_build:
    resolved = Path(env_build).resolve()
    if resolved != _V4_16_SYNC_ROOT:
      return resolved.parent / "regress_diag/v4_23"
  return REPO_ROOT / "out/coral_nexus/V4-23/attempt-001"


BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
BUILD_ROOT: Path | None = Path(BUILD_ROOT_ENV) if BUILD_ROOT_ENV else None
V4_23_ROOT = _resolve_v4_23_out_root()
V4_23_LIVE_ROOT = V4_23_ROOT / "pytest_live"
V4_23_DIAG_ROOT = V4_23_ROOT / "diagnostics"


def _have_all_v4_builds() -> bool:
  return BUILD_ROOT is not None and all(
    (BUILD_ROOT / f"v4_n{n}" / "libcn_cosim.so").is_file() for n in (1, 2, 3, 4)
  )


_SKIP_REASON = (
  "CN_CU_V4_BUILD_ROOT not set (run inside coral-nexus-builder:c002 with CN_CU_V4_BUILD_ROOT=...)"
  if BUILD_ROOT is None
  else f"Requires synchronized v4_n1..4 builds under {BUILD_ROOT}"
)
requires_v4_builds = pytest.mark.skipif(not _have_all_v4_builds(), reason=_SKIP_REASON)


def _load_yaml(path: Path) -> dict[str, Any]:
  return yaml.safe_load(path.read_text(encoding="utf-8"))


def _lib_and_receipt(n: int) -> tuple[Path, str]:
  assert BUILD_ROOT is not None
  d = BUILD_ROOT / f"v4_n{n}"
  lib = d / "libcn_cosim.so"
  meta = json.loads((d / "build_meta.json").read_text(encoding="utf-8"))
  receipt_sha = meta.get("receipt_sha256")
  if not receipt_sha:
    receipt_sha = hashlib.sha256((d / "build_meta.json").read_bytes()).hexdigest()
  return lib, receipt_sha


def _write_diag_json(name: str, payload: dict[str, Any]) -> Path:
  V4_23_DIAG_ROOT.mkdir(parents=True, exist_ok=True)
  out = V4_23_DIAG_ROOT / f"{name}.json"
  out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return out


def _build_repo_release(
  work: Path, n: int, binding_by_slot: dict[str, str]
) -> tuple[Path | dict[str, Path], dict[str, dict[str, Any]]]:
  cfg = _load_yaml(H / f"configs/cu_c2_n{n}.yaml")
  rels: dict[str, Path] = {}
  for slot, bname in binding_by_slot.items():
    doc = _load_yaml(H / "kernels/bindings" / bname)
    out = work / f"rel_{slot}_{bname.removesuffix('.yaml')}"
    if out.exists():
      shutil.rmtree(out)
    rep = cu_kernel_build.build(doc, cfg, out)
    assert rep["reload_identical"] is True
    rels[slot] = out
  release = rels if "B" in rels else rels["A"]
  # Only the linked packages carry the PC ranges used to attribute E2 accepts.
  return release, _load_policies_from_release(release)


# ---------------------------------------------------------------------------
# 1. Pure-Integer Oracle Input Generators (Asymmetric, Disjoint OF / NX Flags)
# ---------------------------------------------------------------------------


def _f32_to_bf16_u16(val: float) -> int:
  bits = struct.unpack("<I", struct.pack("<f", val))[0]
  return (bits >> 16) & 0xFFFF


def _pack_bf16(vals: list[int]) -> bytes:
  return struct.pack(f"<{len(vals)}H", *vals)


def _make_k_major_matrix(k: int, n_cols: int, *, seed: int, scale: float = 0.25) -> list[int]:
  # Exact quarter/half integers in {-0.5, 0.0, +0.5} keep all K=128/256 dot-product sums exact in BF16
  # (zero accidental FLAG_NX/FLAG_OF) while breaking symmetry across rows, cols, chains, and contexts!
  del scale
  vals = (_f32_to_bf16_u16(-0.5), _f32_to_bf16_u16(0.0), _f32_to_bf16_u16(0.5))
  out: list[int] = []
  x = (seed * 2654435761 + 17) & 0xFFFFFFFF
  for _ in range(k * n_cols):
    x = (1664525 * x + 1013904223) & 0xFFFFFFFF
    out.append(vals[(x >> 20) % 3])
  return out


def _make_mac_inputs_and_oracle(
  *, k_chains: list[int], ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> tuple[dict[str, bytes], CuExpected]:
  """Build shared-A (max K) + concatenated B blocks + pure-integer oracle expected Y & flags."""
  k_max = max(k_chains)
  a_u16 = _make_k_major_matrix(k_max, 16, seed=ctx_seed * 13 + 3, scale=0.25)
  b_blocks: list[list[int]] = []
  for ci, kv in enumerate(k_chains):
    b_blocks.append(_make_k_major_matrix(kv, 16, seed=ctx_seed * 31 + ci * 7 + 5, scale=0.25))

  if inject_of:
    # Guaranteed VME FP32 overflow -> FLAG_OF (4), RVV 0!
    a_u16[0] = 0x7F00
    b_blocks[0][0] = 0x7F00
    for kk in range(1, k_chains[0]):
      a_u16[kk * 16 + 0] = 0x0000
      b_blocks[0][kk * 16 + 0] = 0x0000
  elif inject_nx:
    # Guaranteed exact FP32 sum requiring RNE rounding on BF16 narrow -> VME 0, RVV FLAG_NX (1)!
    # Row 0 col 0: sum = 1.0 + 2^-8 -> exact in FP32, inexact in BF16 (mantissa 7 bits)!
    for kk in range(k_chains[0]):
      a_u16[kk * 16 + 0] = 0x0000
      b_blocks[0][kk * 16 + 0] = 0x0000
    a_u16[0] = _f32_to_bf16_u16(1.0)
    b_blocks[0][0] = _f32_to_bf16_u16(1.0)
    a_u16[16] = _f32_to_bf16_u16(1.0 / 256.0)
    b_blocks[0][16] = _f32_to_bf16_u16(1.0)

  ledger = cu_v4_oracle.OracleLedger()
  y_bytes = bytearray()
  for ci, kv in enumerate(k_chains):
    a_slice = a_u16[: kv * 16]
    acc = cu_v4_oracle.eval_vme_matmul_fp32(
      _pack_bf16(a_slice),
      _pack_bf16(b_blocks[ci]),
      m=16,
      n=16,
      k=kv,
      a_stride=32,
      b_stride=32,
      tk_schedule=(2,) * (kv // 2),
      ledger=ledger,
    )
    for row in acc:
      y_bytes.extend(cu_v4_oracle.bf16_pack(cu_v4_oracle.eval_rvv_narrow(row, ledger)))

  b_all: list[int] = []
  for blk in b_blocks:
    b_all.extend(blk)
  inputs = {"A": _pack_bf16(a_u16), "B": _pack_bf16(b_all)}
  expected = CuExpected(
    outputs={"Y": bytes(y_bytes)}, vme_flags=ledger.vme_flags, rvv_flags=ledger.rvv_flags
  )
  if inject_of:
    assert expected.vme_flags & cu_v4_oracle.FLAG_OF
  if inject_nx:
    assert expected.rvv_flags & cu_v4_oracle.FLAG_NX
  return inputs, expected


def _write_input_files(
  in_dir: Path, inputs_by_ctx: dict[int, dict[str, bytes]]
) -> dict[str, dict[str, str]]:
  in_dir.mkdir(parents=True, exist_ok=True)
  spec: dict[str, dict[str, str]] = {}
  for ctx, blobs in sorted(inputs_by_ctx.items()):
    for name, raw in sorted(blobs.items()):
      key = name if ctx == 0 else f"ctx{ctx}_{name}"
      p = in_dir / f"{key}.bin"
      p.write_bytes(raw)
      spec[key] = {"path": str(p.relative_to(REPO_ROOT)), "sha256": hashlib.sha256(raw).hexdigest()}
  return spec


def _slot_by_owner_from_window(
  cap_dir: Path, slots_by_context: dict[int, str]
) -> dict[tuple[int, int], str]:
  win = json.loads((cap_dir / "passive/window.json").read_text(encoding="utf-8"))
  return {
    (int(a["owner"]["ctx_slot"]), int(a["owner"]["ctx_generation"])): slots_by_context[
      int(a["owner"]["ctx_slot"])
    ]
    for a in win["admissions"]
  }


def _run_v4_live(
  work: Path,
  release: Path | dict[str, Path],
  *,
  n: int,
  mode: str,
  pins: list[int],
  slots_by_context: dict[int, str],
  inputs_by_ctx: dict[int, dict[str, bytes]],
  expected_by_ctx: dict[int, CuExpected],
  epoch: int,
  max_cycles: int = 350000,
  inject: dict[str, Any] | None = None,
  lib_receipt: tuple[Path, str] | None = None,
) -> tuple[Path, dict[str, Any]]:
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  lib, receipt_sha = _lib_and_receipt(n) if lib_receipt is None else lib_receipt
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  in_spec = _write_input_files(work / "inputs", inputs_by_ctx)
  rel_field: str | dict[str, str] = (
    {k: str(v.relative_to(REPO_ROOT)) for k, v in release.items()}
    if isinstance(release, dict)
    else str(release.relative_to(REPO_ROOT))
  )
  cap_cfg = default_v4_capture(n, include_rvv=True)
  if max_cycles > 350000:
    cap_cfg["edges"]["max_edges"] = max(int(cap_cfg["edges"]["max_edges"]), 120000)
    cap_cfg["edges"]["max_edge_records"] = max(int(cap_cfg["edges"]["max_edge_records"]), 120000 * n)
    cap_cfg["edges"]["max_total_bytes"] = max(int(cap_cfg["edges"]["max_total_bytes"]), 512 * 1024 * 1024)
  scen_doc = {
    "schema": "cn_cu_v4_onetile/v1",
    "target": f"cu_c2_n{n}",
    "release": rel_field,
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": {int(k): v for k, v in slots_by_context.items()},
    "inputs": in_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": cap_cfg,
    "oracle_profile": None,
    "witness": None,
  }
  scen_path = work / "scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen_doc, sort_keys=False), encoding="utf-8")
  out_dir = work / "capture"

  if inject is None:
    rc = native_cu.run_v4_scenario(scen_doc, scen_path, cfg_path, lib, 1, out_dir)
    assert rc == 1, f"oracle-free run_v4_scenario must return EXIT_FAIL=1, got {rc}"
    rep = cu_v4_regrade.regrade_v4_directory(
      scen_path, cfg_path, lib, out_dir, oracle=lambda _inp: {c: expected_by_ctx[c] for c in pins}
    )
    assert rep["verdict"] == "PASS", f"regrade_v4_directory failed: {rep}"
    return out_dir, rep

  launch = prepare_v4_launch(scen_doc, scen_path, cfg_path, lib)

  # Context-scoped external link delay_read injection (zero shared-bridge crosstalk!):
  baseline = native_cu._run(
    launch.program,
    launch.library,
    launch.identity,
    launch.inputs,
    launch.plan.max_cycles,
    inject,
    False,
    out_dir / "normal",
    None,
    programs=launch.programs,
    receipt_sha256=launch.plan.receipt_sha256,
    edge_limits=launch.plan.edge_limits,
    probe_limits=launch.plan.probe_limits,
    include_rvv=launch.plan.include_rvv,
    record_boundary=True,
  )
  actual = native_cu._run(
    launch.program,
    launch.library,
    launch.identity,
    launch.inputs,
    launch.plan.max_cycles,
    inject,
    False,
    out_dir / "passive",
    out_dir / "normal",
    programs=launch.programs,
    receipt_sha256=launch.plan.receipt_sha256,
    edge_limits=launch.plan.edge_limits,
    probe_limits=launch.plan.probe_limits,
    include_rvv=launch.plan.include_rvv,
    record_boundary=True,
  )
  assert baseline == actual, "passive observation perturbed service transcript"
  # V4-14 baseline purity invariant: regrade_v4_pair MUST refuse perturbed link-delay runs.
  with pytest.raises(CaptureError, match="perturbed"):
    cu_v4_regrade.regrade_v4_pair(
      launch, out_dir, oracle=lambda _inp: {c: expected_by_ctx[c] for c in pins}
    )
  win = json.loads((out_dir / "passive/window.json").read_text(encoding="utf-8"))
  svc = json.loads((out_dir / "passive/services.json").read_text(encoding="utf-8"))
  assert svc.get("faults") == [] and svc.get("residual_pending") == [] and svc.get("unclosed") == []
  assert svc.get("delays") and int(svc.get("withheld", 0)) >= int(inject.get("edges", 0))
  for ctx in pins:
    exp = expected_by_ctx[ctx]
    key = f"ctx{ctx}_Y" if f"ctx{ctx}_Y" in win["outputs"] else "Y"
    assert win["outputs"][key] == hashlib.sha256(exp.outputs["Y"]).hexdigest()
    f_row = next(f for f in win["flags"] if int(f["ctx_slot"]) == ctx)
    assert int(f_row["vme"]) == exp.vme_flags and int(f_row["rvv"]) == exp.rvv_flags
  return out_dir, {"verdict": "PASS", "injected": True}


def _extract_inbound_and_mac_edges(
  cap_dir: Path, *, target_ctx: int, peer_ctx: int, target_frame_off: int = 4096
) -> dict[str, int]:
  """Extract target inbound local_close edge & peer first effective MAC edge from passive probes."""
  probe = cap_dir / "passive/probe"
  mv_txn: int | None = None
  target_close: int | None = None
  for ln in (probe / "mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if int(row["owner"]["ctx_slot"]) != target_ctx:
      continue
    ek = row["event_kind"]
    if (
      ek == "submit"
      and row["direction"] == "inbound"
      and int(row["frame_offset"]) == target_frame_off
      and mv_txn is None
    ):
      mv_txn = int(str(row["txn_id"]), 16)
    elif ek == "local_close" and row["direction"] == "inbound" and mv_txn is not None:
      if int(str(row["txn_id"]), 16) == mv_txn:
        target_close = int(row["edge"])
  peer_first_mac: int | None = None
  for ln in (probe / "stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if (
      isinstance(row.get("owner"), dict)
      and int(row["owner"]["ctx_slot"]) == peer_ctx
      and row.get("source_delivery_kind") in ("preload_mac", "vrf_mac")
      and int(row.get("effective_work", 0)) > 0
      and int(row.get("diag_zero_or_cancel", 0)) == 0
    ):
      peer_first_mac = int(row["edge"])
      break
  assert target_close is not None and peer_first_mac is not None
  return {"target_inbound_close": target_close, "peer_first_mac": peer_first_mac}


# ---------------------------------------------------------------------------
# 2. Live AT-01: Single-Context N=1..4 + Live N=2 2-VME Attach Refusal
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_23_at01_single_ctx_n1_to_n4_and_n2_refusal() -> None:
  work = V4_23_LIVE_ROOT / "at01_single_ctx"
  summary: dict[str, Any] = {}

  # N=1 single Task 1 VME (ZERO CU_SELECT)
  rel1, pol1 = _build_repo_release(work / "n1", 1, {"A": "cu_v4_mac_s1_n1.yaml"})
  inp1, exp1 = _make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=11, inject_of=True)
  cap1, _ = _run_v4_live(
    work / "n1/run",
    rel1,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp1},
    expected_by_ctx={0: exp1},
    epoch=2301,
  )
  diag1 = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap1,
    instances=1,
    policies_by_slot=pol1,
    slot_by_owner=_slot_by_owner_from_window(cap1, {0: "A"}),
    topology="1",
    task_limit=1,
  )
  assert diag1["integrity_verdict"] == "PASS" and diag1["capability_verdict"] == "PASS"
  summary["n1_single_1"] = diag1

  # N=2 single Task 1 VME
  rel2, pol2 = _build_repo_release(work / "n2", 2, {"A": "cu_v4_mac_s1_n2.yaml"})
  inp2, exp2 = _make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=13, inject_nx=True)
  cap2, _ = _run_v4_live(
    work / "n2/run",
    rel2,
    n=2,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp2},
    expected_by_ctx={0: exp2},
    epoch=2302,
  )
  diag2 = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap2,
    instances=2,
    policies_by_slot=pol2,
    slot_by_owner=_slot_by_owner_from_window(cap2, {0: "A"}),
    topology="single_1",
    task_limit=1,
  )
  assert diag2["integrity_verdict"] == "PASS" and diag2["capability_verdict"] == "PASS"
  summary["n2_single_1"] = diag2

  # N=2 negative refusal: BOTH Python CuExecSession.bind (EXEC_TASK_QUOTA) AND live C-ABI
  # bp_cu_exec_attach_v4 reject a 2-VME table (task_pairs=2 > task_limit=1) on cu_c2_n2 with
  # CN_ERR_RANGE + CN_V4_REJ_TABLE_EXCEEDS_12008_BYTES_OR_1501_WORDS_OR_COUNT_CAP & zero cycles!
  assert isinstance(rel2, Path)
  cfg_n2_path = H / "configs/cu_c2_n2.yaml"
  cfg_n2 = _load_yaml(cfg_n2_path)
  prog_n2 = compile_cu(rel2, "A", cfg_n2_path, cfg_n2, epoch=2309, pins=(0,))
  p0, p1 = prog_n2.projections
  assert p0.v4_commit is not None and p1.v4_commit is not None
  mut_tbl = bytearray(p0.table_bytes)
  struct.pack_into("<Q", mut_tbl, 24, 2)  # task_pairs = 2 > task_limit = 1 on cu_c2_n2!
  mut_tbl_bytes = bytes(mut_tbl)
  bad_commit = copy.copy(p0.v4_commit)
  object.__setattr__(bad_commit, "table", mut_tbl_bytes)
  object.__setattr__(bad_commit, "expected_table_sha256", hashlib.sha256(mut_tbl_bytes).digest())
  bad_p0 = replace(p0, table_bytes=mut_tbl_bytes, v4_commit=bad_commit)
  lib_n2, rsha_n2 = _lib_and_receipt(2)
  abi_n2 = cn_abi.load(lib_n2)
  session = cu_exec.CuExecSession(abi_n2, target=cfg_n2, table_version=4, receipt_sha256=rsha_n2)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  try:
    with pytest.raises(cu_exec.CuExecError) as py_exc:
      session.bind((bad_p0, p1), cfg=begin_cfg)
    assert py_exc.value.code == "EXEC_TASK_QUOTA"
    assert abi_n2._sim is None

    # Now drive the live C-ABI bp_cu_exec_bind_v4 + bp_cu_exec_attach_v4 directly on v4_n2
    # to prove the provider itself rejects task_pairs=2 > task_limit=1 with zero cycles.
    caps = session.negotiate()
    assert session._provider_caps_sha256 is not None
    v4_commits = (bad_commit, p1.v4_commit)
    setups = (cn_abi.CnProgramSetup * 2)()
    v4_pins = (cu_exec._V4Pin * 2)()
    for idx, cmt in enumerate(v4_commits):
      setups[idx] = cu_exec.exec_counted_setup(cmt.identity)
      v4_pins[idx].setup = setups[idx]
      v4_pins[idx].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.expected_table_sha256)
      v4_pins[idx].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.progress_sha256)
      v4_pins[idx].table_bytes = len(cmt.table)
      v4_pins[idx].table_version = cu_exec.EXEC_V4_ABI_VERSION
      v4_pins[idx].reserved0 = 0
      v4_pins[idx].reserved1 = 0
    commit_rows, commit_keep = cu_exec.CuTransport._commit_rows(v4_commits, v4=True)
    begin_cfg.setup_count = 2
    begin_cfg.setups = ctypes.cast(setups, ctypes.POINTER(cn_abi.CnProgramSetup))
    sim_ptr = ctypes.c_void_p()
    bind_rc = int(
      session._bind_fn(
        cu_exec.EXEC_V4_ABI_VERSION,
        ctypes.byref(caps),
        ctypes.sizeof(cu_exec.CnCuExecCapsV1),
        ctypes.byref(begin_cfg),
        ctypes.sizeof(cn_abi.CnBeginCfg),
        commit_rows,
        ctypes.sizeof(cu_exec.CnCuTrustedCommitC),
        v4_pins,
        ctypes.sizeof(cu_exec._V4Pin),
        2,
        ctypes.byref(sim_ptr),
      )
    )
    del commit_keep
    assert bind_rc == cn_abi.CN_OK and sim_ptr.value
    abi_n2._sim = sim_ptr
    envelopes = [
      cu_exec.CuSetupEnvelope(
        cmt.identity,
        body=cmt.policy,
        provider_caps_sha256=session._provider_caps_sha256,
        target_caps_sha256=cmt.target_caps_sha256,
      )
      for cmt in v4_commits
    ]
    env_rows, env_keep = cu_exec.CuTransport._envelope_rows(envelopes)
    v4_uploads = (cu_exec._V4Upload * 2)()
    v4_table_keep: list[Any] = []
    for idx, (env_row, cmt) in enumerate(zip(env_rows, v4_commits, strict=True)):
      buf = (ctypes.c_uint8 * len(cmt.table)).from_buffer_copy(cmt.table)
      v4_table_keep.append(buf)
      v4_uploads[idx].envelope = env_row
      v4_uploads[idx].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      v4_uploads[idx].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.progress_sha256)
      v4_uploads[idx].table_bytes = len(cmt.table)
      v4_uploads[idx].table_version = cu_exec.EXEC_V4_ABI_VERSION
      v4_uploads[idx].reserved0 = 0
      v4_uploads[idx].reserved1 = 0
    attach_rc = int(
      session._attach_fn(
        abi_n2._sim, cu_exec.EXEC_V4_ABI_VERSION, v4_uploads, ctypes.sizeof(cu_exec._V4Upload), 2
      )
    )
    del env_keep, v4_table_keep
    assert attach_rc == cn_abi.CN_ERR_RANGE
    rej_code, rej_name = session.last_reject()
    assert rej_name == "table_exceeds_12008_bytes_or_1501_words_or_count_cap"
    assert int(abi_n2.status().posedge_count) == 0
    summary["n2_request_two_vme_rejected"] = {
      "verdict": "PASS",
      "python_client_reject": py_exc.value.code,
      "cabi_attach_rc": attach_rc,
      "reject_code": rej_code,
      "reject_name": rej_name,
      "posedge_count": int(abi_n2.status().posedge_count),
    }
  finally:
    abi_n2.destroy()

  # N=3 & N=4 single Task 2 VMEs (AT-01 true same-Task 2-VME MAC intersection)
  for n in (3, 4):
    rel_s2, pol_s2 = _build_repo_release(work / f"n{n}", n, {"A": f"cu_v4_mac_s2_n{n}.yaml"})
    inp_s2, exp_s2 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=20 + n, inject_of=True)
    cap_s2, _ = _run_v4_live(
      work / f"n{n}/run",
      rel_s2,
      n=n,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs_by_ctx={0: inp_s2},
      expected_by_ctx={0: exp_s2},
      epoch=2310 + n,
    )
    diag_s2 = cu_multi_check.v4_diagnose_concurrent_mac_capture(
      cap_s2,
      instances=n,
      policies_by_slot=pol_s2,
      slot_by_owner=_slot_by_owner_from_window(cap_s2, {0: "A"}),
      topology="single_2",
      task_limit=2,
    )
    assert diag_s2["integrity_verdict"] == "PASS" and diag_s2["capability_verdict"] == "PASS"
    summary[f"n{n}_single_2"] = diag_s2

  _write_diag_json("at01_single_ctx_n1_to_n4", summary)


# ---------------------------------------------------------------------------
# 3. Live AT-02: N=2 (1+1) & N=3 (2+1 Symmetric + Asymmetric Dual-AM)
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_23_at02_n2_1plus1() -> None:
  work = V4_23_LIVE_ROOT / "at02_n2_1plus1"
  rel, pols = _build_repo_release(work, 2, {"A": "cu_v4_mac_s1_n2.yaml"})
  inp0, exp0 = _make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=31, inject_of=True)
  inp1, exp1 = _make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=37, inject_nx=True)
  assert exp0.vme_flags != exp1.vme_flags and exp0.rvv_flags != exp1.rvv_flags

  cap, _ = _run_v4_live(
    work / "run",
    rel,
    n=2,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=2321,
  )
  diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap,
    instances=2,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap, {0: "A", 1: "B"}),
    topology="1+1",
    task_limit=1,
  )
  assert diag["integrity_verdict"] == "PASS"
  _write_diag_json("at02_n2_1plus1", diag)


@requires_v4_builds
def test_live_v4_23_at02_n3_2plus1_sym_and_asym_dual_am() -> None:
  work = V4_23_LIVE_ROOT / "at02_n3_2plus1"
  out_bundle: dict[str, Any] = {}

  # 1. Symmetric 2+1 (s2 on ctx0 + s1 on ctx1)
  rels_sym, pols_sym = _build_repo_release(
    work / "sym", 3, {"A": "cu_v4_mac_s2_n3.yaml", "B": "cu_v4_mac_s1_n3.yaml"}
  )
  inp0, exp0 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=41, inject_of=True)
  inp1, exp1 = _make_mac_inputs_and_oracle(k_chains=[128], ctx_seed=43, inject_nx=True)
  cap_sym, _ = _run_v4_live(
    work / "sym/run",
    rels_sym,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=2331,
  )
  diag_sym = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_sym,
    instances=3,
    policies_by_slot=pols_sym,
    slot_by_owner=_slot_by_owner_from_window(cap_sym, {0: "A", 1: "B"}),
    topology="2+1",
    task_limit=2,
  )
  assert diag_sym["integrity_verdict"] == "PASS"
  out_bundle["symmetric_2plus1"] = diag_sym

  # 2. Asymmetric Dual-AM 2+1 (s2 on ctx0 + asym_s1 on ctx1: C0 AM0 K=32 short vs C1 AM1 K=96 long)
  rels_asym, pols_asym = _build_repo_release(
    work / "asym", 3, {"A": "cu_v4_mac_s2_n3.yaml", "B": "cu_v4_mac_asym_s1_n3.yaml"}
  )
  inp0a, exp0a = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=47, inject_of=True)
  inp1a, exp1a = _make_mac_inputs_and_oracle(k_chains=[32, 96], ctx_seed=53, inject_nx=True)
  cap_asym, _ = _run_v4_live(
    work / "asym/run",
    rels_asym,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0a, 1: inp1a},
    expected_by_ctx={0: exp0a, 1: exp1a},
    epoch=2332,
  )
  diag_asym = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_asym,
    instances=3,
    policies_by_slot=pols_asym,
    slot_by_owner=_slot_by_owner_from_window(cap_asym, {0: "A", 1: "B"}),
    topology="2+1",
    task_limit=2,
  )
  assert diag_asym["integrity_verdict"] == "PASS"
  assert diag_asym["dual_am_capacity"]["max_live_am_banks"] >= 4
  conts = diag_asym["dual_am_capacity"]["asymmetric_continuations"]
  assert len(conts) == 1 and conts[0]["continued_after_short_chain"] is True
  out_bundle["asymmetric_dual_am_2plus1"] = diag_asym

  _write_diag_json("at02_n3_2plus1", out_bundle)


# ---------------------------------------------------------------------------
# 4. Live AT-02 N=4 (2+2) FOUR_MAC + Slot Swap + 3-Schedule Comparison
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_23_at02_n4_2plus2_four_mac_and_slot_swap() -> None:
  work = V4_23_LIVE_ROOT / "at02_n4_2plus2"
  rel, pols = _build_repo_release(work, 4, {"A": "cu_v4_mac_s2_n4.yaml"})
  inp0, exp0 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=59, inject_of=True)
  inp1, exp1 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=61, inject_nx=True)
  assert exp0.vme_flags != exp1.vme_flags and exp0.rvv_flags != exp1.rvv_flags

  out_bundle: dict[str, Any] = {}
  for tag, slots_ctx, ep in (
    ("burst_preload_default", {0: "A", 1: "B"}, 2341),
    ("burst_preload_slot_swap", {0: "B", 1: "A"}, 2342),
  ):
    cap, _ = _run_v4_live(
      work / tag,
      rel,
      n=4,
      mode="dual",
      pins=[0, 1],
      slots_by_context=slots_ctx,
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=ep,
    )
    diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
      cap,
      instances=4,
      policies_by_slot=pols,
      slot_by_owner=_slot_by_owner_from_window(cap, slots_ctx),
      topology="2+2",
      task_limit=2,
    )
    assert diag["integrity_verdict"] == "PASS"
    out_bundle[tag] = diag

  _write_diag_json("at02_n4_2plus2_burst_preload", out_bundle)


@requires_v4_builds
def test_live_v4_23_at02_n4_paired_vrf_and_kloop_controls() -> None:
  """Plan §7.3(6) 3-schedule comparison: paired Ex2 VRF and Ex3 K-loop streaming prefetch on N=4 2+2."""
  work = V4_23_LIVE_ROOT / "at02_n4_paired_schedules"
  out_bundle: dict[str, Any] = {}

  # 1. Paired VRF interleaved control: Ex2 cu_n4_matmul (16x32x32)
  rel_vrf, pols_vrf = _build_repo_release(work / "vrf", 4, {"A": "cu_n4_matmul.yaml"})
  inp0_v, exp0_v = _make_mac_inputs_and_oracle(k_chains=[32, 32], ctx_seed=67, inject_of=True)
  inp1_v, exp1_v = _make_mac_inputs_and_oracle(k_chains=[32, 32], ctx_seed=71, inject_nx=True)
  cap_vrf, _ = _run_v4_live(
    work / "vrf/run",
    rel_vrf,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0_v, 1: inp1_v},
    expected_by_ctx={0: exp0_v, 1: exp1_v},
    epoch=2351,
  )
  diag_vrf = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_vrf,
    instances=4,
    policies_by_slot=pols_vrf,
    slot_by_owner=_slot_by_owner_from_window(cap_vrf, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  assert diag_vrf["integrity_verdict"] == "PASS"
  out_bundle["vrf_interleaved_ex2"] = diag_vrf

  # 2. Paired streaming K-loop PRELOAD prefetch control: Ex3 cu_n4_matmul_kloop (16x32x256)
  rel_kl, pols_kl = _build_repo_release(work / "kloop", 4, {"A": "cu_n4_matmul_kloop.yaml"})
  inp0_k, exp0_k = _make_mac_inputs_and_oracle(k_chains=[256, 256], ctx_seed=73, inject_of=True)
  inp1_k, exp1_k = _make_mac_inputs_and_oracle(k_chains=[256, 256], ctx_seed=79, inject_nx=True)
  cap_kl, _ = _run_v4_live(
    work / "kloop/run",
    rel_kl,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0_k, 1: inp1_k},
    expected_by_ctx={0: exp0_k, 1: exp1_k},
    epoch=2352,
    max_cycles=600000,
  )
  diag_kl = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_kl,
    instances=4,
    policies_by_slot=pols_kl,
    slot_by_owner=_slot_by_owner_from_window(cap_kl, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  assert diag_kl["integrity_verdict"] == "PASS"
  out_bundle["kloop_streaming_ex3"] = diag_kl

  _write_diag_json("at02_n4_paired_schedules", out_bundle)


# ---------------------------------------------------------------------------
# 5. Live AT-02 N=4 (2+2) Controls: Reverse Submit (MAT-19) & Single-Side delay_read
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_23_at02_n4_reverse_submit_and_single_side_backpressure() -> None:
  work = V4_23_LIVE_ROOT / "at02_n4_controls"
  rel, pols = _build_repo_release(work, 4, {"A": "cu_v4_mac_s2_n4.yaml"})
  inp0, exp0 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=83, inject_of=True)
  inp1, exp1 = _make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=89, inject_nx=True)

  # 1. Forward baseline [0, 1]
  cap_fwd, _ = _run_v4_live(
    work / "fwd",
    rel,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=2361,
  )
  diag_fwd = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_fwd,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_fwd, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  assert diag_fwd["integrity_verdict"] == "PASS"
  fwd_m = _extract_inbound_and_mac_edges(cap_fwd, target_ctx=1, peer_ctx=0)

  # 2. Reverse submit [1, 0] (verifies admission flip + MAT-19 physical grant-mask flip!)
  cap_rev, _ = _run_v4_live(
    work / "rev",
    rel,
    n=4,
    mode="dual",
    pins=[1, 0],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=2362,
  )
  diag_rev = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_rev,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_rev, {0: "A", 1: "B"}),
    topology="2+2",
    task_limit=2,
  )
  assert diag_rev["integrity_verdict"] == "PASS"
  ctrl_rev = cu_multi_check.v4_evaluate_multi_control(
    "reverse_submit", baseline_diag=diag_fwd, control_diag=diag_rev
  )

  # 3. Context-scoped single-side backpressure: external link delay_read on ctx_slot=1 ONLY (BLOCKER-1)!
  # Delay ONLY the final 64 B beat of ctx1 inbound B (l2_offset=8128, byte_length=64) by 3000 cycles:
  # ctx0 finishes ALL inbound A+B (~5342) nearly 1000 cycles before ctx1's final B beat (~6327), so
  # zero shared-MEMORY-link head-of-line stalling hits ctx0 while ctx1 B close shifts +3000!
  cap_bp, _ = _run_v4_live(
    work / "bp_ctx1",
    rel,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=2363,
    inject={
      "kind": "delay_read",
      "ctx_slot": 1,
      "handle": "b",
      "l2_offset": 8128,
      "byte_length": 64,
      "edges": 3000,
    },
  )
  # Calling with injected=False on this capture MUST fail closed (BLOCKER-4)!
  with pytest.raises(
    CaptureError, match="artificial_fixed_delay_or_injected_alignment_used_to_sign_capability"
  ):
    cu_multi_check.v4_diagnose_concurrent_mac_capture(
      cap_bp,
      instances=4,
      policies_by_slot=pols,
      slot_by_owner=_slot_by_owner_from_window(cap_bp, {0: "A", 1: "B"}),
      topology="2+2",
      injected=False,
      task_limit=2,
    )
  diag_bp = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    cap_bp,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_bp, {0: "A", 1: "B"}),
    topology="2+2",
    injected=True,
    task_limit=2,
  )
  assert diag_bp["integrity_verdict"] == "PASS"
  assert diag_bp["injected_run"] is True and diag_bp["capability_verdict"] == "FAIL"
  bp_m = _extract_inbound_and_mac_edges(cap_bp, target_ctx=1, peer_ctx=0)
  ctrl_bp = cu_multi_check.v4_evaluate_multi_control(
    "single_side_backpressure",
    baseline_diag=diag_fwd,
    control_diag=diag_bp,
    baseline_metrics=fwd_m,
    control_metrics={"target_ctx": 1, **bp_m},
    min_shift=150,
  )

  _write_diag_json(
    "at02_n4_controls",
    {
      "reverse_submit": ctrl_rev,
      "reverse_submit_diag": diag_rev,
      "single_side_backpressure": ctrl_bp,
      "single_side_backpressure_diag": diag_bp,
    },
  )
