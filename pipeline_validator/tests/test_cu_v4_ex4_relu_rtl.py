"""Card V4-20 live N=4 RTL acceptance: Ex4 (`cu_n4_matmul_relu`) out-of-place fusion, legal in-place
control, pure-matmul Ex2 control, and ALL Ex4 traceability counterexamples.

Reuses the synchronized V4-16 `v4_n4` RTL library (`builds_sync/v4_n4/libcn_cosim.so`, zero RTL /
C-ABI / freeze edits):
- Ex4 `cu_n4_matmul_relu`: `ctx0` (Slot A), `ctx1` (Slot B), `dual` (`ctx0->A, ctx1->B`), and
  `slot_swap` (`ctx0->B, ctx1->A`), proving exact `N(fmax(W(N(M(A, B))), +0.0))`, disjoint flags
  (`(FLAG_OF, 0)` vs `(0, FLAG_UF|FLAG_NX)`), signed-zero `-0.0 -> +0.0`, zero L2 traffic for `C`,
  `MATRIX_LAST_USE` release before RVV ReLU, W4 `req->rsp` visible-store causality, full Plan §5.2
  common epilogue (`INPUT_RELEASED`, `OUTPUT_READY`, `RETIRE_READY -> RETIRE -> TASK_COMPLETION`),
  and honest AT-06 boundary (`substitutes_for_at06_rvv_matrix_overlap = False`).
- Legal in-place Ex4 control (`ctx0`, `ctx1`, `dual`) proving bitwise-identical output & flags,
  strict per-byte `w1_vis < r_req <= r_rsp < w2_req <= w2_vis < first_y_submit_edge`, and dynamic
  `inplace_overwrite_before_last_C_read` (`w2_req <= r_rsp`) rejection.
- Pure-matmul Ex2 control (`dual`) on identical inputs proving `Y_ex4 != Y_pure` and `-0.0 -> +0.0`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_ex4_vs_pure_matmul_and_signed_zero,
  verify_matmul_relu_fusion,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_run
from hardware.coral_nexus.verification.checkers.rvv_at06_check import FALU_CMP, FALU_CVT
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import pack_a, pack_b, pack_y, unpack_y
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_NEG_ZERO,
  BF16_POS_ZERO,
  FLAG_NX,
  FLAG_OF,
  FLAG_UF,
  OracleLedger,
  bf16_pack,
  bf16_unpack,
  eval_logical_matmul_bf16,
  eval_logical_matmul_relu_bf16,
  make_expected,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_ex4_relu_package import (
  _INPLACE_ASM,
  _INPLACE_MLIR,
  _ex4_dual_inputs,
  _inplace_binding_doc,
)
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _v4_lib_and_receipt,
  requires_v4_builds,
)

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_CFG_N4 = H / "configs/cu_c2_n4.yaml"
import tempfile

V4_20_OUT_ROOT = Path(
  os.environ.get("CN_PYTEST_LIVE_ROOT", str(Path(tempfile.gettempdir()) / f"cn_v4_20_live_{os.getpid()}"))
)
_EX4_MAX_CYCLES = 120000


def _fresh_dir(name: str) -> Path:
  out = V4_20_OUT_ROOT / name
  if out.exists():
    shutil.rmtree(out)
  out.mkdir(parents=True, exist_ok=True)
  return out


def _package_binding(binding_doc: dict[str, Any], out: Path) -> Path:
  cfg = yaml.safe_load(_CFG_N4.read_bytes())
  rep = cu_kernel_build.build(binding_doc, cfg, out)
  assert rep["reload_identical"] is True
  return out


def _write_and_run_v4_pair(
  *,
  run_dir: Path,
  release_dir: Path,
  mode: str,
  slots_by_context: dict[int, str],
  inputs_by_name: dict[str, bytes],
  profile_id: str,
  max_cycles: int = _EX4_MAX_CYCLES,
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


def _read_normal_output(cap_dir: Path, ctx: int) -> bytes:
  return (cap_dir / f"normal/ctx{ctx}_Y.bin").read_bytes()


def _read_measured_flags(cap_dir: Path, ctx: int) -> tuple[int, int]:
  win = json.loads((cap_dir / "normal/window.json").read_text(encoding="utf-8"))
  for fl in win["flags"]:
    if int(fl["ctx_slot"]) == ctx:
      return (int(fl["vme"]), int(fl["rvv"]))
  raise AssertionError(f"missing measured flags for ctx{ctx} in {cap_dir / 'normal/window.json'}")


def _rewrite_v4_probe_jsonl(
  src_dir: Path,
  dst_dir: Path,
  rel_path: str,
  transform_rows: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
) -> None:
  """Copy capture dir, transform rows of a v4 probe JSONL stream, renumber `seq`, and update trailer."""
  if dst_dir.exists():
    shutil.rmtree(dst_dir)
  shutil.copytree(src_dir, dst_dir)
  p = dst_dir / rel_path
  lines = p.read_text(encoding="utf-8").splitlines()
  header = json.loads(lines[0])
  trailer = json.loads(lines[-1])
  rows = [json.loads(ln) for ln in lines[1:-1]]
  new_rows = transform_rows(rows)
  for idx, r in enumerate(new_rows):
    r["seq"] = idx
  trailer["records"] = len(new_rows)
  out_lines = [json.dumps(header, separators=(",", ":"))]
  out_lines.extend(json.dumps(r, separators=(",", ":")) for r in new_rows)
  out_lines.append(json.dumps(trailer, separators=(",", ":")))
  p.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _thaw(obj: Any) -> Any:
  if isinstance(obj, Mapping):
    return {k: _thaw(v) for k, v in obj.items()}
  if isinstance(obj, (list, tuple)):
    return [_thaw(v) for v in obj]
  return obj


@requires_v4_builds
def test_ex4_relu_live_ctx0_ctx1_dual_slot_swap_and_counterexamples() -> None:
  root = _fresh_dir("ex4_relu_suite")
  ex4_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_relu.yaml").read_bytes())
  rel = _package_binding(ex4_doc, root / "rel_ex4")
  dis = verify_slot_disasm_zero_unknown(rel)
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  (a0_log, b0_log), (a1_log, b1_log) = _ex4_dual_inputs()
  pa0 = pack_a(a0_log, m=16, k=32)
  pb0 = pack_b(b0_log, k=32, n=32)
  pa1 = pack_a(a1_log, m=16, k=32)
  pb1 = pack_b(b1_log, k=32, n=32)

  sched = (2,) * 16
  led0 = OracleLedger()
  y0_log_ref, c0_log_ref = eval_logical_matmul_relu_bf16(
    a0_log, b0_log, m=16, n=32, k=32, tk_schedule=sched, ledger=led0
  )
  led1 = OracleLedger()
  y1_log_ref, c1_log_ref = eval_logical_matmul_relu_bf16(
    a1_log, b1_log, m=16, n=32, k=32, tk_schedule=sched, ledger=led1
  )
  assert led0.as_tuple() == (FLAG_OF, 0)
  assert led1.as_tuple() == (0, FLAG_UF | FLAG_NX)

  y0_phys = pack_y(y0_log_ref, m=16, n=32).physical_bytes
  y1_phys = pack_y(y1_log_ref, m=16, n=32).physical_bytes

  single_outputs: dict[int, bytes] = {}
  single_flags: dict[int, tuple[int, int]] = {}
  launches: dict[str, V4Launch] = {}
  reports: dict[str, dict[str, Any]] = {}
  ex4_reports: dict[str, dict[str, Any]] = {}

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

  for name, mode, slots_map, inps, is_dual in cases:
    cap_dir, launch, scen_path, lib = _write_and_run_v4_pair(
      run_dir=root / name,
      release_dir=rel,
      mode=mode,
      slots_by_context=slots_map,
      inputs_by_name=inps,
      profile_id=f"ex4_relu_{name}",
    )
    launches[name] = launch

    def _oracle(_raw: Mapping[str, bytes], *, _slots: dict[int, str] = slots_map) -> dict[int, CuExpected]:
      out_map: dict[int, CuExpected] = {}
      if 0 in _slots:
        out_map[0] = make_expected({"Y": y0_phys}, led0)
      if 1 in _slots:
        out_map[1] = make_expected({"Y": y1_phys}, led1)
      return out_map

    rep = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib,
      cap_dir,
      oracle=_oracle,
      expected_chain_macs_by_owner={(ctx, 0): {0: 8192, 1: 8192} for ctx in slots_map},
      expected_seed_count_by_owner={(ctx, 0): 2 for ctx in slots_map},
      expected_reused_banks_by_owner={(ctx, 0): {0} for ctx in slots_map},
      expected_slots_by_owner={(ctx, 0): sl for ctx, sl in slots_map.items()},
    )
    assert rep["verdict"] == "PASS"
    reports[name] = rep

    ex4_rep = verify_matmul_relu_fusion(cap_dir, launch, rep, inplace=False, require_dual_overlap=is_dual)
    assert ex4_rep["substitutes_for_at06_rvv_matrix_overlap"] is False
    assert all(v == 0 for v in ex4_rep["same_owner_rvv_relu_matrix_overlap_edges"].values())
    if is_dual:
      assert ex4_rep["all_active_instances"] == [0, 1, 2, 3]
    ex4_reports[name] = ex4_rep

    for ctx in slots_map:
      raw_y = _read_normal_output(cap_dir, ctx)
      measured_flags = _read_measured_flags(cap_dir, ctx)
      unpacked = unpack_y(raw_y, m=16, n=32).logical_bytes
      exp_log = y0_log_ref if ctx == 0 else y1_log_ref
      exp_led = led0 if ctx == 0 else led1
      assert unpacked == exp_log
      assert measured_flags == exp_led.as_tuple()
      if ctx == 1:
        assert bf16_unpack(unpacked)[1 * 32 + 1] == BF16_POS_ZERO
      if not is_dual:
        single_outputs[ctx] = raw_y
        single_flags[ctx] = measured_flags
      else:
        assert raw_y == single_outputs[ctx]
        assert measured_flags == single_flags[ctx]

  # --- All Ex4 Traceability Counterexamples (explicit verdict == "FAIL" + semantic match=) ---
  ctx0_dir = root / "ctx0/capture"
  ctx1_dir = root / "ctx1/capture"
  dual_dir = root / "dual/capture"
  dual_scen = root / "dual/scenario.yaml"
  lib, _ = _v4_lib_and_receipt(4)
  dual_oracle = lambda _r: {0: make_expected({"Y": y0_phys}, led0), 1: make_expected({"Y": y1_phys}, led1)}

  # E1: intermediate_C_written_to_L2 / intermediate_C_l2_traffic (inject outbound MFE submit of C 4096:1024)
  c_leak_dir = root / "neg_c_l2_leak"

  def _inject_c_outbound(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for idx, r in enumerate(rows):
      if r["direction"] == "outbound" and r["event_kind"] == "submit":
        bad = dict(r, frame_offset=4096, byte_length=1024)
        return [*rows[:idx], bad, *rows[idx:]]
    raise AssertionError("no outbound submit found")

  _rewrite_v4_probe_jsonl(dual_dir, c_leak_dir, "passive/probe/mfe_w6.jsonl", _inject_c_outbound)
  with pytest.raises(CaptureError, match=r"intermediate C/zero L2 leak") as e1:
    verify_matmul_relu_fusion(c_leak_dir, launches["dual"], reports["dual"], require_dual_overlap=True)
  assert e1.value.verdict == "FAIL"

  # E2a: elided_intermediate_narrow_rne (drop pre-tile_lu FALU_CVT pairs -> pre_lu_cvt == 0 != 512)
  elided_uop_dir = root / "neg_elided_cvt"
  shutil.copytree(ctx0_dir, elided_uop_dir)
  tile_lu_0 = ex4_reports["ctx0"]["per_owner_causality"]["ctx0_gen0"]["tile_lu_edge"]
  uop_p = elided_uop_dir / "passive/probe/rvv_falu_uop.jsonl"
  uop_lines = uop_p.read_text(encoding="utf-8").splitlines()
  uop_hdr = uop_lines[0]
  uop_trl = json.loads(uop_lines[-1])
  kept_uops = [
    ln
    for ln in uop_lines[1:-1]
    if not (json.loads(ln)["uop_type"] == FALU_CVT and int(json.loads(ln)["edge"]) < tile_lu_0)
  ]
  uop_trl["records"] = len(kept_uops)
  uop_p.write_text(
    "\n".join([uop_hdr, *kept_uops, json.dumps(uop_trl, separators=(",", ":"))]) + "\n", encoding="utf-8"
  )
  with pytest.raises(CaptureError, match=r"total FALU_CVT|split FALU_CVT") as e2a:
    verify_matmul_relu_fusion(elided_uop_dir, launches["ctx0"], reports["ctx0"])
  assert e2a.value.verdict == "FAIL"

  # E2b: elided_intermediate_narrow_rne (policy DAG tamper bypassing intermediate narrow_rne)
  ctx0_pkgs = launches["ctx0"].program.release.packages
  bad_dag_pkgs = {
    s: SimpleNamespace(view=_thaw(ctx0_pkgs[s].view), text=ctx0_pkgs[s].text) for s in ("A", "B")
  }
  bad_dag_pkgs["A"].view["binding_manifest"]["kernels"][0]["setup_policy"]["values"][10]["in"] = [3, 9]
  bad_dag_launch = SimpleNamespace(
    plan=launches["ctx0"].plan,
    program=SimpleNamespace(
      projections=launches["ctx0"].program.projections, release=SimpleNamespace(packages=bad_dag_pkgs)
    ),
  )
  with pytest.raises(CaptureError, match=r"elided intermediate narrow_rne") as e2b:
    verify_matmul_relu_fusion(ctx0_dir, cast(Any, bad_dag_launch), reports["ctx0"])
  assert e2b.value.verdict == "FAIL"

  # E3: relu_indistinguishable_from_pure_matmul
  with pytest.raises(CaptureError, match=r"relu_indistinguishable_from_pure_matmul") as e3:
    verify_ex4_vs_pure_matmul_and_signed_zero(c0_log_ref, c0_log_ref, c0_log_ref)
  assert e3.value.verdict == "FAIL"

  # E4: signed_zero_fmax_mismatch (flip Y[1,1] from +0.0 to -0.0 in BOTH helper and live oracle regrade)
  y1_bad_lanes = list(bf16_unpack(y1_log_ref))
  y1_bad_lanes[1 * 32 + 1] = BF16_NEG_ZERO
  y1_bad_log = bf16_pack(y1_bad_lanes)
  with pytest.raises(CaptureError, match=r"signed_zero_fmax_mismatch") as e4a:
    verify_ex4_vs_pure_matmul_and_signed_zero(y1_bad_log, c1_log_ref, c1_log_ref, require_signed_zero=True)
  assert e4a.value.verdict == "FAIL"

  y1_bad_phys = pack_y(y1_bad_log, m=16, n=32).physical_bytes
  with pytest.raises(CaptureError, match=r"output|mismatch|Y") as e4b:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      ctx1_dir,
      oracle=lambda _r: {1: make_expected({"Y": y1_bad_phys}, led1)},
    )
  assert e4b.value.verdict == "FAIL"

  # E5a: premature_output_ready (sub-case 1: output_ready <= last_y_ack)
  prem_ack_dir = root / "neg_prem_output_ready_ack"
  shutil.copytree(ctx1_dir, prem_ack_dir)
  b_path = prem_ack_dir / "passive/boundary.json"
  b_doc = json.loads(b_path.read_text(encoding="utf-8"))
  last_ack_1 = ex4_reports["ctx1"]["per_owner_causality"]["ctx1_gen0"]["last_y_ack_edge"]
  for m in b_doc["messages"]:
    if m.get("type") == "PHASE_SIGNAL" and m.get("fields", {}).get("direction") == "output_ready":
      m["edge"] = last_ack_1
  b_path.write_text(json.dumps(b_doc), encoding="utf-8")
  with pytest.raises(CaptureError, match=r"premature OUTPUT_READY") as e5a:
    verify_matmul_relu_fusion(prem_ack_dir, launches["ctx1"], reports["ctx1"])
  assert e5a.value.verdict == "FAIL"

  # E5b: premature_output_ready (sub-case 2: last_y_ack < output_ready <= y_wait_release)
  prem_wait_dir = root / "neg_prem_output_ready_wait"
  shutil.copytree(ctx1_dir, prem_wait_dir)
  b_path2 = prem_wait_dir / "passive/boundary.json"
  b_doc2 = json.loads(b_path2.read_text(encoding="utf-8"))
  y_wait_1 = ex4_reports["ctx1"]["per_owner_causality"]["ctx1_gen0"]["y_wait_release_edge"]
  for m in b_doc2["messages"]:
    if m.get("type") == "PHASE_SIGNAL" and m.get("fields", {}).get("direction") == "output_ready":
      m["edge"] = y_wait_1
  b_path2.write_text(json.dumps(b_doc2), encoding="utf-8")
  with pytest.raises(CaptureError, match=r"premature OUTPUT_READY") as e5b:
    verify_matmul_relu_fusion(prem_wait_dir, launches["ctx1"], reports["ctx1"])
  assert e5b.value.verdict == "FAIL"

  # E5c: Y store visibility >= first_y_submit_edge (BLOCKER-1 store-visibility guard)
  vis_late_dir = root / "neg_y_vis_after_submit"
  first_sub_1 = ex4_reports["ctx1"]["per_owner_causality"]["ctx1_gen0"]["first_y_submit_edge"]

  def _delay_last_y_vis(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last_vec_vis = max(
      i for i, r in enumerate(rows) if r["path_kind"] == "vec_rsp" and int(r.get("visible", 0)) == 1
    )
    rows[last_vec_vis]["edge"] = first_sub_1
    return sorted(rows, key=lambda r: (int(r["edge"]), int(r["seq"])))

  _rewrite_v4_probe_jsonl(ctx1_dir, vis_late_dir, "passive/probe/w4_payload.jsonl", _delay_last_y_vis)
  with pytest.raises(CaptureError, match=r"Y store visibility after MFE submit") as e5c:
    verify_matmul_relu_fusion(vis_late_dir, launches["ctx1"], reports["ctx1"])
  assert e5c.value.verdict == "FAIL"

  # E6: cross_context_relu_flag_contamination (pollute ctx0 rvv flags with FLAG_NX -> FAIL in oracle check)
  contam_dir = root / "neg_flag_contam"
  shutil.copytree(dual_dir, contam_dir)
  for sub in ("normal/window.json", "passive/window.json"):
    win_p = contam_dir / sub
    win_doc = json.loads(win_p.read_text(encoding="utf-8"))
    for fl in win_doc["flags"]:
      if fl["ctx_slot"] == 0:
        fl["rvv"] |= FLAG_NX
    win_p.write_text(json.dumps(win_doc), encoding="utf-8")
  with pytest.raises(CaptureError, match=r"flag|rvv|mismatch") as e6:
    check_v4_general_run(dual_scen, _CFG_N4, lib, contam_dir, oracle=dual_oracle)
  assert e6.value.verdict == "FAIL"

  # E7: missing_last_use_point (strip ctx1 MATRIX_LAST_USE commit/receipt/ack from w1_budget.jsonl)
  no_lu_dir = root / "neg_missing_last_use"

  def _strip_ctx1_lu(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
      r
      for r in rows
      if not (
        isinstance(r.get("owner"), dict)
        and r["owner"].get("ctx_slot") == 1
        and r.get("event_kind")
        in ("tile_matrix_last_use_commit", "group_last_use_receipt", "group_last_use_ack")
      )
    ]

  _rewrite_v4_probe_jsonl(dual_dir, no_lu_dir, "passive/probe/w1_budget.jsonl", _strip_ctx1_lu)
  with pytest.raises(CaptureError, match=r"missing MATRIX_LAST_USE") as e7:
    verify_matmul_relu_fusion(no_lu_dir, launches["dual"], reports["dual"], require_dual_overlap=True)
  assert e7.value.verdict == "FAIL"

  # E8a: serial_ex4_postop_used_as_at06_overlap (real Ex4 dual capture rejected by AT-06 overlap gate)
  with pytest.raises(CaptureError, match=r"serial Ex4 post-op cannot satisfy AT-06") as e8a:
    verify_matmul_relu_fusion(
      dual_dir,
      launches["dual"],
      reports["dual"],
      require_dual_overlap=True,
      require_at06_same_owner_rvv_matrix_overlap=True,
    )
  assert e8a.value.verdict == "FAIL"

  # E8b: ReLU FALU_CMP issued before MATRIX_LAST_USE / matrix drain -> FAIL
  early_cmp_dir = root / "neg_early_relu_cmp"
  shutil.copytree(ctx0_dir, early_cmp_dir)
  uop_p2 = early_cmp_dir / "passive/probe/rvv_falu_uop.jsonl"
  uop_l2 = uop_p2.read_text(encoding="utf-8").splitlines()
  uop_rows2 = [json.loads(ln) for ln in uop_l2[1:-1]]
  first_cmp_key = None
  for r in uop_rows2:
    if r["uop_type"] == FALU_CMP and r["event"] == "issue":
      first_cmp_key = (r["ctx_slot"], r["ctx_generation"], r["op_seq"], r["rob_entry"], r["uop_idx"])
      r["edge"] = tile_lu_0 - 2
      break
  assert first_cmp_key is not None
  for r in uop_rows2:
    if (
      r["uop_type"] == FALU_CMP
      and r["event"] == "return"
      and (r["ctx_slot"], r["ctx_generation"], r["op_seq"], r["rob_entry"], r["uop_idx"]) == first_cmp_key
    ):
      r["edge"] = tile_lu_0 - 1
      break
  uop_rows2.sort(key=lambda r: (int(r["edge"]), 0 if r["event"] == "issue" else 1))
  uop_p2.write_text(
    "\n".join([uop_l2[0], *(json.dumps(r, separators=(",", ":")) for r in uop_rows2), uop_l2[-1]]) + "\n",
    encoding="utf-8",
  )
  with pytest.raises(CaptureError, match=r"ReLU FALU preceded MATRIX_LAST_USE") as e8b:
    verify_matmul_relu_fusion(early_cmp_dir, launches["ctx0"], reports["ctx0"])
  assert e8b.value.verdict == "FAIL"


@requires_v4_builds
def test_ex4_inplace_and_pure_matmul_live_controls() -> None:
  root = _fresh_dir("ex4_controls")
  (a0_log, b0_log), (a1_log, b1_log) = _ex4_dual_inputs()
  pa0 = pack_a(a0_log, m=16, k=32).physical_bytes
  pb0 = pack_b(b0_log, k=32, n=32).physical_bytes
  pa1 = pack_a(a1_log, m=16, k=32).physical_bytes
  pb1 = pack_b(b1_log, k=32, n=32).physical_bytes

  sched = (2,) * 16
  led0 = OracleLedger()
  y0_log_ref, c0_log_ref = eval_logical_matmul_relu_bf16(
    a0_log, b0_log, m=16, n=32, k=32, tk_schedule=sched, ledger=led0
  )
  led1 = OracleLedger()
  y1_log_ref, c1_log_ref = eval_logical_matmul_relu_bf16(
    a1_log, b1_log, m=16, n=32, k=32, tk_schedule=sched, ledger=led1
  )
  y0_phys = pack_y(y0_log_ref, m=16, n=32).physical_bytes
  y1_phys = pack_y(y1_log_ref, m=16, n=32).physical_bytes

  # 1. Legal In-Place Ex4 Control (ctx0, ctx1, dual) — bitwise identical to out-of-place Ex4!
  rel_ip, _ip_cfg_p, _ip_cfg = _build_custom_v4_release(
    root / "rel_inplace",
    "cu_n4_matmul_relu_inplace",
    _INPLACE_MLIR,
    _INPLACE_ASM,
    _inplace_binding_doc(),
    4,
  )
  assert verify_slot_disasm_zero_unknown(rel_ip)["A"]["unknown_count"] == 0

  ip_cases = [
    ("ip_ctx0", "ctx0", {0: "A"}, {"A": pa0, "B": pb0}, False),
    ("ip_ctx1", "ctx1", {1: "B"}, {"ctx1_A": pa1, "ctx1_B": pb1}, False),
    ("ip_dual", "dual", {0: "A", 1: "B"}, {"A": pa0, "B": pb0, "ctx1_A": pa1, "ctx1_B": pb1}, True),
  ]
  ip_ctx0_dir: Path | None = None
  ip_ctx0_launch: V4Launch | None = None
  ip_ctx0_rep: dict[str, Any] | None = None
  for name, mode, slots_map, inps, is_dual in ip_cases:
    cap_dir, launch, scen_path, lib = _write_and_run_v4_pair(
      run_dir=root / name,
      release_dir=rel_ip,
      mode=mode,
      slots_by_context=slots_map,
      inputs_by_name=inps,
      profile_id=f"ex4_{name}",
    )

    def _oracle(_raw: Mapping[str, bytes], *, _slots: dict[int, str] = slots_map) -> dict[int, CuExpected]:
      out_map: dict[int, CuExpected] = {}
      if 0 in _slots:
        out_map[0] = make_expected({"Y": y0_phys}, led0)
      if 1 in _slots:
        out_map[1] = make_expected({"Y": y1_phys}, led1)
      return out_map

    rep = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib,
      cap_dir,
      oracle=_oracle,
      expected_chain_macs_by_owner={(ctx, 0): {0: 8192, 1: 8192} for ctx in slots_map},
      expected_seed_count_by_owner={(ctx, 0): 2 for ctx in slots_map},
      expected_reused_banks_by_owner={(ctx, 0): {0} for ctx in slots_map},
    )
    assert rep["verdict"] == "PASS"
    ip_ex = verify_matmul_relu_fusion(
      cap_dir,
      launch,
      rep,
      inplace=True,
      c_frame_offset=3072,
      y_frame_offset=3072,
      zero_frame_offset=4096,
      require_dual_overlap=is_dual,
    )
    assert ip_ex["inplace"] is True
    assert ip_ex["substitutes_for_at06_rvv_matrix_overlap"] is False
    if name == "ip_ctx0":
      ip_ctx0_dir, ip_ctx0_launch, ip_ctx0_rep = cap_dir, launch, rep

  assert ip_ctx0_dir is not None and ip_ctx0_launch is not None and ip_ctx0_rep is not None

  # Dynamic inplace_overwrite_before_last_C_read negative (BLOCKER-1):
  # Shift stripe 0's ReLU write vec_req edge to == stripe 0's C-read vec_rsp edge (r_req < w2_req == r_rsp)!
  bad_war_dir = root / "neg_inplace_war_req_le_rrsp"

  def _violate_war_rrsp(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Find stripe 0 (Frame 3072 = 0x10C00, mask 0x0000FFFF) ReLU read req/rsp and overwrite write req
    r_req_id = None
    r_rsp_edge = None
    w2_req_idx = None
    seen_w1 = False
    for idx, r in enumerate(rows):
      pk = r["path_kind"]
      if pk == "vec_req" and int(r["addr"]) == 0x10000 + 3072:
        be = int(str(r["byte_enable"]), 16)
        bm = int(str(r["byte_mask"]), 16)
        if be != 0 and (be & 0xFFFF) == 0xFFFF:
          if not seen_w1:
            seen_w1 = True
          elif w2_req_idx is None:
            w2_req_idx = idx
        elif be == 0 and (bm & 0xFFFF) == 0xFFFF and r_req_id is None:
          r_req_id = str(r["req_id"])
      elif pk == "vec_rsp" and r_req_id is not None and str(r["req_id"]) == r_req_id and r_rsp_edge is None:
        r_rsp_edge = int(r["edge"])
    assert r_rsp_edge is not None and w2_req_idx is not None
    rows[w2_req_idx]["edge"] = r_rsp_edge
    return sorted(rows, key=lambda r: (int(r["edge"]), int(r["seq"])))

  _rewrite_v4_probe_jsonl(ip_ctx0_dir, bad_war_dir, "passive/probe/w4_payload.jsonl", _violate_war_rrsp)
  with pytest.raises(CaptureError, match=r"inplace overwrite before last C read") as e_war:
    verify_matmul_relu_fusion(
      bad_war_dir,
      ip_ctx0_launch,
      ip_ctx0_rep,
      inplace=True,
      c_frame_offset=3072,
      y_frame_offset=3072,
      zero_frame_offset=4096,
    )
  assert e_war.value.verdict == "FAIL"

  # 2. Pure-Matmul Ex2 Control (dual) on the EXACT SAME Ex4 inputs
  ex2_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul.yaml").read_bytes())
  rel_ex2 = _package_binding(ex2_doc, root / "rel_ex2_pure")
  pure_led0 = OracleLedger()
  pure0_log = eval_logical_matmul_bf16(
    a0_log, b0_log, m=16, n=32, k=32, tk_schedule=sched, ledger=pure_led0
  )
  pure_led1 = OracleLedger()
  pure1_log = eval_logical_matmul_bf16(
    a1_log, b1_log, m=16, n=32, k=32, tk_schedule=sched, ledger=pure_led1
  )
  assert pure0_log == c0_log_ref and pure1_log == c1_log_ref
  c0_phys = pack_y(c0_log_ref, m=16, n=32).physical_bytes
  c1_phys = pack_y(c1_log_ref, m=16, n=32).physical_bytes

  pure_dir, _pure_launch, pure_scen, lib = _write_and_run_v4_pair(
    run_dir=root / "pure_matmul_dual",
    release_dir=rel_ex2,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_name={"A": pa0, "B": pb0, "ctx1_A": pa1, "ctx1_B": pb1},
    profile_id="ex4_pure_matmul_control",
  )
  pure_rep = check_v4_general_run(
    pure_scen,
    _CFG_N4,
    lib,
    pure_dir,
    oracle=lambda _r: {
      0: make_expected({"Y": c0_phys}, pure_led0),
      1: make_expected({"Y": c1_phys}, pure_led1),
    },
    expected_chain_macs_by_owner={(0, 0): {0: 8192, 1: 8192}, (1, 0): {0: 8192, 1: 8192}},
    expected_seed_count_by_owner={(0, 0): 2, (1, 0): 2},
    expected_reused_banks_by_owner={(0, 0): {0}, (1, 0): {0}},
  )
  assert pure_rep["verdict"] == "PASS"

  y0_pure_rtl = unpack_y(_read_normal_output(pure_dir, 0), m=16, n=32).logical_bytes
  y1_pure_rtl = unpack_y(_read_normal_output(pure_dir, 1), m=16, n=32).logical_bytes
  y0_ip_rtl = unpack_y(_read_normal_output(root / "ip_dual/capture", 0), m=16, n=32).logical_bytes
  y1_ip_rtl = unpack_y(_read_normal_output(root / "ip_dual/capture", 1), m=16, n=32).logical_bytes

  assert y0_pure_rtl == c0_log_ref and y1_pure_rtl == c1_log_ref
  assert bf16_unpack(y1_pure_rtl)[1 * 32 + 1] == BF16_NEG_ZERO
  assert bf16_unpack(y1_ip_rtl)[1 * 32 + 1] == BF16_POS_ZERO

  d0 = verify_ex4_vs_pure_matmul_and_signed_zero(
    y0_ip_rtl, y0_pure_rtl, c0_log_ref, require_signed_zero=False
  )
  d1 = verify_ex4_vs_pure_matmul_and_signed_zero(
    y1_ip_rtl, y1_pure_rtl, c1_log_ref, require_signed_zero=True
  )
  assert d0["distinguishable_from_pure_matmul"] is True
  assert d1["signed_zero_clamped"] >= 1
  assert struct.unpack("<512H", y0_ip_rtl) != struct.unpack("<512H", y0_pure_rtl)
  assert struct.unpack("<512H", y1_ip_rtl) != struct.unpack("<512H", y1_pure_rtl)
