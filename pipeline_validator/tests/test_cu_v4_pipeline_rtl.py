"""Card V4-22 live N=1..4 RTL acceptance: full-pool 3-block rotating PRELOAD diagnostics
(AT-02b, AT-05, AT-05a, P1-05) and Controls A-H single-stimulus backpressure/delay causality.

Reuses the synchronized V4-16 `v4_n1..4` RTL libraries (`out/coral_nexus/V4-16/attempt-001/builds_sync`,
zero RTL / C-ABI / freeze edits). Records honest measured per-instance edge sets and blocker
attributions under `out/coral_nexus/V4-22/attempt-001/diagnostics/`.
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

from hardware.coral_nexus.verification.checkers import cu_pipeline_check, cu_v4_regrade
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_MAX,
  BF16_ONE,
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  eval_rvv_narrow,
  eval_vme_matmul_fp32,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_progress import _form as _decode_cu_form
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _v4_lib_and_receipt,
  requires_v4_builds,
)

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_V4_16_SYNC_ROOT = (REPO_ROOT / "out/coral_nexus/V4-16/attempt-001/builds_sync").resolve()


def _resolve_v4_22_out_root() -> Path:
  env_diag = os.environ.get("CN_CU_V4_DIAG_OUT_ROOT")
  if env_diag:
    return Path(env_diag) / "v4_22"
  env_build = os.environ.get("CN_CU_V4_BUILD_ROOT")
  if env_build:
    resolved = Path(env_build).resolve()
    if resolved != _V4_16_SYNC_ROOT:
      return resolved.parent / "regress_diag/v4_22"
  return REPO_ROOT / "out/coral_nexus/V4-22/attempt-001"


V4_22_OUT_ROOT = _resolve_v4_22_out_root()
V4_22_LIVE_ROOT = V4_22_OUT_ROOT / "pytest_live"
V4_22_DIAG_ROOT = V4_22_OUT_ROOT / "diagnostics"

_BF16_2M8 = 0x3B80  # 2^-8: 1.0 + 2^-8 exact RNE tie -> 1.0 + FLAG_NX
_CHAIN_END_MASK = 0xFFF07FFF
_CHAIN_END_MATCH = 0x7D905073


# ---------------------------------------------------------------------------
# 1. Pure-Integer Independent Oracle & Asymmetric Disjoint-Flag Inputs
# ---------------------------------------------------------------------------


def _make_block_ab(
  block_idx: int, *, ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> tuple[bytes, bytes]:
  """Pure-integer K-major 32x16 BF16 pair (1024 B each) with pairwise-distinct asymmetric values."""
  a_lanes = [0] * (32 * 16)
  b_lanes = [0] * (32 * 16)
  for k in range(32):
    for rc in range(16):
      # Keep values exact quarter-integers in {+-0.5, +-1.0} so normal blocks have zero stray NX/OF.
      va = 2 if ((k * 3 + rc * 5 + block_idx * 7 + ctx_seed * 11) % 3 == 0) else -2
      vb = 4 if ((k * 5 + rc * 3 + block_idx * 13 + ctx_seed * 17) % 4 == 0) else -2
      # Break symmetry across rows/cols and blocks.
      if (k + rc + block_idx) % 5 == 0:
        va = 0
      a_lanes[k * 16 + rc] = bf16_from_int_quarter(va)
      b_lanes[k * 16 + rc] = bf16_from_int_quarter(vb)
  if inject_of:
    # Isolated OVF-MUL-01 at (m=0, n=0) on k=0 while clearing other k terms on (m=0, n=0).
    for k in range(32):
      a_lanes[k * 16 + 0] = 0
      b_lanes[k * 16 + 0] = 0
    a_lanes[0] = BF16_MAX
    b_lanes[0] = BF16_MAX
  if inject_nx:
    # Isolated RNE narrowing inexact at (m=1, n=1): 1.0*1.0 + 2^-8*1.0 = 1.0 + 2^-8 -> FLAG_NX.
    for k in range(32):
      a_lanes[k * 16 + 1] = 0
      b_lanes[k * 16 + 1] = 0
    a_lanes[0 * 16 + 1] = BF16_ONE
    b_lanes[0 * 16 + 1] = BF16_ONE
    a_lanes[1 * 16 + 1] = _BF16_2M8
    b_lanes[1 * 16 + 1] = BF16_ONE
  return bf16_pack(a_lanes), bf16_pack(b_lanes)


def _make_pipe3_inputs_and_oracle(
  blocks: int, *, ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> tuple[dict[str, bytes], CuExpected]:
  """Build A/B inputs for `blocks` (3 or 6) and evaluate pure-integer independent bitwise oracle."""
  a_parts: list[bytes] = []
  b_parts: list[bytes] = []
  y_parts: list[bytes] = []
  ledger = OracleLedger()
  tk_sched = (2,) * 16
  for bi in range(blocks):
    ab, bb = _make_block_ab(
      bi, ctx_seed=ctx_seed, inject_of=(inject_of and bi == 0), inject_nx=(inject_nx and bi == 0)
    )
    a_parts.append(ab)
    b_parts.append(bb)
    acc = eval_vme_matmul_fp32(
      ab, bb, m=16, n=16, k=32, a_stride=32, b_stride=32, tk_schedule=tk_sched, ledger=ledger
    )
    row_bytes = bytearray()
    for row in acc:
      row_bytes.extend(bf16_pack(eval_rvv_narrow(row, ledger)))
    y_parts.append(bytes(row_bytes))
  assert len(set(y_parts)) == blocks, "expected pairwise-distinct block outputs"
  if inject_of:
    assert ledger.vme_flags & FLAG_OF
  if inject_nx:
    assert ledger.rvv_flags & FLAG_NX
  return (
    {"A": b"".join(a_parts), "B": b"".join(b_parts)},
    CuExpected(outputs={"Y": b"".join(y_parts)}, vme_flags=ledger.vme_flags, rvv_flags=ledger.rvv_flags),
  )


# ---------------------------------------------------------------------------
# 2. Release Builder & Paired V4 Capture Helpers
# ---------------------------------------------------------------------------


def _build_repo_release(
  work: Path, n: int, slot_bindings: Mapping[str, str | dict[str, Any]]
) -> tuple[Path | dict[str, Path], dict[str, dict[str, Any]]]:
  """Build a single or heterogeneous dual-slot V4 release from repo bindings."""
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  cfg_doc = yaml.safe_load(cfg_path.read_bytes())
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  policies_by_slot: dict[str, dict[str, Any]] = {}
  built_slots: dict[str, Path] = {}
  for slot, spec in slot_bindings.items():
    doc = (
      yaml.safe_load((H / "kernels/bindings" / spec).read_bytes())
      if isinstance(spec, str)
      else copy.deepcopy(spec)
    )
    policies_by_slot[slot] = doc["manifest_kernel"]["setup_policy"]
    s_dir = work / f"release_{slot}"
    cu_kernel_build.build(doc, cfg_doc, s_dir)
    built_slots[slot] = s_dir
  if "B" not in built_slots:
    policies_by_slot["B"] = policies_by_slot["A"]
    return built_slots["A"], policies_by_slot
  return {"A": built_slots["A"], "B": built_slots["B"]}, policies_by_slot


def _write_diag_json(name: str, payload: Mapping[str, Any]) -> Path:
  V4_22_DIAG_ROOT.mkdir(parents=True, exist_ok=True)
  p = V4_22_DIAG_ROOT / f"{name}.json"
  p.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return p


def _slot_by_owner_from_window(
  cap_dir: Path, slots_by_context: Mapping[int, str]
) -> dict[tuple[int, int], str]:
  win = json.loads((cap_dir / "passive/window.json").read_text(encoding="utf-8"))
  out: dict[tuple[int, int], str] = {}
  for adm in win["admissions"]:
    ow = adm["owner"]
    ctx = int(ow["ctx_slot"])
    gen = int(ow["ctx_generation"])
    out[(ctx, gen)] = slots_by_context[ctx]
  return out


def _release_field(rel_spec: Path | Mapping[str, Path]) -> str | dict[str, str]:
  if isinstance(rel_spec, Path):
    return rel_spec.relative_to(REPO_ROOT).as_posix()
  return {k: v.relative_to(REPO_ROOT).as_posix() for k, v in rel_spec.items()}


def _run_v4_uninjected(
  work: Path,
  rel_dir: Path | Mapping[str, Path],
  *,
  n: int,
  mode: str,
  slots_by_context: Mapping[int, str],
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
  expected_by_ctx: Mapping[int, CuExpected],
  epoch: int = 1,
  max_cycles: int = 240000,
  lib_receipt: tuple[Path, str] | None = None,
) -> tuple[Path, V4Launch, dict[str, Any]]:
  lib_path, receipt_sha = _v4_lib_and_receipt(n) if lib_receipt is None else lib_receipt
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  cap_dir = work / "capture"
  if cap_dir.exists():
    shutil.rmtree(cap_dir)
  pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]
  in_dir = work / "inputs"
  in_dir.mkdir(parents=True, exist_ok=True)
  inputs_spec: dict[str, dict[str, str]] = {}
  for c in pins:
    prefix = "" if c == 0 else f"ctx{c}_"
    for name, payload in inputs_by_ctx[c].items():
      flat = f"{prefix}{name}"
      p = in_dir / f"{flat}.bin"
      p.write_bytes(payload)
      inputs_spec[flat] = {
        "path": p.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(payload).hexdigest(),
      }
  scen: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": _release_field(rel_dir),
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": {int(c): slots_by_context[c] for c in pins},
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(n, include_rvv=False),
    "oracle_profile": None,
    "witness": None,
  }
  scen_path = work / "scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  rc = native_cu.run_v4_scenario(scen, scen_path, cfg_path, lib_path, 1, cap_dir)
  assert rc == 1, f"oracle-free run_v4_scenario must return EXIT_FAIL=1, got {rc}"
  launch = prepare_v4_launch(scen, scen_path, cfg_path, lib_path, mask=1)
  rep = cu_v4_regrade.regrade_v4_directory(
    scen_path, cfg_path, lib_path, cap_dir, oracle=lambda _inp: {c: expected_by_ctx[c] for c in pins}
  )
  assert rep["verdict"] == "PASS", f"regrade_v4_directory failed: {rep}"
  return cap_dir, launch, rep


def _run_v4_pair_injected(
  work: Path,
  rel_dir: Path | Mapping[str, Path],
  *,
  n: int,
  mode: str,
  slots_by_context: Mapping[int, str],
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
  expected_by_ctx: Mapping[int, CuExpected],
  epoch: int,
  inject: Mapping[str, Any] | None = None,
  max_cycles: int = 240000,
  lib_receipt: tuple[Path, str] | None = None,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
  lib_path, receipt_sha = _v4_lib_and_receipt(n) if lib_receipt is None else lib_receipt
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]
  in_dir = work / "inputs"
  in_dir.mkdir(parents=True, exist_ok=True)
  inputs_spec: dict[str, dict[str, str]] = {}
  for c in pins:
    prefix = "" if c == 0 else f"ctx{c}_"
    for name, payload in inputs_by_ctx[c].items():
      flat = f"{prefix}{name}"
      p = in_dir / f"{flat}.bin"
      p.write_bytes(payload)
      inputs_spec[flat] = {
        "path": p.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(payload).hexdigest(),
      }
  scen: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": _release_field(rel_dir),
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": {int(c): slots_by_context[c] for c in pins},
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(n, include_rvv=False),
    "oracle_profile": None,
    "witness": None,
  }
  scen_path = work / "scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  launch = prepare_v4_launch(scen, scen_path, cfg_path, lib_path, mask=1)
  out_dir = work / "run_out"
  if out_dir.exists():
    shutil.rmtree(out_dir)
  inj = dict(inject) if inject else {}
  baseline = native_cu._run(
    launch.program,
    launch.library,
    launch.identity,
    launch.inputs,
    launch.plan.max_cycles,
    inj,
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
    inj,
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
  has_link_delay = bool(inj.get("kind") in ("delay_read", "delay_write"))
  if has_link_delay:
    # V4-14 baseline purity invariant: regrade_v4_pair MUST refuse perturbed link-delay runs.
    with pytest.raises(cu_v4_regrade.CaptureError, match="perturbed"):
      cu_v4_regrade.regrade_v4_pair(
        launch, out_dir, oracle=lambda _inp: {c: expected_by_ctx[c] for c in pins}
      )
    win = json.loads((out_dir / "passive/window.json").read_text(encoding="utf-8"))
    svc = json.loads((out_dir / "passive/services.json").read_text(encoding="utf-8"))
    assert svc.get("faults") == [] and svc.get("residual_pending") == [] and svc.get("unclosed") == []
    assert svc.get("delays") and int(svc.get("withheld", 0)) >= int(inj.get("edges", 0))
    outputs_by_ctx: dict[int, dict[str, str]] = {}
    for k, v in win["outputs"].items():
      if k.startswith("ctx") and "_" in k:
        c_idx = int(k.split("_", 1)[0][3:])
        b_name = k.split("_", 1)[1]
      else:
        c_idx, b_name = pins[0], k
      outputs_by_ctx.setdefault(c_idx, {})[b_name] = v
    for c_idx in pins:
      exp = expected_by_ctx[c_idx]
      for b_name, exp_bytes in exp.outputs.items():
        assert outputs_by_ctx[c_idx][b_name] == hashlib.sha256(exp_bytes).hexdigest()
    flags_by_ctx = {int(f["ctx_slot"]): f for f in win["flags"]}
    for c_idx in pins:
      exp = expected_by_ctx[c_idx]
      assert int(flags_by_ctx[c_idx]["vme"]) == exp.vme_flags
      assert int(flags_by_ctx[c_idx]["rvv"]) == exp.rvv_flags
    rep: dict[str, Any] = {"verdict": "PASS", "perturbed_graded": True}
  else:
    rep = cu_v4_regrade.regrade_v4_pair(
      launch, out_dir, oracle=lambda _inp: {c: expected_by_ctx[c] for c in pins}
    )
    assert rep["verdict"] == "PASS", f"regrade_v4_pair failed: {rep}"
  return out_dir, rep, actual


# ---------------------------------------------------------------------------
# 3. Probe Milestone Extractor for Controls A-H
# ---------------------------------------------------------------------------


def _extract_control_milestones(
  cap_dir: Path,
  *,
  n: int,
  ctx_slot: int,
  y0_foff: int,
  c0_ev: int,
  c1_ev: int,
  a2_l2_off: int = 2048,
  c2_chain: int = 2,
  c2_ev: int | None = None,
) -> dict[str, Any]:
  """Extract exact op_seqs and DUT edge milestones for one context from passive probes."""
  passive = cap_dir / "passive"
  probe = passive / "probe"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  adm = next(a for a in win["admissions"] if int(a["owner"]["ctx_slot"]) == ctx_slot)
  own = (ctx_slot, int(adm["owner"]["ctx_generation"]))
  out_ready_map = cu_pipeline_check._v4_extract_output_ready_edges(passive, {own})

  # 1. uce_issue: op_seqs & END retire edges
  c0_end: int | None = None
  c1_end: int | None = None
  c0_mac_seqs: list[int] = []
  c0_drain_seqs: list[int] = []
  vse_before_c0_end: list[int] = []
  for ln in (probe / "uce_issue.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if int(row["owner"]["ctx_slot"]) != ctx_slot or row.get("stage") != "retire":
      continue
    insn = int(str(row["insn_word"]), 16)
    op_seq = int(row["op_seq"])
    edge = int(row["edge"])
    form = _decode_cu_form(insn, False)
    if (insn & _CHAIN_END_MASK) == _CHAIN_END_MATCH:
      cid = (insn >> 15) & 0x1F
      if cid == 0 and c0_end is None:
        c0_end = edge
      elif cid == 1 and c1_end is None:
        c1_end = edge
    elif form == "vtfmm.alt.tvv":
      if len(c0_mac_seqs) < 16:
        c0_mac_seqs.append(op_seq)
    elif form == "vtmv.v.t":
      if len(c0_drain_seqs) < 16:
        c0_drain_seqs.append(op_seq)
    elif form == "vse16.v" and c0_end is None:
      vse_before_c0_end.append(op_seq)

  # 2. mfe_w6: A0/A2/Y0/last_Y txns, submits, closes, acks, wait_releases
  a0_txn: int | None = None
  a2_txn: int | None = None
  a2_submit: int | None = None
  a2_local_close: int | None = None
  in_moves_by_key: dict[tuple[int, int], dict[str, Any]] = {}
  out_moves: list[dict[str, Any]] = []
  out_by_txn: dict[int, dict[str, Any]] = {}
  alloc_by_txn: dict[int, int] = {}
  wait_by_packed: dict[int, int] = {}
  wait_by_ev: dict[int, list[int]] = {}
  for ln in (probe / "mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    ek = row["event_kind"]
    edge = int(row["edge"])
    tid = int(str(row["txn_id"]), 16)
    if ek == "submit" and row["direction"] == "inbound":
      l2o = int(row["l2_offset"])
      fo = int(row["frame_offset"])
      rec: dict[str, Any] = {
        "txn": tid,
        "submit": edge,
        "l2_offset": l2o,
        "frame_offset": fo,
        "local_close": None,
      }
      in_moves_by_key[(l2o, fo)] = rec
      if l2o == 0 and fo == 0 and a0_txn is None:
        a0_txn = tid
      if l2o == a2_l2_off and a2_txn is None:
        a2_txn = tid
        a2_submit = edge
    elif ek == "submit" and row["direction"] == "outbound":
      orec: dict[str, Any] = {
        "txn": tid,
        "submit": edge,
        "l2_offset": int(row["l2_offset"]),
        "frame_offset": int(row["frame_offset"]),
        "term_id": int(str(row["terminal_id"]), 16),
        "local_close": None,
        "remote_ack": None,
        "wait_release": None,
      }
      out_moves.append(orec)
      out_by_txn[tid] = orec
    elif ek == "terminal_alloc":
      alloc_by_txn[tid] = int(str(row["terminal_id"]), 16)
    elif ek == "local_close":
      if row["direction"] == "inbound":
        for rec in in_moves_by_key.values():
          if rec["txn"] == tid:
            rec["local_close"] = edge
        if tid == a2_txn:
          a2_local_close = edge
      elif tid in out_by_txn:
        out_by_txn[tid]["local_close"] = edge
    elif ek == "remote_write_ack" and row["direction"] == "outbound" and int(row.get("remote_ack", 0)) == 1:
      if tid in out_by_txn:
        out_by_txn[tid]["remote_ack"] = edge
    elif ek == "wait_release" and int(row.get("w6_state", 0)) == 1 and row.get("wait_event") is not None:
      wev = int(str(row["wait_event"]), 16)
      wait_by_packed.setdefault(wev, edge)
      ev_slot = (wev >> 32) & 0xFFFFFFFF
      wait_by_ev.setdefault(ev_slot, []).append(edge)

  for orec in out_moves:
    o_txn = int(orec["txn"])
    o_tid = int(orec["term_id"])
    key = alloc_by_txn.get(o_txn, o_tid)
    orec["wait_release"] = wait_by_packed.get(key) or wait_by_packed.get(o_tid)
  y0_mv = next((m for m in out_moves if m["l2_offset"] == 0), None)
  last_y_mv = out_moves[-1] if out_moves else None

  # 3. w4_payload: A0 last_reader_close & op_seq (= req_id >> 8), Y0 last visible store, Y2 first store
  a0_lrc: int | None = None
  a0_last_vle_op_seq: int | None = None
  y0_last_vis: int | None = None
  y0_last_vse_op_seq: int | None = None
  y2_first_store: int | None = None
  y0_sub = y0_mv["submit"] if y0_mv else 10**9
  for ln in (probe / "w4_payload.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if int(row["owner"]["ctx_slot"]) != ctx_slot or row.get("path_kind") != "vec_rsp":
      continue
    edge = int(row["edge"])
    addr = int(row["addr"])
    foff = addr - 0x10000 if addr >= 0x10000 else addr
    if row.get("producer_kind") == "external_move" and a0_txn is not None:
      mtxn = int(str(row["move_txn"]), 16)
      if mtxn == a0_txn and int(row.get("last_reader_close", 0)) == 1:
        a0_lrc = edge
        a0_last_vle_op_seq = int(str(row["req_id"]), 16) >> 8
    elif int(row.get("visible", 0)) == 1 and y0_foff <= foff < y0_foff + 512:
      if edge < y0_sub:
        y0_last_vis = edge
        y0_last_vse_op_seq = int(str(row["req_id"]), 16) >> 8
      elif edge > y0_sub and y2_first_store is None:
        y2_first_store = edge

  # 4. edges.jsonl: A2 first_frame_write, C0 operand release, C2 chain_open
  a2_ffw: int | None = None
  c0_op_rel: int | None = None
  c2_open: int | None = None
  target_c2_ev = c2_ev if c2_ev is not None else (9 if n == 1 else 3)
  for ln in (passive / "edges.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    edge = int(row["edge"])
    for tr in row.get("transport") or ():
      if (
        tr.get("stage") == "frame_write"
        and int(tr.get("ctx_slot", -1)) == ctx_slot
        and a2_txn is not None
        and int(tr.get("move_key", -1)) == a2_txn
        and a2_ffw is None
      ):
        a2_ffw = edge
    for fld in ("entries", "transport"):
      for ent in row.get(fld) or ():
        if ent.get("stage") == "chain_open" and isinstance(ent.get("owner"), dict):
          if int(ent["owner"]["ctx_slot"]) == ctx_slot:
            if ent.get("logical_chain") == c2_chain and c2_open is None:
              c2_open = edge
            elif ent.get("logical_slot") == target_c2_ev and c2_open is None:
              c2_open = edge
    for op in row.get("operand") or ():
      if (
        op.get("stage") == "release"
        and int(op.get("ctx_slot", -1)) == ctx_slot
        and int(op.get("block", -1)) == 0
      ):
        c0_op_rel = edge

  # 5. stall_and_am: C2 first L, C0 drain duration, and N=1 fallback for C0 operand release
  c2_first_l: int | None = None
  c0_drain_edges: list[int] = []
  c0_last_mac_edge: int | None = None
  for ln in (probe / "stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if not isinstance(row.get("owner"), dict) or int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    edge = int(row["edge"])
    sdk = row.get("source_delivery_kind")
    if sdk == "preload_l_write" and row.get("chain") == 2 and c2_first_l is None:
      c2_first_l = edge
    elif sdk == "preload_mac" and row.get("chain") == 0:
      c0_last_mac_edge = edge
    elif sdk == "am_drain" and (
      row.get("chain") == 0 or (n > 1 and row.get("bank") == 0 and (c0_end is None or edge <= c0_end))
    ):
      c0_drain_edges.append(edge)
  if c0_op_rel is None:
    c0_op_rel = c0_last_mac_edge

  if c2_open is None:
    for ln in (passive / "edges.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
      row = json.loads(ln)
      edge = int(row["edge"])
      for ent in row.get("entries") or ():
        if ent.get("stage") == "chain_open" and isinstance(ent.get("owner"), dict):
          if int(ent["owner"]["ctx_slot"]) == ctx_slot and ent.get("logical_slot") == target_c2_ev:
            c2_open = edge
            break
      if c2_open is not None:
        break

  return {
    "a0_txn": a0_txn,
    "a0_last_reader_close": a0_lrc,
    "a0_last_vle_op_seq": a0_last_vle_op_seq,
    "a2_txn": a2_txn,
    "a2_submit": a2_submit,
    "a2_first_frame_write": a2_ffw,
    "a2_local_close": a2_local_close,
    "in_moves_by_key": in_moves_by_key,
    "c0_last_mac_op_seq": c0_mac_seqs[-1] if c0_mac_seqs else None,
    "c0_last_drain_op_seq": c0_drain_seqs[-1] if c0_drain_seqs else None,
    "c0_last_vse_op_seq": (
      y0_last_vse_op_seq
      if y0_last_vse_op_seq is not None
      else (vse_before_c0_end[-1] if vse_before_c0_end else None)
    ),
    "c0_operand_release": c0_op_rel,
    "c2_first_l": c2_first_l,
    "c0_drain_duration": (c0_drain_edges[-1] - c0_drain_edges[0] + 1) if c0_drain_edges else 0,
    "c0_end_retire": c0_end,
    "c1_end_retire": c1_end,
    "c0_wait_release": wait_by_ev.get(c0_ev, [None])[0],
    "c1_wait_release": wait_by_ev.get(c1_ev, [None])[0],
    "c2_chain_open": c2_open,
    "y0_last_visible_store": y0_last_vis,
    "y0_submit": y0_mv["submit"] if y0_mv else None,
    "y0_remote_ack": y0_mv["remote_ack"] if y0_mv else None,
    "y0_wait_release": y0_mv["wait_release"] if y0_mv else None,
    "y2_first_store": y2_first_store,
    "last_y_l2_offset": last_y_mv["l2_offset"] if last_y_mv else None,
    "last_y_remote_ack": last_y_mv["remote_ack"] if last_y_mv else None,
    "last_y_wait_release": last_y_mv["wait_release"] if last_y_mv else None,
    "output_ready": out_ready_map.get(own),
  }


def _find_held_drain_instance(cap_dir: Path) -> tuple[int, int, int, int] | None:
  """Find the instance with longest C0/C3 AM0 drain under MULTI one-shot drain_selected_q."""
  probe = cap_dir / "passive/probe"
  c0_end_by_ctx: dict[int, int] = {}
  for ln in (probe / "uce_issue.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if row.get("stage") != "retire" or not row.get("insn_word"):
      continue
    insn = int(str(row["insn_word"]), 16)
    if (insn & _CHAIN_END_MASK) == _CHAIN_END_MATCH and ((insn >> 15) & 0x1F) == 0:
      ctx = int(row["owner"]["ctx_slot"])
      c0_end_by_ctx.setdefault(ctx, int(row["edge"]))
  by_key: dict[tuple[int, int], list[int]] = {}
  for ln in (probe / "stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]:
    row = json.loads(ln)
    if (
      row.get("source_delivery_kind") == "am_drain"
      and row.get("bank") == 0
      and isinstance(row.get("owner"), dict)
    ):
      ctx = int(row["owner"]["ctx_slot"])
      edge = int(row["edge"])
      if ctx in c0_end_by_ctx and edge > c0_end_by_ctx[ctx]:
        continue
      key = (ctx, int(row["instance"]))
      by_key.setdefault(key, []).append(edge)
  best: tuple[int, int, int, int] | None = None
  for (ctx, inst), edges in by_key.items():
    dur = edges[-1] - edges[0] + 1
    if best is None or dur > best[3]:
      best = (ctx, inst, len(edges), dur)
  return best


# ---------------------------------------------------------------------------
# 4. Uninjected Full-Pool Live RTL Runs: N=1, N=2 (1+1), N=3 (2+1), N=4 (2+2)
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_22_n1_full_pool_and_slot_b_swap() -> None:
  work = V4_22_LIVE_ROOT / "n1_full_pool"
  rel_dir, pols = _build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
  inp0, exp0 = _make_pipe3_inputs_and_oracle(3, ctx_seed=11, inject_of=True)

  results: dict[str, Any] = {}
  for slot in ("A", "B"):
    cap_dir, _launch, _rep = _run_v4_uninjected(
      work / f"slot_{slot}",
      rel_dir,
      n=1,
      mode="ctx0",
      slots_by_context={0: slot},
      inputs_by_ctx={0: inp0},
      expected_by_ctx={0: exp0},
      epoch=101 if slot == "A" else 102,
    )
    diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
      cap_dir,
      instances=1,
      policies_by_slot=pols,
      slot_by_owner=_slot_by_owner_from_window(cap_dir, {0: slot}),
      pool_layout="1",
    )
    assert diag["integrity_verdict"] == "PASS"
    assert diag["shared_full_pool_grant_window"], "N=1 must have non-empty grant window"
    results[f"slot_{slot}"] = diag
  _write_diag_json("n1_full_pool", results)


@requires_v4_builds
def test_live_v4_22_n2_1plus1_full_pool_and_inverted_101() -> None:
  work = V4_22_LIVE_ROOT / "n2_1plus1_full_pool"
  rel_dir, pols = _build_repo_release(work, 2, {"A": "cu_v4_pipe3_s1_n2.yaml"})
  inp0, exp0 = _make_pipe3_inputs_and_oracle(3, ctx_seed=21, inject_of=True)
  inp1, exp1 = _make_pipe3_inputs_and_oracle(3, ctx_seed=29, inject_nx=True)
  assert exp0.vme_flags != exp1.vme_flags and exp0.rvv_flags != exp1.rvv_flags

  cap_dir, _launch, _rep = _run_v4_uninjected(
    work / "rot_010",
    rel_dir,
    n=2,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=201,
  )
  diag_010 = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=2,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="1+1",
  )
  assert diag_010["integrity_verdict"] == "PASS"

  # Inverted first_groups = (1, 0, 1) live control on N=2.
  inv_doc = copy.deepcopy(yaml.safe_load((H / "kernels/bindings/cu_v4_pipe3_s1_n2.yaml").read_bytes()))
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 0
  inv_doc["manifest_kernel"]["setup_policy"]["chains"][2]["first_group"] = 1
  rel_inv, pols_inv = _build_repo_release(work / "inv_build", 2, {"A": inv_doc})
  cap_inv, _l2, _r2 = _run_v4_uninjected(
    work / "rot_101",
    rel_inv,
    n=2,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=202,
  )
  diag_101 = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_inv,
    instances=2,
    policies_by_slot=pols_inv,
    slot_by_owner=_slot_by_owner_from_window(cap_inv, {0: "A", 1: "B"}),
    pool_layout="1+1_inv101",
  )
  assert diag_101["integrity_verdict"] == "PASS"
  _write_diag_json("n2_1plus1_full_pool", {"rot_010": diag_010, "rot_101": diag_101})


@requires_v4_builds
def test_live_v4_22_n3_2plus1_heterogeneous_full_pool() -> None:
  work = V4_22_LIVE_ROOT / "n3_2plus1_full_pool"
  rel_dir, pols = _build_repo_release(
    work, 3, {"A": "cu_v4_pipe3_s2_n3.yaml", "B": "cu_v4_pipe3_s1_n3.yaml"}
  )
  inp0, exp0 = _make_pipe3_inputs_and_oracle(6, ctx_seed=31, inject_of=True)
  inp1, exp1 = _make_pipe3_inputs_and_oracle(3, ctx_seed=37, inject_nx=True)
  assert exp0.vme_flags != exp1.vme_flags and exp0.rvv_flags != exp1.rvv_flags

  cap_dir, _launch, _rep = _run_v4_uninjected(
    work / "run",
    rel_dir,
    n=3,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=301,
  )
  diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=3,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="2+1",
  )
  assert diag["integrity_verdict"] == "PASS"
  _write_diag_json("n3_2plus1_full_pool", diag)


@requires_v4_builds
def test_live_v4_22_n4_2plus2_full_pool() -> None:
  work = V4_22_LIVE_ROOT / "n4_2plus2_full_pool"
  rel_dir, pols = _build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
  inp0, exp0 = _make_pipe3_inputs_and_oracle(6, ctx_seed=41, inject_of=True)
  inp1, exp1 = _make_pipe3_inputs_and_oracle(6, ctx_seed=47, inject_nx=True)
  assert exp0.vme_flags != exp1.vme_flags and exp0.rvv_flags != exp1.rvv_flags

  cap_dir, _launch, _rep = _run_v4_uninjected(
    work / "run",
    rel_dir,
    n=4,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=401,
  )
  diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cap_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cap_dir, {0: "A", 1: "B"}),
    pool_layout="2+2",
  )
  assert diag["integrity_verdict"] == "PASS"
  _write_diag_json("n4_2plus2_full_pool", diag)


# ---------------------------------------------------------------------------
# 5. Live Controls A-D (Internal Single-Stimulus Backpressure: hold_read/consume/write)
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_live_v4_22_controls_a_b_c_d(n: int) -> None:
  work = V4_22_LIVE_ROOT / f"controls_abcd_n{n}"
  if n == 1:
    rel_dir, pols = _build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
    mode, slots_ctx = "ctx0", {0: "A"}
    inp0, exp0 = _make_pipe3_inputs_and_oracle(3, ctx_seed=51, inject_of=True)
    inps, exps = {0: inp0}, {0: exp0}
    y0_foff, c0_ev, c1_ev = 6144, 3, 6
  else:
    rel_dir, pols = _build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    mode, slots_ctx = "dual", {0: "A", 1: "B"}
    inp0, exp0 = _make_pipe3_inputs_and_oracle(6, ctx_seed=53, inject_of=True)
    inp1, exp1 = _make_pipe3_inputs_and_oracle(6, ctx_seed=59, inject_nx=True)
    inps, exps = {0: inp0, 1: inp1}, {0: exp0, 1: exp1}
    y0_foff, c0_ev, c1_ev = 12288, 1, 2

  base_dir, _rep, _act = _run_v4_pair_injected(
    work / "base",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=500 + n * 10,
  )
  base_m = _extract_control_milestones(base_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  assert base_m["a0_last_vle_op_seq"] is not None
  assert base_m["c0_last_mac_op_seq"] is not None
  assert base_m["c0_last_drain_op_seq"] is not None
  assert base_m["c0_last_vse_op_seq"] is not None
  results: dict[str, Any] = {}

  # Control A: hold_read on A0's last vle16.v (250 cyc) -> WAR delays A2 first_frame_write.
  ca_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_a",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=501 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_read",
      "action": 0,
      "operand": base_m["a0_last_vle_op_seq"],
      "hold": 250,
    },
  )
  ca_m = _extract_control_milestones(ca_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_a"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_read_a0", baseline_metrics=base_m, delayed_metrics=ca_m, min_shift=150
  )

  # Control B: hold_consume on C0's last MAC past baseline (c2_first_l - c0_rel) slack ->
  # proves hardware demonstrably stalls early C2 L until AFTER C0 operand release (CONCERN-3)!
  ctrl_b_hold = max(250, (int(base_m["c2_first_l"]) - int(base_m["c0_operand_release"])) + 300)
  cb_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_b",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=502 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_consume",
      "action": 0,
      "operand": base_m["c0_last_mac_op_seq"],
      "hold": ctrl_b_hold,
    },
  )
  cb_m = _extract_control_milestones(cb_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_b"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_consume_c0_mac", baseline_metrics=base_m, delayed_metrics=cb_m, min_shift=150
  )
  results["control_b"]["hold_cycles"] = ctrl_b_hold

  # Control C: hold_consume on C0's last drain (350 cyc) -> C1 progresses while C2 waits for AM0 release.
  cc_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_c",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=503 + n * 10,
    inject={"kind": "hold_drain", "action": 0, "operand": base_m["c0_last_drain_op_seq"], "hold": 350},
  )
  cc_diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    cc_dir,
    instances=n,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(cc_dir, slots_ctx),
    pool_layout="1" if n == 1 else "2+2",
  )
  assert cc_diag["integrity_verdict"] == "PASS"
  if n == 1:
    held_ctx, held_inst, held_lslot = 0, 0, 0
    cc_m = _extract_control_milestones(cc_dir, n=1, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
    b_dur = base_m["c0_drain_duration"]
    d_dur = cc_m["c0_drain_duration"]
  else:
    # MULTI drain_selected_q is one-shot first-match: dynamically attribute winning (owner, instance, slot)!
    held = _find_held_drain_instance(cc_dir)
    assert held is not None, "could not locate held drain instance on N=4"
    held_ctx, held_inst, _cnt, d_dur = held
    base_held = _find_held_drain_instance(base_dir)
    assert base_held is not None
    b_dur = base_held[3]
    held_lslot = int(cc_diag["per_instance_triple_lmd"]["by_instance"][str(held_inst)]["logical_slot"])
    cc_m = _extract_control_milestones(
      cc_dir,
      n=4,
      ctx_slot=held_ctx,
      y0_foff=y0_foff,
      c0_ev=4 if held_lslot == 1 else 1,
      c1_ev=5 if held_lslot == 1 else 2,
      c2_chain=5 if held_lslot == 1 else 2,
      c2_ev=6 if held_lslot == 1 else 3,
    )
  md_cnt = len(cc_diag["per_instance_md"]["by_instance"][str(held_inst)]["md_edges"])
  results["control_c"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_consume_c0_drain",
    baseline_metrics={"c0_drain_duration": b_dur},
    delayed_metrics={
      "c0_drain_duration": d_dur,
      "md_edges_count": md_cnt,
      "c0_wait_release": cc_m["c0_wait_release"],
      "c2_chain_open": cc_m["c2_chain_open"],
    },
    min_shift=150,
  )
  results["control_c"]["held_ctx"] = held_ctx
  results["control_c"]["held_instance"] = held_inst
  results["control_c"]["held_logical_slot"] = held_lslot

  # Control D: hold_write on Y0's final vse16.v (250 cyc) -> C0 END & AM0 release wait!
  cd_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_d",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=504 + n * 10,
    inject={
      "kind": "overlap",
      "stimulus": "hold_write",
      "action": 0,
      "operand": base_m["c0_last_vse_op_seq"],
      "hold": 250,
    },
  )
  cd_m = _extract_control_milestones(cd_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_d"] = cu_pipeline_check.v4_evaluate_delay_control(
    "hold_write_y0", baseline_metrics=base_m, delayed_metrics=cd_m, min_shift=150
  )
  _write_diag_json(f"controls_abcd_n{n}", results)


# ---------------------------------------------------------------------------
# 6. Live Controls E-F (External Link delay_write on Y0 & final Y)
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_live_v4_22_controls_e_f(n: int) -> None:
  work = V4_22_LIVE_ROOT / f"controls_ef_n{n}"
  if n == 1:
    rel_dir, _pols = _build_repo_release(work, 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
    mode, slots_ctx = "ctx0", {0: "A"}
    inp0, exp0 = _make_pipe3_inputs_and_oracle(3, ctx_seed=61, inject_of=True)
    inps, exps = {0: inp0}, {0: exp0}
    y0_foff, c0_ev, c1_ev, last_y_off = 6144, 3, 6, 1024
  else:
    rel_dir, _pols = _build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    mode, slots_ctx = "dual", {0: "A", 1: "B"}
    inp0, exp0 = _make_pipe3_inputs_and_oracle(6, ctx_seed=67, inject_of=True)
    inp1, exp1 = _make_pipe3_inputs_and_oracle(6, ctx_seed=71, inject_nx=True)
    inps, exps = {0: inp0, 1: inp1}, {0: exp0, 1: exp1}
    y0_foff, c0_ev, c1_ev, last_y_off = 12288, 1, 2, 2560

  base_dir, _, _ = _run_v4_pair_injected(
    work / "base",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=600 + n * 10,
  )
  base_m = _extract_control_milestones(base_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results: dict[str, Any] = {}

  # Control E: delay_write 500 cyc on Y0 (l2_offset=0, 512 B) -> C1 END & WAIT finish BEFORE Y0 ack,
  # while Y2 reuse waits until AFTER Y0 ack & wait_release!
  ce_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_e",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=601 + n * 10,
    inject={
      "kind": "delay_write",
      "ctx_slot": 0,
      "handle": "y",
      "l2_offset": 0,
      "byte_length": 512,
      "edges": 500,
    },
  )
  ce_m = _extract_control_milestones(ce_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_e"] = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_write_y0", baseline_metrics=base_m, delayed_metrics=ce_m
  )

  # Control F: delay_write 350 cyc on final Y segment -> OUTPUT_READY waits until AFTER ack & wait!
  cf_dir, _, _ = _run_v4_pair_injected(
    work / "ctrl_f",
    rel_dir,
    n=n,
    mode=mode,
    slots_by_context=slots_ctx,
    inputs_by_ctx=inps,
    expected_by_ctx=exps,
    epoch=602 + n * 10,
    inject={
      "kind": "delay_write",
      "ctx_slot": 0,
      "handle": "y",
      "l2_offset": last_y_off,
      "byte_length": 512,
      "edges": 350,
    },
  )
  cf_m = _extract_control_milestones(cf_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  results["control_f"] = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_write_final_y", baseline_metrics=base_m, delayed_metrics=cf_m, min_shift=200
  )
  _write_diag_json(f"controls_ef_n{n}", results)


# ---------------------------------------------------------------------------
# 7. Live Control G (Own Disjoint Inbound Prefetch Does Not Block C0 END)
# ---------------------------------------------------------------------------


def _ctrl_g_asm(name: str, n: int) -> str:
  """Minimal 1-block + disjoint inbound prefetch P@2048 control variant (P submitted before C0 END,
  waited strictly AFTER C0 WAIT) proving END_SCOPE does not stall on own disjoint inbound MFE."""
  sel = n > 1
  s0 = "  CU_P3_SELECT 0\n" if sel else "__cn_op_begin_0:\n"
  e0 = "" if sel else "__cn_op_end_0:\n"
  s1 = "  CU_P3_SELECT 1\n" if sel else "__cn_op_begin_1:\n"
  e1 = "" if sel else "__cn_op_end_1:\n"
  s2 = "  CU_P3_SELECT 2\n" if sel else "__cn_op_begin_2:\n"
  e2 = "" if sel else "__cn_op_end_2:\n"
  return f"""#include "cu_v4_pipe3.inc"

