"""Card V4-19 live N=4 RTL acceptance: Ex3 (`cu_n4_matmul_kloop`), serial non-preload control,
inverted `first_group=1` control, full-window streaming resource bounds, and all Ex3 counterexamples.

Reuses the synchronized V4-16 `v4_n4` RTL library (`builds_sync/v4_n4/libcn_cosim.so`, zero RTL /
C-ABI / freeze edits):
- Ex3 `cu_n4_matmul_kloop`: `ctx0` (Slot A), `ctx1` (Slot B), `dual` (`ctx0->A, ctx1->B`), and
  `slot_swap` (`ctx0->B, ctx1->A`), verifying 8 slices (`slice_k=32`), 131,072 MACs/Context
  (`{0: 65536, 1: 65536}`), per-chain adjacent-slice `L(j+1) & M(j) >= 1` on BOTH chains of EVERY
  owner, strict monotonic K/slice order, dynamic `first_group` rotation, exact `"external_move"`
  `source_locks`, O(1) streaming `tracemalloc` & `max_rss_kib` telemetry, disjoint `(FLAG_OF, 0)` vs
  `(0, FLAG_NX)` ledgers, single==dual bitwise equality, and `check_v4_last_use_quota` conservation.
- Serial non-preload (`source: vrf`) K=256 control proving bitwise-identical output & flags with
  strictly zero preload `L` events and zero `L/M` overlap.
- Inverted `first_group=1` live RTL control proving `g = (1 + slice_index) & 1` rotation.
- All Ex3 traceability counterexamples with explicit `verdict` (`FAIL` / `INCOMPLETE`) and exact
  `match=` regex assertions hitting their target semantic checkpoints.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import resource
import shutil
import sys
import tracemalloc
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_kloop_preload_slices,
  verify_kloop_serial_control,
  verify_preload_slot_markers,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_run
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import pack_a, pack_b, pack_y, unpack_y
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  eval_logical_matmul_bf16,
  make_expected,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_ex3_kloop_package import _ex3_dual_inputs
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

V4_19_OUT_ROOT = Path(
  os.environ.get("CN_PYTEST_LIVE_ROOT", str(Path(tempfile.gettempdir()) / f"cn_v4_19_live_{os.getpid()}"))
)
_EX3_MAX_CYCLES = 600000


def _fresh_dir(name: str) -> Path:
  out = V4_19_OUT_ROOT / name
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
  max_cycles: int = _EX3_MAX_CYCLES,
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
    "slots_by_context": slots_by_context,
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


def _rewrite_edges_jsonl(src_dir: Path, dst_dir: Path, transform: Any) -> None:
  """Copy capture directory and stream-transform `passive/edges.jsonl` in O(1) memory."""
  shutil.copytree(src_dir, dst_dir)
  edges_p = dst_dir / "passive/edges.jsonl"
  tmp_p = dst_dir / "passive/edges.jsonl.tmp"
  with edges_p.open("r", encoding="utf-8") as fin, tmp_p.open("w", encoding="utf-8") as fout:
    for idx, line in enumerate(fin):
      obj = json.loads(line)
      out_obj = transform(idx, obj)
      if out_obj is not None:
        fout.write(json.dumps(out_obj, separators=(",", ":")) + "\n")
  tmp_p.replace(edges_p)


# ---------------------------------------------------------------------------
# 1. Ex3 `cu_n4_matmul_kloop` Live RTL: ctx0, ctx1, dual, slot_swap + counterexamples
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_ex3_kloop_live_ctx0_ctx1_dual_slot_swap_and_counterexamples() -> None:
  root = _fresh_dir("ex3_kloop_suite")
  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  rel = _package_binding(binding_doc, root / "rel_kloop")
  dis = verify_slot_disasm_zero_unknown(rel, ("A", "B"))
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  (a0_log, b0_log), (a1_log, b1_log) = _ex3_dual_inputs()
  pa0, pb0 = pack_a(a0_log, m=16, k=256, tensor_name="A0"), pack_b(b0_log, k=256, n=32, tensor_name="B0")
  pa1, pb1 = pack_a(a1_log, m=16, k=256, tensor_name="A1"), pack_b(b1_log, k=256, n=32, tensor_name="B1")

  # Independent logical oracle (zero shared indexing with cu_v4_adapter)
  tk_sched = (2,) * 128
  led0, led1 = OracleLedger(), OracleLedger()
  y0_log_ref = eval_logical_matmul_bf16(
    a0_log, b0_log, m=16, n=32, k=256, tk_schedule=tk_sched, ledger=led0
  )
  y1_log_ref = eval_logical_matmul_bf16(
    a1_log, b1_log, m=16, n=32, k=256, tk_schedule=tk_sched, ledger=led1
  )
  assert led0.vme_flags == FLAG_OF and led0.rvv_flags == 0
  assert led1.vme_flags == 0 and led1.rvv_flags == FLAG_NX
  assert y0_log_ref != y1_log_ref

  y0_phys = pack_y(y0_log_ref, m=16, n=32).physical_bytes
  y1_phys = pack_y(y1_log_ref, m=16, n=32).physical_bytes

  single_outputs: dict[int, bytes] = {}
  single_flags: dict[int, tuple[int, int]] = {}
  launches: dict[str, V4Launch] = {}
  reports: dict[str, dict[str, Any]] = {}
  ex3_reports: dict[str, dict[str, Any]] = {}
  tracemalloc_peaks: dict[str, int] = {}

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
      profile_id=f"ex3_kloop_{name}",
    )
    launches[name] = launch

    def _oracle(_raw: Mapping[str, bytes], *, _slots: dict[int, str] = slots_map) -> dict[int, CuExpected]:
      out_map: dict[int, CuExpected] = {}
      if 0 in _slots:
        out_map[0] = make_expected({"Y": y0_phys}, led0)
      if 1 in _slots:
        out_map[1] = make_expected({"Y": y1_phys}, led1)
      return out_map

    expected_chain_macs = {(ctx, 0): {0: 65536, 1: 65536} for ctx in slots_map}
    expected_seeds = {(ctx, 0): 2 for ctx in slots_map}
    expected_banks = {(ctx, 0): {0} for ctx in slots_map}

    tracemalloc.start()
    try:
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
      ex_rep = verify_kloop_preload_slices(
        cap_dir,
        launch,
        report,
        expected_k=256,
        expected_slice_k=32,
        expected_tn=16,
        expected_tk=2,
        require_dual_overlap=is_dual,
      )
      _cur_mem, peak_mem = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()

    tracemalloc_peaks[name] = peak_mem
    reports[name] = report
    ex3_reports[name] = ex_rep

    assert report["verdict"] == "PASS"
    assert report["executed_slots"]["by_context"] == {f"ctx{c}": s for c, s in sorted(slots_map.items())}
    for ctx, slot in slots_map.items():
      meta = report["executed_slots"]["by_owner"][f"ctx{ctx}_gen0"]
      assert meta["slot"] == slot
      assert meta["slot_address"] == (0x0 if slot == "A" else 0x1000)

    assert ex_rep["kloop_preload_verified"] is True
    assert ex_rep["substitutes_for_triple_lmd"] is False
    for ctx in slots_map:
      assert ex_rep["adjacent_lm_edges_by_owner_chain"][f"ctx{ctx}_gen0_c0"] >= 1
      assert ex_rep["adjacent_lm_edges_by_owner_chain"][f"ctx{ctx}_gen0_c1"] >= 1
    if is_dual:
      assert ex_rep["all_active_instances"] == [0, 1, 2, 3]
    else:
      assert len(ex_rep["all_active_instances"]) == 2

    # W1 last_use conservation
    w1_rows = _read_w1_rows(cap_dir, report)
    lu_res = check_v4_last_use_quota(w1_rows, instances=4, require_early_overlap=False)
    assert len(lu_res["tile_lu_commits"]) == len(slots_map)
    assert len(lu_res["group_lu_acks"]) == len(slots_map)
    assert lu_res["max_reserved_pairs"] == 2 * len(slots_map)

    # Unpack Y via adapter and verify exact logical equality + single==dual invariance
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
      else:
        assert uy.logical_bytes == single_outputs[ctx]
        assert f_tup == single_flags[ctx]

  # --- Plan §6.2(2)-(3) Full-Window Streaming Memory & Resource Telemetry (`non_streaming_oom`) ---
  dual_rep = reports["dual"]
  dual_ex = ex3_reports["dual"]
  edges_bytes = dual_ex["streams"]["edges.jsonl"]["bytes"]
  edges_lines = dual_ex["streams"]["edges.jsonl"]["lines"]
  boundary_bytes = (root / "dual/capture/passive/boundary.json").stat().st_size
  dual_last_edge = int(dual_rep["probe_bundle"]["last_edge"])
  dual_peak = tracemalloc_peaks["dual"]
  ctx0_peak = tracemalloc_peaks["ctx0"]

  assert edges_bytes > 4 * 1024 * 1024, f"unexpectedly tiny Ex3 dual edges.jsonl ({edges_bytes} B)"
  assert dual_peak < 16 * 1024 * 1024, f"non_streaming_oom: dual tracemalloc peak {dual_peak} >= 16 MiB"
  assert dual_peak < edges_bytes // 4, (
    f"non_streaming_oom: dual tracemalloc peak {dual_peak} >= edges_bytes/4 ({edges_bytes // 4})"
  )
  assert dual_peak < 3 * max(ctx0_peak, 1024 * 1024), (
    f"non_streaming_oom: dual peak {dual_peak} grew non-O(1) vs ctx0 peak {ctx0_peak}"
  )
  assert dual_last_edge < _EX3_MAX_CYCLES // 2, f"Ex3 dual last_edge {dual_last_edge} too close to cap"
  assert boundary_bytes < 32 * 1024 * 1024, f"Ex3 dual boundary.json {boundary_bytes} B close to 64 MiB"

  res_payload = (
    json.dumps(
      {
        "schema": "cn_v4_ex3_dual_resources/v1",
        "max_cycles_budget": _EX3_MAX_CYCLES,
        "dual_last_edge": dual_last_edge,
        "edges_jsonl_lines": edges_lines,
        "edges_jsonl_bytes": edges_bytes,
        "boundary_json_bytes": boundary_bytes,
        "tracemalloc_peak_bytes": tracemalloc_peaks,
        "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "adjacent_lm_edges_by_mode": {
          m: ex3_reports[m]["adjacent_lm_edges_by_owner_chain"] for m in ex3_reports
        },
        "dual_overlap": dual_ex["dual_overlap"],
        "streams": dual_ex["streams"],
      },
      indent=2,
    )
    + "\n"
  )
  (root / "ex3_dual_resources.json").write_text(res_payload, encoding="utf-8")
  env_res_out = os.environ.get("CN_EX3_RESOURCES_OUT")
  if env_res_out:
    res_out = Path(env_res_out)
    res_out.parent.mkdir(parents=True, exist_ok=True)
    res_out.write_text(res_payload, encoding="utf-8")

  # --- Ex3 Traceability Counterexamples (all with explicit verdict + semantic match=) ---
  ctx0_dir = root / "ctx0/capture"
  ctx1_dir = root / "ctx1/capture"
  dual_dir = root / "dual/capture"
  dual_scen = root / "dual/scenario.yaml"
  lib, _ = _v4_lib_and_receipt(4)
  dual_oracle = lambda _r: {0: make_expected({"Y": y0_phys}, led0), 1: make_expected({"Y": y1_phys}, led1)}

  # K1: zero_adjacent_slice_LM_overlap (strip L events on rows that also have compute on ctx0 -> FAIL)
  no_lm = root / "neg_zero_lm"

  def _strip_lm_rows(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if "L" in obj and "compute" in obj and obj.get("L") and obj.get("compute"):
      obj = dict(obj)
      obj["L"] = []
    return obj

  _rewrite_edges_jsonl(ctx0_dir, no_lm, _strip_lm_rows)
  with pytest.raises(CaptureError, match=r"zero adjacent-slice L\(j\+1\) & M\(j\)") as k1:
    verify_kloop_preload_slices(no_lm, launches["ctx0"], reports["ctx0"])
  assert k1.value.verdict == "FAIL"

  # K2a: wrong_slice_k_order (intra-slice swap step 1 <-> step 2 in slice 0, keeping group parity -> FAIL)
  bad_k_intra = root / "neg_wrong_k_intra"

  def _swap_intra_step(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if obj.get("operand"):
      new_ops = []
      changed = False
      for op in obj["operand"]:
        frag = op.get("fragment")
        if (
          op.get("stage") == "consume"
          and op.get("block") == 0
          and isinstance(frag, dict)
          and frag.get("slice_index") == 0
        ):
          st = op.get("step")
          if st in (1, 2):
            op = dict(op, step=2 if st == 1 else 1)
            changed = True
        new_ops.append(op)
      if changed:
        obj = dict(obj, operand=new_ops)
    return obj

  _rewrite_edges_jsonl(ctx1_dir, bad_k_intra, _swap_intra_step)
  with pytest.raises(CaptureError, match=r"non-monotonic slice/K order") as k2a:
    verify_kloop_preload_slices(bad_k_intra, launches["ctx1"], reports["ctx1"])
  assert k2a.value.verdict == "FAIL"

  # K2b: wrong_slice_k_order (same-parity cross-slice swap slice 0 <-> slice 2 -> FAIL)
  bad_k_cross = root / "neg_wrong_k_cross"

  def _swap_cross_slice(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if obj.get("operand"):
      new_ops = []
      changed = False
      for op in obj["operand"]:
        frag = op.get("fragment")
        if op.get("stage") == "consume" and op.get("block") == 0 and isinstance(frag, dict):
          sl = frag.get("slice_index")
          if sl in (0, 2):
            op = dict(op, fragment=dict(frag, slice_index=2 if sl == 0 else 0))
            changed = True
        new_ops.append(op)
      if changed:
        obj = dict(obj, operand=new_ops)
    return obj

  _rewrite_edges_jsonl(ctx1_dir, bad_k_cross, _swap_cross_slice)
  with pytest.raises(CaptureError, match=r"non-monotonic slice/K order") as k2b:
    verify_kloop_preload_slices(bad_k_cross, launches["ctx1"], reports["ctx1"])
  assert k2b.value.verdict == "FAIL"

  # K3: slot_b_preload_pc_mismatch & wrong_slot_relocation
  with pytest.raises(CaptureError, match=r"slot") as k3_slot:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      ctx1_dir,
      oracle=lambda _r: {1: make_expected({"Y": y1_phys}, led1)},
      expected_slots_by_owner={(1, 0): "A"},
    )
  assert k3_slot.value.verdict == "FAIL"

  def _thaw(obj: Any) -> Any:
    if isinstance(obj, Mapping):
      return {k: _thaw(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
      return [_thaw(v) for v in obj]
    return obj

  ctx1_pkgs = launches["ctx1"].program.release.packages
  bad_pkgs = {s: SimpleNamespace(view=_thaw(ctx1_pkgs[s].view)) for s in ("A", "B")}
  bad_pkgs["B"].view["binding_manifest"]["kernels"][0]["setup_policy"]["chains"][0]["load_a_begin"] += 4
  bad_launch = SimpleNamespace(
    plan=launches["ctx1"].plan, program=SimpleNamespace(release=SimpleNamespace(packages=bad_pkgs))
  )
  with pytest.raises(CaptureError, match=r"slot B chain 0 side a: preload PC bounds") as k3_pc:
    verify_preload_slot_markers(cast(Any, bad_launch))
  assert k3_pc.value.verdict == "FAIL"

  # K4a: dropped_tail_edge_row (drop final 1 line = missing trailer -> INCOMPLETE)
  drop_trailer = root / "neg_drop_tail_line"
  shutil.copytree(ctx1_dir, drop_trailer)
  ep_a = drop_trailer / "passive/edges.jsonl"
  raw_lines = ep_a.read_bytes().splitlines(keepends=True)
  ep_a.write_bytes(b"".join(raw_lines[:-1]))
  with pytest.raises(CaptureError, match=r"missing, truncated or oversized JSONL record") as k4a:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      drop_trailer,
      oracle=lambda _r: {1: make_expected({"Y": y1_phys}, led1)},
    )
  assert k4a.value.verdict == "INCOMPLETE"

  # K4b: dropped_tail_edge_row (drop final data row before trailer -> INCOMPLETE)
  drop_data = root / "neg_drop_tail_data"
  shutil.copytree(ctx1_dir, drop_data)
  ep_b = drop_data / "passive/edges.jsonl"
  ep_b.write_bytes(b"".join([*raw_lines[:-2], raw_lines[-1]]))
  with pytest.raises(CaptureError, match=r"early trailer or overflow") as k4b:
    check_v4_general_run(
      root / "ctx1/scenario.yaml",
      _CFG_N4,
      lib,
      drop_data,
      oracle=lambda _r: {1: make_expected({"Y": y1_phys}, led1)},
    )
  assert k4b.value.verdict == "INCOMPLETE"

  # K5: truncated_edges_jsonl on Ex3 dual (mid-stream truncation -> INCOMPLETE)
  trunc_dual = root / "neg_trunc_dual"
  shutil.copytree(dual_dir, trunc_dual)
  ep_d = trunc_dual / "passive/edges.jsonl"
  full_size = ep_d.stat().st_size
  with ep_d.open("r+b") as fh:
    fh.truncate(full_size // 2)
  with pytest.raises(
    CaptureError, match=r"missing, truncated or oversized JSONL record|malformed UTF-8 JSONL record"
  ) as k5:
    check_v4_general_run(dual_scen, _CFG_N4, lib, trunc_dual, oracle=dual_oracle)
  assert k5.value.verdict == "INCOMPLETE"

  # K6a: cross_context_operand_group_overwrite on Ex3 dual (tamper L owner on ctx0 instance to ctx1 -> FAIL)
  cross_ov = root / "neg_cross_ctx_group"
  tampered_cross = [False]

  def _tamper_cross_owner(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if (
      not tampered_cross[0]
      and obj.get("L")
      and isinstance(obj.get("owner"), dict)
      and obj["owner"].get("ctx_slot") == 0
    ):
      new_l = list(obj["L"])
      new_l[0] = dict(new_l[0], ctx_slot=1)
      tampered_cross[0] = True
      return dict(obj, L=new_l)
    return obj

  _rewrite_edges_jsonl(dual_dir, cross_ov, _tamper_cross_owner)
  assert tampered_cross[0]
  with pytest.raises(CaptureError, match=r"cross-context operand group overwrite") as k6a:
    verify_kloop_preload_slices(cross_ov, launches["dual"], reports["dual"], require_dual_overlap=True)
  assert k6a.value.verdict == "FAIL"

  # K6b: premature live-group overwrite (delay slice 0 release past slice 2 first L -> FAIL)
  prem_ov = root / "neg_premature_live_group"
  # Locate slice 2's first L edge on ctx0 chain 0 so we can shift slice 0's release past it
  sl2_first_l_edge: int | None = None
  with (ctx0_dir / "passive/edges.jsonl").open("r", encoding="utf-8") as rfh:
    for ln in rfh:
      obj = json.loads(ln)
      for item in obj.get("L") or ():
        frag = item.get("fragment")
        if item.get("block") == 0 and isinstance(frag, dict) and frag.get("slice_index") == 2:
          sl2_first_l_edge = int(obj["edge"])
          break
      if sl2_first_l_edge is not None:
        break
  assert sl2_first_l_edge is not None
  rel_captured: list[dict[str, Any] | None] = [None]
  rel_inst: list[int | None] = [None]
  rel_injected = [False]

  def _delay_sl0_release(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if "operand" in obj and obj["operand"] and rel_captured[0] is None:
      kept = []
      for op in obj["operand"]:
        frag = op.get("fragment")
        if (
          op.get("stage") == "release"
          and op.get("block") == 0
          and isinstance(frag, dict)
          and frag.get("slice_index") == 0
        ):
          rel_captured[0] = op
          rel_inst[0] = int(obj["instance"])
          continue
        kept.append(op)
      if rel_captured[0] is not None:
        return dict(obj, operand=kept)
    if (
      rel_captured[0] is not None
      and not rel_injected[0]
      and obj.get("edge") == sl2_first_l_edge
      and obj.get("instance") == rel_inst[0]
    ):
      rel_injected[0] = True
      ops = list(obj.get("operand") or [])
      ops.append(rel_captured[0])
      return dict(obj, operand=ops)
    return obj

  _rewrite_edges_jsonl(ctx0_dir, prem_ov, _delay_sl0_release)
  assert rel_injected[0]
  with pytest.raises(CaptureError, match=r"premature live-group overwrite") as k6b:
    verify_kloop_preload_slices(prem_ov, launches["ctx0"], reports["ctx0"])
  assert k6b.value.verdict == "FAIL"


# ---------------------------------------------------------------------------
# 2. Ex3 Controls: Serial Non-Preload (`source: vrf`) & Inverted `first_group=1`
# ---------------------------------------------------------------------------


_SERIAL_VRF_K256_ASM = """\
#include "cu_n4_common.inc"