CU_P3_ENTRY {name}
  CU_P3_SUBMIT 0
  CN_WAIT 0
  CU_P3_SUBMIT 1
  CN_WAIT 1
  CU_P3_SUBMIT 2
  CN_WAIT 2
  CU_P3_SUBMIT 3
  CU_P3_ACC_MODE
{s0}  VTZERO 0
{e0}  mv s0,a0
  CU_P3_ADD_A0 s1,3072
  li t3,16
.Lcg_mac:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_0:
  addi s0,s0,32
__cn_load_b_begin_0:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_0:
  addi s1,s1,32
  CU_P3_TK2_MODE 16
{s1}  VTFMM_ALT 0,8,16
{e1}  addi t3,t3,-1
  bne t3,x0,.Lcg_mac

  /* Submit disjoint inbound prefetch P (l2:1024 -> frame:2048, disjoint from A0@0/B0@3072/Y0@4096)
   * BEFORE C0 drain & END; wait P strictly AFTER C0 WAIT! */
  CU_P3_SUBMIT 4

  CU_P3_ADD_A0 t1,4096
  li t0,0
  li t3,16
.Lcg_dr:
  CU_P3_ACC_MODE
{s2}  VTMV_V_T 8,RX_T0
{e2}  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lcg_dr

  CU_P3_CHAIN_END 0
  CN_WAIT 3
  CN_WAIT 4
  CN_SIGNAL_PHASE 0
  CU_P3_SUBMIT 5
  CN_WAIT 5
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""