.macro EX3S_STEP_ODD
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
.endm

.macro EX3S_STEP_EVEN
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
.endm

CU_V4_ENTRY _tmp_ex3_serial_vrf
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1

  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,8192
  CU_V4_ADD_A0 a1,16384

  /* Pair 0: load Even, issue Pair 0, prime Pair 1 into Odd. */
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24

  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_LOAD_TK2 a1,v26,v30

  /* Pairs 1..126 (63 odd/even iterations = 126 TK2 pairs; Pair 127 ends resident in Odd). */
  li t3,63
.Lk_ex3s:
  EX3S_STEP_ODD
  EX3S_STEP_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk_ex3s

  /* Pair 127 */
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26

  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,24576
  CU_V4_DRAIN_CHAIN 1,5,25088
  CN_WAIT 3
  CN_WAIT 4
  CU_V4_FINISH 5
"""


@requires_v4_builds
def test_ex3_kloop_serial_non_preload_and_first_group1_controls() -> None:
  root = _fresh_dir("ex3_controls_suite")
  (a0_log, b0_log), _ = _ex3_dual_inputs()
  pa0, pb0 = pack_a(a0_log, m=16, k=256, tensor_name="A0"), pack_b(b0_log, k=256, n=32, tensor_name="B0")

  led0 = OracleLedger()
  y0_log_ref = eval_logical_matmul_bf16(
    a0_log, b0_log, m=16, n=32, k=256, tk_schedule=(2,) * 128, ledger=led0
  )
  y0_phys = pack_y(y0_log_ref, m=16, n=32).physical_bytes

  # --- Control A: Serial Non-Preload (`source: vrf`, K=256, 131,072 MACs, 0 L/M overlap) ---
  base_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  serial_stem = "_tmp_ex3_serial_vrf"
  mlir_src = (
    (H / "kernels/library/cu/cu_n4_matmul_kloop.mlir")
    .read_text(encoding="utf-8")
    .replace("@cu_n4_matmul_kloop", f"@{serial_stem}")
  )
  serial_doc = copy.deepcopy(base_doc)
  serial_doc["kernel"] = serial_stem
  serial_doc["assembly"] = serial_stem
  serial_doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-KLOOP-SERIAL"
  serial_doc["manifest_kernel"]["source_node"] = serial_stem
  serial_doc["manifest_kernel"]["setup_policy"]["chains"] = [
    {
      "phase": 0,
      "source": "vrf",
      "family": "reference",
      "m": 16,
      "n": 16,
      "k": 256,
      "m_mask": 65535,
      "n_mask": 65535,
    },
    {
      "phase": 0,
      "source": "vrf",
      "family": "reference",
      "m": 16,
      "n": 16,
      "k": 256,
      "m_mask": 65535,
      "n_mask": 65535,
    },
  ]
  serial_rel, _, _ = _build_custom_v4_release(
    root, serial_stem, mlir_src, _SERIAL_VRF_K256_ASM, serial_doc, 4
  )

  s_cap, s_launch, s_scen, lib = _write_and_run_v4_pair(
    run_dir=root / "serial_ctx0",
    release_dir=serial_rel,
    mode="ctx0",
    slots_by_context={0: "A"},
    inputs_by_name={"A": pa0.physical_bytes, "B": pb0.physical_bytes},
    profile_id="ex3_serial_vrf_control",
  )
  s_rep = check_v4_general_run(
    s_scen,
    _CFG_N4,
    lib,
    s_cap,
    oracle=lambda _r: {0: make_expected({"Y": y0_phys}, led0)},
    expected_chain_macs_by_owner={(0, 0): {0: 65536, 1: 65536}},
    expected_seed_count_by_owner={(0, 0): 2},
    expected_reused_banks_by_owner={(0, 0): {0}},
    forbid_intermediate_l2_writes=True,
  )
  assert s_rep["verdict"] == "PASS"
  s_check = verify_kloop_serial_control(s_cap, s_launch, s_rep, expected_k=256)
  assert s_check["serial_control_verified"] is True
  assert s_check["l_events"] == 0 and s_check["same_chain_lm_edges"] == 0
  assert unpack_y((s_cap / "passive/ctx0_Y.bin").read_bytes(), m=16, n=32).logical_bytes == y0_log_ref

  # Negative `serial_control_nonzero_overlap` / `serial_control_shows_preload_overlap` (FAIL!)
  bad_serial_rep = copy.deepcopy(s_rep)
  bad_serial_rep["streaming_edges"]["operand_groups"]["same_chain_lm_edges"] = 1
  with pytest.raises(CaptureError, match=r"serial control observed non-zero same_chain_lm_edges") as sc1:
    verify_kloop_serial_control(s_cap, s_launch, bad_serial_rep, expected_k=256)
  assert sc1.value.verdict == "FAIL"

  bad_serial_edges = root / "neg_serial_preload_l"
  injected_l = [False]

  def _inject_l_serial(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if not injected_l[0] and obj.get("compute"):
      injected_l[0] = True
      return dict(obj, L=[{"block": 0, "operand_group": 0, "ctx_slot": 0, "ctx_generation": 0}])
    return obj

  _rewrite_edges_jsonl(s_cap, bad_serial_edges, _inject_l_serial)
  assert injected_l[0]
  with pytest.raises(CaptureError, match=r"forbidden preload L event in serial control") as sc2:
    verify_kloop_serial_control(bad_serial_edges, s_launch, s_rep, expected_k=256)
  assert sc2.value.verdict == "FAIL"

  # --- Control B: Inverted `first_group=1` Live RTL Control (`repair_p1_03_independent_first_group`) ---
  fg1_doc = copy.deepcopy(base_doc)
  fg1_doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-KLOOP-FG1"
  fg1_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
  fg1_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 1
  fg1_rel = _package_binding(fg1_doc, root / "rel_fg1")

  fg_cap, fg_launch, fg_scen, lib = _write_and_run_v4_pair(
    run_dir=root / "fg1_ctx0",
    release_dir=fg1_rel,
    mode="ctx0",
    slots_by_context={0: "A"},
    inputs_by_name={"A": pa0.physical_bytes, "B": pb0.physical_bytes},
    profile_id="ex3_first_group1_control",
  )
  fg_rep = check_v4_general_run(
    fg_scen,
    _CFG_N4,
    lib,
    fg_cap,
    oracle=lambda _r: {0: make_expected({"Y": y0_phys}, led0)},
    expected_chain_macs_by_owner={(0, 0): {0: 65536, 1: 65536}},
    expected_seed_count_by_owner={(0, 0): 2},
    expected_reused_banks_by_owner={(0, 0): {0}},
    forbid_intermediate_l2_writes=True,
  )
  assert fg_rep["verdict"] == "PASS"
  fg_check = verify_kloop_preload_slices(fg_cap, fg_launch, fg_rep, expected_k=256)
  assert fg_check["kloop_preload_verified"] is True
  assert fg_check["adjacent_lm_edges_by_owner_chain"]["ctx0_gen0_c0"] >= 1
  assert fg_check["adjacent_lm_edges_by_owner_chain"]["ctx0_gen0_c1"] >= 1
  assert unpack_y((fg_cap / "passive/ctx0_Y.bin").read_bytes(), m=16, n=32).logical_bytes == y0_log_ref

  # Negative `group_forced_to_slice_mod_2`: flip first L row's operand_group back to slice_index % 2 -> FAIL
  bad_fg = root / "neg_group_forced_mod2"
  flipped_fg = [False]

  def _flip_fg(_idx: int, obj: dict[str, Any]) -> dict[str, Any]:
    if not flipped_fg[0] and obj.get("L"):
      new_l = list(obj["L"])
      frag = new_l[0].get("fragment")
      if isinstance(frag, dict):
        new_l[0] = dict(new_l[0], operand_group=int(frag["slice_index"]) & 1)
        flipped_fg[0] = True
        return dict(obj, L=new_l)
    return obj

  _rewrite_edges_jsonl(fg_cap, bad_fg, _flip_fg)
  assert flipped_fg[0]
  with pytest.raises(CaptureError, match=r"operand_group .* != \(first_group=1") as fg_neg:
    verify_kloop_preload_slices(bad_fg, fg_launch, fg_rep, expected_k=256)
  assert fg_neg.value.verdict == "FAIL"