def _ctrl_g_binding(name: str, n: int) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-22-CTRLG-N{n}",
      "kernel_version": 1,
      "source_node": name,
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [96, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
      ],
      "outs": [
        {
          "handle": "y",
          "external": "Y",
          "actual_view": "l1:2",
          "shape": [16, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 1024,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 1024,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 1024,
            "frame_offset": 2048,
            "byte_length": 1024,
            "event": 4,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 4096,
            "byte_length": 512,
            "event": 5,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": []},
          {"after": [3]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_offset": 0,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
            "a_ref": 0,
            "b_ref": 1,
          }
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [2]},
        ],
        "chain_inputs": [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "value_id": 3,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _ctrl_g_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<96x16xbf16>,
      %bb : !nest.l2_buffer<32x16xbf16>,
      %yy : !nest.l2_buffer<16x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 8192> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [96, 16] strides = [1, 1]
      : !nest.l2_view<96x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [16, 16] strides = [1, 1]
      : !nest.l2_view<16x16xbf16>
    %a = tile.alloc shape = [96, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<96x16xbf16>
    %b = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %y = tile.alloc shape = [16, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16x16xbf16>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name}_ctx(
      %A : !nest.global_memref<96x16xbf16>,
      %B : !nest.global_memref<32x16xbf16>,
      %Y : !nest.global_memref<16x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [96, 16] strides = [1, 1]
      : !nest.global_view<96x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [16, 16] strides = [1, 1]
      : !nest.global_view<16x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [96, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<96x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [16, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<16x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"pa">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"pb">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name} l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_live_v4_22_control_g_own_disjoint_prefetch(n: int) -> None:
  work = V4_22_LIVE_ROOT / f"control_g_n{n}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_22_ctrlg_n{n}"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, name, _ctrl_g_mlir(name), _ctrl_g_asm(name, n), _ctrl_g_binding(name, n), n
  )
  inp1, exp1 = _make_pipe3_inputs_and_oracle(1, ctx_seed=73, inject_of=True)
  p_extra, _ = _make_block_ab(2, ctx_seed=79)
  p_pad, _ = _make_block_ab(3, ctx_seed=81)
  inp_full = {"A": inp1["A"] + p_extra + p_pad, "B": inp1["B"]}

  cg_dir, _, _ = _run_v4_pair_injected(
    work / "run",
    rel_dir,
    n=n,
    mode="ctx0",
    slots_by_context={0: "A"},
    inputs_by_ctx={0: inp_full},
    expected_by_ctx={0: exp1},
    epoch=700 + n,
    inject={
      "kind": "delay_read",
      "ctx_slot": 0,
      "handle": "a",
      "l2_offset": 1024,
      "byte_length": 1024,
      "edges": 500,
    },
  )
  cg_m = _extract_control_milestones(
    cg_dir, n=n, ctx_slot=0, y0_foff=4096, c0_ev=3, c1_ev=3, a2_l2_off=1024
  )
  res = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_read_own_disjoint_a2", baseline_metrics={}, delayed_metrics=cg_m
  )
  _write_diag_json(f"control_g_n{n}", res)


# ---------------------------------------------------------------------------
# 8. Live Control H (Peer ctx1 Inbound Move Delay Does Not Block ctx0 C0 END)
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [2, 4])
def test_live_v4_22_control_h_peer_move(n: int) -> None:
  work = V4_22_LIVE_ROOT / f"control_h_n{n}"
  if n == 2:
    rel_dir, _pols = _build_repo_release(work, 2, {"A": "cu_v4_pipe3_s1_n2.yaml"})
    inp0, exp0 = _make_pipe3_inputs_and_oracle(3, ctx_seed=83, inject_of=True)
    inp1, exp1 = _make_pipe3_inputs_and_oracle(3, ctx_seed=89, inject_nx=True)
    y0_foff, c0_ev, c1_ev = 6144, 3, 6
    peer_l2_delay, peer_move_key = 2944, (2048, 3072)  # ctx1 final inbound B2
  else:
    rel_dir, _pols = _build_repo_release(work, 4, {"A": "cu_v4_pipe3_s2_n4.yaml"})
    inp0, exp0 = _make_pipe3_inputs_and_oracle(6, ctx_seed=97, inject_of=True)
    inp1, exp1 = _make_pipe3_inputs_and_oracle(6, ctx_seed=101, inject_nx=True)
    y0_foff, c0_ev, c1_ev = 12288, 1, 2
    peer_l2_delay, peer_move_key = 6016, (5120, 8192)  # ctx1 final inbound B5

  # Delay the final 128 B of peer ctx1's LAST inbound move (B2 on N=2 / B5 on N=4) by 3500 edges
  # after ctx0 has already finished all its inbound moves, so ctx0 closes C0 END & WAIT strictly
  # while peer ctx1's move is still open!
  ch_dir, _, _ = _run_v4_pair_injected(
    work / "run",
    rel_dir,
    n=n,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx={0: inp0, 1: inp1},
    expected_by_ctx={0: exp0, 1: exp1},
    epoch=800 + n,
    inject={
      "kind": "delay_read",
      "ctx_slot": 1,
      "handle": "b",
      "l2_offset": peer_l2_delay,
      "byte_length": 128,
      "edges": 3500,
    },
  )
  m0 = _extract_control_milestones(ch_dir, n=n, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  m1 = _extract_control_milestones(ch_dir, n=n, ctx_slot=1, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev)
  peer_mv = m1["in_moves_by_key"][peer_move_key]
  res = cu_pipeline_check.v4_evaluate_delay_control(
    "delay_read_peer_move",
    baseline_metrics={},
    delayed_metrics={
      "peer_move_submit": peer_mv["submit"],
      "own_c0_end_retire": m0["c0_end_retire"],
      "own_c0_wait_release": m0["c0_wait_release"],
      "peer_move_local_close": peer_mv["local_close"],
    },
  )
  _write_diag_json(f"control_h_n{n}", res)
