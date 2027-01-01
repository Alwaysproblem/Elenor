"""Card V4-21 live N=4 RTL acceptance: Ex5 (`cu_n4_matmul_add_matmul`) primary VRF 2-phase 4-chain
fusion, Stage 2 local-PRELOAD control (`gen_ex5_stage2_local_preload_control`), alternate-layout &
alternate-register-allocation control (`gen_matmul_rvv_matmul_alt_layout`), and ALL Ex5 dynamic
traceability counterexamples.

Reuses the synchronized V4-16 `v4_n4` RTL library (`builds_sync/v4_n4/libcn_cosim.so`, zero RTL /
C-ABI / freeze edits).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_ex5_matmul_add_matmul,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_run
from hardware.coral_nexus.verification.checkers.cu_v4_w4_evidence import (
  decode_req_id,
  expected_vec_bank_txn,
  match_scalar_bank_txn,
  parse_full_owner,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import FALU_CVT, FALU_FMA
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  pack_a,
  pack_b,
  pack_d,
  pack_w,
  pack_y,
  unpack_y,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  eval_logical_matmul_add_matmul_bf16,
  make_expected,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_launch import V4Launch, prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_ex5_matmul_add_matmul_package import (
  _ex5_alt_layout_asm,
  _ex5_alt_layout_binding,
  _ex5_alt_layout_mlir,
  _ex5_dual_inputs,
  _ex5_stage2_preload_asm,
  _ex5_stage2_preload_binding,
  _ex5_stage2_preload_mlir,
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

V4_21_OUT_ROOT = Path(
  os.environ.get("CN_PYTEST_LIVE_ROOT", str(Path(tempfile.gettempdir()) / f"cn_v4_21_live_{os.getpid()}"))
)
_EX5_MAX_CYCLES = 200000


def _cfg_n4() -> dict[str, Any]:
  return yaml.safe_load(_CFG_N4.read_bytes())


def _run_v4_scenario(
  work: Path,
  release_dir: Path,
  *,
  mode: str,
  slots_by_context: Mapping[int, str],
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
  profile_id: str,
  max_cycles: int = _EX5_MAX_CYCLES,
) -> tuple[Path, V4Launch, Path, Path]:
  lib_path, receipt_sha = _v4_lib_and_receipt(4)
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
      flat_name = f"{prefix}{name}"
      p = in_dir / f"{flat_name}.bin"
      p.write_bytes(payload)
      inputs_spec[flat_name] = {
        "path": p.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(payload).hexdigest(),
      }

  scen: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target": "cu_c2_n4",
    "release": release_dir.relative_to(REPO_ROOT).as_posix(),
    "receipt_sha256": receipt_sha,
    "program_epoch": 1,
    "mode": mode,
    "pins": pins,
    "slots_by_context": {int(c): slots_by_context[c] for c in pins},
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(4, include_rvv=True),
    "oracle_profile": {"id": profile_id, "numeric_profile": "w3_bf16_fp32_rod_v1"},
    "witness": None,
  }
  scen_path = work / "scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  rc = native_cu.run_v4_scenario(scen, scen_path, _CFG_N4, lib_path, 1, cap_dir)
  assert rc == 1, f"oracle-free run_v4_scenario must return EXIT_FAIL=1, got {rc}"
  launch = prepare_v4_launch(scen, scen_path, _CFG_N4, lib_path, mask=1)
  return cap_dir, launch, scen_path, lib_path


def _read_measured_flags(cap_dir: Path, ctx: int) -> tuple[int, int]:
  """Read actual DUT-measured (vme_flags, rvv_flags) from normal/window.json."""
  win = json.loads((cap_dir / "normal/window.json").read_text(encoding="utf-8"))
  hits = [r for r in win["flags"] if int(r["ctx_slot"]) == ctx]
  assert len(hits) == 1, f"expected 1 flag record for ctx {ctx}, got {hits}"
  return int(hits[0]["vme"]), int(hits[0]["rvv"])


def _clone_capture(src: Path, dst: Path) -> Path:
  if dst.exists():
    shutil.rmtree(dst)
  shutil.copytree(src, dst)
  return dst


def _mutate_jsonl_file(path: Path, transform: Callable[[list[str]], list[str]]) -> None:
  lines = path.read_text(encoding="utf-8").splitlines()
  new_lines = transform(lines)
  path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _update_stream_trailer_and_request(cap_dir: Path, stream_name: str, new_lines: list[str]) -> None:
  """Update a V4 probe JSONL stream's monotonic edge order, seq numbers, and trailer record count."""
  _write_probe_rows(
    cap_dir, stream_name, new_lines[0], [json.loads(s) for s in new_lines[1:-1]], json.loads(new_lines[-1])
  )


def _write_probe_rows(
  cap_dir: Path, stream_name: str, header: str, body_objs: list[dict[str, Any]], trl: dict[str, Any]
) -> None:
  path = cap_dir / "passive/probe" / f"{stream_name}.jsonl"
  if stream_name != "w1_budget":
    body_objs.sort(key=lambda r: int(r["edge"]))
  trl["records"] = len(body_objs)
  with path.open("w", encoding="utf-8") as out:
    print(header, file=out)
    for idx, row in enumerate(body_objs):
      row["seq"] = idx
      print(json.dumps(row, separators=(",", ":")), file=out)
    print(json.dumps(trl, separators=(",", ":")), file=out)


@contextmanager
def _edit_probe(cap: Path, name: str = "w4_payload") -> Iterator[list[dict[str, Any]]]:
  with (cap / f"passive/probe/{name}.jsonl").open(encoding="utf-8") as src:
    header = next(src).rstrip("\n")
    rows = [json.loads(s) for s in src]
  trailer = rows.pop()
  yield rows
  _write_probe_rows(cap, name, header, rows, trailer)


def _scalar_store(
  rows: list[dict[str, Any]], req: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
  """Find the physical write, visibility and response for one aligned Ex5 scalar store."""
  owner = parse_full_owner(req["owner"], "scalar_req")
  seq, _ = decode_req_id(int(req["req_id"], 16))
  write, visible, rsp = (
    r
    for r in rows
    if r["owner"] == req["owner"]
    and r["frame_generation"] == req["frame_generation"]
    and (
      (r["path_kind"] == "scalar_rsp" and r["req_id"] == req["req_id"])
      or (
        r["path_kind"] in ("bank_write", "store_visible")
        and match_scalar_bank_txn(int(r["req_id"], 16), owner, seq) is not None
      )
    )
  )
  assert write["path_kind"] == "bank_write" and visible["path_kind"] == "store_visible"
  assert write["req_id"] == visible["req_id"] and visible["addr"] == req["addr"]
  return write, visible, rsp


def _first_vec_read(rows: Iterable[dict[str, Any]], addr: int) -> dict[str, Any]:
  return next(
    r
    for r in rows
    if r["path_kind"] == "vec_req"
    and r["owner"]["ctx_slot"] == 0
    and r["addr"] == addr
    and int(r["byte_enable"], 16) == 0
  )


def _delay_store_until_read(cap: Path, addr: int) -> None:
  """Keep both UCE issues intact; make the last store visible on, not before, the load request."""
  with _edit_probe(cap) as rows:
    read = _first_vec_read(rows, addr & ~31)
    store = next(
      r
      for r in rows
      if r["path_kind"] == "scalar_req"
      and r["owner"] == read["owner"]
      and r["addr"] == addr
      and int(r["byte_enable"], 16) != 0
    )
    write, visible, rsp = _scalar_store(rows, store)
    delay = read["edge"] - visible["edge"]
    assert delay > 0
    for event in (write, visible, rsp):
      event["edge"] += delay


def _pack_ex5_inputs(
  inputs: tuple[bytes, bytes, bytes, bytes],
) -> tuple[dict[str, bytes], dict[str, bytes], OracleLedger]:
  a_log, b_log, d_log, w_log = inputs
  led = OracleLedger()
  res = eval_logical_matmul_add_matmul_bf16(a_log, b_log, d_log, w_log, ledger=led)
  packed = {
    "A": pack_a(a_log, m=16, k=32).physical_bytes,
    "B": pack_b(b_log, k=32, n=32).physical_bytes,
    "D": pack_d(d_log, m=16, n=32).physical_bytes,
    "W": pack_w(w_log, k=32, n=32).physical_bytes,
  }
  inter = {"C": res["C"], "D": d_log, "T": res["T"], "TK": res["TK"], "Y": res["Y"]}
  return packed, inter, led


@requires_v4_builds
def test_ex5_vrf_live_ctx0_ctx1_dual_slot_swap_and_counterexamples() -> None:
  root = V4_21_OUT_ROOT / "ex5_vrf_suite"
  if root.exists():
    shutil.rmtree(root)
  root.mkdir(parents=True)

  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_add_matmul.yaml").read_bytes())
  pkg_dir = root / "pkg_ex5"
  rep = cu_kernel_build.build(binding_doc, _cfg_n4(), pkg_dir)
  assert rep["reload_identical"] is True
  dis = verify_slot_disasm_zero_unknown(pkg_dir)
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  (in0_log, in1_log) = _ex5_dual_inputs()
  packed0, inter0, led0 = _pack_ex5_inputs(in0_log)
  packed1, inter1, led1 = _pack_ex5_inputs(in1_log)
  assert led0.as_tuple() == (FLAG_OF, 0)
  assert led1.as_tuple() == (0, FLAG_NX)

  packed_by_ctx = {0: packed0, 1: packed1}
  inter_by_ctx = {0: inter0, 1: inter1}
  exp_by_ctx = {
    0: make_expected({"Y": pack_y(inter0["Y"], m=16, n=32).physical_bytes}, led0),
    1: make_expected({"Y": pack_y(inter1["Y"], m=16, n=32).physical_bytes}, led1),
  }

  single_y: dict[int, bytes] = {}
  single_flags: dict[int, tuple[int, int]] = {}
  dual_cap: Path | None = None
  dual_launch: V4Launch | None = None
  dual_report: dict[str, Any] | None = None

  for label, mode, slots in (
    ("ctx0", "ctx0", {0: "A"}),
    ("ctx1", "ctx1", {1: "B"}),
    ("dual", "dual", {0: "A", 1: "B"}),
    ("slot_swap", "dual", {0: "B", 1: "A"}),
  ):
    work = root / label
    cap_dir, launch, scen_path, lib_path = _run_v4_scenario(
      work,
      pkg_dir,
      mode=mode,
      slots_by_context=slots,
      inputs_by_ctx=packed_by_ctx,
      profile_id=f"ex5_vrf_{label}",
    )
    pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]

    def _oracle(_raw: Mapping[str, bytes], *, _pins: list[int] = pins) -> dict[int, CuExpected]:
      return {c: exp_by_ctx[c] for c in _pins}

    gen_rep = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib_path,
      cap_dir,
      oracle=_oracle,
      expected_chain_macs_by_owner={(c, 0): {0: 8192, 1: 8192, 2: 8192, 3: 8192} for c in pins},
      expected_seed_count_by_owner={(c, 0): 4 for c in pins},
      expected_slots_by_owner={(c, 0): sl for c, sl in slots.items()},
    )
    assert gen_rep["verdict"] == "PASS"

    ex5_rep = verify_ex5_matmul_add_matmul(
      cap_dir,
      launch,
      gen_rep,
      expected_intermediates_by_ctx=inter_by_ctx,
      stage2_preload=False,
      include_full_tk_table=(label == "dual"),
      require_dual_overlap=(mode == "dual"),
    )
    assert ex5_rep["substitutes_for_four_mac"] is False
    assert ex5_rep["substitutes_for_triple_lmd"] is False
    assert ex5_rep["total_bound_descriptors"] == (10 if mode == "dual" else 5)
    assert ex5_rep["completed_move_txns"] == (10 if mode == "dual" else 5)
    for okey, bmarks in ex5_rep["ex5_tk_bookmarks"].items():
      assert set(bmarks.keys()) == {"(0,0)", "(15,31)", "(0,15)", "(0,16)", "(3,19)"}, okey
    if label == "dual":
      assert len(ex5_rep["ex5_tk_table"]["ctx0_gen0"]) == 512
      assert len(ex5_rep["ex5_tk_table"]["ctx1_gen0"]) == 512

    pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]
    for c in pins:
      y_phys = (cap_dir / f"normal/ctx{c}_Y.bin").read_bytes()
      y_log = unpack_y(y_phys, m=16, n=32).logical_bytes
      assert y_log == inter_by_ctx[c]["Y"]
      meas_flags = _read_measured_flags(cap_dir, c)
      want_flags = led0.as_tuple() if c == 0 else led1.as_tuple()
      assert meas_flags == want_flags
      if mode in ("ctx0", "ctx1"):
        single_y[c] = y_log
        single_flags[c] = meas_flags
      else:
        assert y_log == single_y[c]
        assert meas_flags == single_flags[c]

    if label == "dual":
      dual_cap = cap_dir
      dual_launch = launch
      dual_report = gen_rep

  assert dual_cap is not None and dual_launch is not None and dual_report is not None

  # --- Dynamic Traceability Counterexamples on Real Captured Passive Traces (all verdict == "FAIL") ---
  ce_root = root / "counterexamples"

  # E5-1: wrong_tk_sh_transpose_offset -> identifies exact first wrong (m, k) coordinate!
  ce1 = _clone_capture(dual_cap, ce_root / "e5_1_wrong_tk_sh")
  with _edit_probe(ce1) as rows:
    target_addr = 65536 + 9216 + 32 * 5 + 2 * 3  # (m=3, k=5)
    lane = target_addr & 31
    read = _first_vec_read(rows, target_addr - lane)
    (store,) = (
      r
      for r in rows
      if r["path_kind"] == "scalar_req"
      and r["owner"] == read["owner"]
      and r["addr"] == target_addr
      and int(r["byte_enable"], 16) == 3
    )
    write, _, _ = _scalar_store(rows, store)
    seq, _ = decode_req_id(int(read["req_id"], 16))
    bank_id = expected_vec_bank_txn(parse_full_owner(read["owner"], "vec_req"), seq, 0)
    deliver, rsp = (
      r
      for r in rows
      if r["owner"] == read["owner"]
      and r["frame_generation"] == read["frame_generation"]
      and (
        (r["path_kind"] == "bank_read_deliver" and int(r["req_id"], 16) == bank_id)
        or (r["path_kind"] == "vec_rsp" and r["req_id"] == read["req_id"])
      )
    )
    # A consistent but wrong TK value must reach the transpose oracle, not fail W4 byte parity.
    for event, offset in ((store, 0), (write, lane), (deliver, lane), (rsp, lane)):
      payload = bytearray.fromhex(event["payload_hex"])
      payload[offset] ^= 0xFF
      event["payload_hex"] = payload.hex()
  with pytest.raises(CaptureError, match=r"wrong_tk_sh_transpose_offset at \(m=3, k=5\)") as exc1:
    verify_ex5_matmul_add_matmul(ce1, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc1.value.verdict == "FAIL"

  # E5-2: skipped_vfadd (drop all FALU_FMA pairs from rvv_falu_uop.jsonl, preserving trailer)
  ce2 = _clone_capture(dual_cap, ce_root / "e5_2_skipped_vfadd")

  def _drop_fma(ls: list[str]) -> list[str]:
    kept = [x for x in ls[1:-1] if int(json.loads(x)["uop_type"]) != FALU_FMA]
    assert len(kept) < len(ls) - 2
    trl = json.loads(ls[-1])
    trl["records"] = len(kept)
    return [ls[0], *kept, json.dumps(trl, separators=(",", ":"))]

  _mutate_jsonl_file(ce2 / "passive/probe/rvv_falu_uop.jsonl", _drop_fma)
  with pytest.raises(CaptureError, match="skipped_vfadd") as exc2:
    verify_ex5_matmul_add_matmul(ce2, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc2.value.verdict == "FAIL"

  # E5-3: intermediate_C_T_TK_external_move (mutate outbound submit frame_offset Y -> C=7168)
  ce3 = _clone_capture(dual_cap, ce_root / "e5_3_intermediate_out")
  mfe_lines = (ce3 / "passive/probe/mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()
  mutated = False
  out_m = [mfe_lines[0]]
  for ln in mfe_lines[1:-1]:
    r = json.loads(ln)
    if not mutated and r.get("event_kind") == "submit" and r.get("direction") == "outbound":
      r["frame_offset"] = 7168
      mutated = True
    out_m.append(json.dumps(r, separators=(",", ":")))
  assert mutated
  out_m.append(mfe_lines[-1])
  _update_stream_trailer_and_request(ce3, "mfe_w6", out_m)
  with pytest.raises(CaptureError, match="intermediate_C_T_TK_external_move") as exc3:
    verify_ex5_matmul_add_matmul(ce3, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc3.value.verdict == "FAIL"

  # E5-4: early_w1_release_between_phases / premature_w1_release_mid_ex5
  ce4 = _clone_capture(dual_cap, ce_root / "e5_4_early_w1_release")
  w1_lines = (ce4 / "passive/probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()
  w1_rows = [json.loads(ln) for ln in w1_lines[1:-1]]
  rel0_idx = next(
    i
    for i, r in enumerate(w1_rows)
    if r.get("event_kind") == "tile_phase_release" and int(r["owner"]["ctx_slot"]) == 0
  )
  lu_idx = next(
    i
    for i, r in enumerate(w1_rows)
    if r.get("event_kind") == "tile_matrix_last_use_commit" and int(r["owner"]["ctx_slot"]) == 0
  )
  lu_row = w1_rows.pop(lu_idx)
  lu_row["edge"] = int(w1_rows[rel0_idx]["edge"]) + 1
  w1_rows.insert(rel0_idx + 1, lu_row)
  out_w1 = [w1_lines[0], *(json.dumps(r, separators=(",", ":")) for r in w1_rows), w1_lines[-1]]
  _update_stream_trailer_and_request(ce4, "w1_budget", out_w1)
  with pytest.raises(
    CaptureError, match=r"early_w1_release_between_phases|premature_w1_release_mid_ex5"
  ) as exc4:
    verify_ex5_matmul_add_matmul(ce4, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc4.value.verdict == "FAIL"

  # E5-4b: silent tile-side W1 credit decrement at ctx0 Phase 0 tile_phase_release without last_use_locked=1
  ce4b = _clone_capture(dual_cap, ce_root / "e5_4b_silent_w1_dec")
  w1_lines = (ce4b / "passive/probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()
  out_w1 = [w1_lines[0]]
  mutated = False
  for ln in w1_lines[1:-1]:
    r = json.loads(ln)
    if not mutated and r.get("event_kind") == "tile_phase_release" and int(r["owner"]["ctx_slot"]) == 0:
      r["reserved_pairs"] = 2
      r["free_pairs"] = 2
      r["reserved_terminals"] = 12
      r["free_terminals"] = 4
      mutated = True
    out_w1.append(json.dumps(r, separators=(",", ":")))
  assert mutated
  out_w1.append(w1_lines[-1])
  _update_stream_trailer_and_request(ce4b, "w1_budget", out_w1)
  with pytest.raises(CaptureError, match="early_w1_release_between_phases") as exc4b:
    verify_ex5_matmul_add_matmul(ce4b, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc4b.value.verdict == "FAIL"

  # E5-5: same_phase_reopen_after_stage1_end (mutate ctx0 2nd tile_phase_open ticket_key to match g0)
  ce5 = _clone_capture(dual_cap, ce_root / "e5_5_same_phase_reopen")
  w1_lines = (ce5 / "passive/probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()
  out_w1 = [w1_lines[0]]
  first_g0: str | None = None
  mutated = False
  for ln in w1_lines[1:-1]:
    r = json.loads(ln)
    if r.get("event_kind") == "tile_phase_open" and int(r["owner"]["ctx_slot"]) == 0:
      if first_g0 is None:
        first_g0 = str(r["ticket_key"])
      elif not mutated:
        r["ticket_key"] = first_g0
        mutated = True
    out_w1.append(json.dumps(r, separators=(",", ":")))
  assert mutated
  out_w1.append(w1_lines[-1])
  _update_stream_trailer_and_request(ce5, "w1_budget", out_w1)
  with pytest.raises(CaptureError, match="same_phase_reopen_after_stage1_end") as exc5:
    verify_ex5_matmul_add_matmul(ce5, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc5.value.verdict == "FAIL"

  # E5-6a: move the last Stage 1 WAIT release onto the C read, preserving issue -> request.
  ce6a = _clone_capture(dual_cap, ce_root / "e5_6a_early_c_read")
  with (ce6a / "passive/probe/w4_payload.jsonl").open(encoding="utf-8") as src:
    next(src)
    c_read = _first_vec_read((json.loads(s) for s in src), 65536 + 7168)
  with _edit_probe(ce6a, "mfe_w6") as moves:
    wait = max(
      (
        r
        for r in moves
        if r["event_kind"] == "wait_release"
        and r["owner"] == c_read["owner"]
        and r["edge"] < c_read["edge"]
      ),
      key=lambda r: r["edge"],
    )
    wait["edge"] = c_read["edge"]
  with pytest.raises(CaptureError, match="stage2_read_before_stage1_wait") as exc6a:
    verify_ex5_matmul_add_matmul(ce6a, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc6a.value.verdict == "FAIL"

  # E5-6b: the last TK halfword is not yet visible when its vector read is requested.
  ce6b = _clone_capture(dual_cap, ce_root / "e5_6b_early_tk_read")
  _delay_store_until_read(ce6b, 65536 + 9216 + 1022)
  with pytest.raises(CaptureError, match="stage2_read_before_stage1_wait") as exc6b:
    verify_ex5_matmul_add_matmul(ce6b, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc6b.value.verdict == "FAIL"

  # E5-6c: the final sw of the first wide line races its vle32.v.
  ce6c = _clone_capture(dual_cap, ce_root / "e5_6c_sw_vle32_stale")
  _delay_store_until_read(ce6c, 65536 + 10240 + 28)
  with pytest.raises(CaptureError, match="sw_vle32_stale_read") as exc6c:
    verify_ex5_matmul_add_matmul(ce6c, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc6c.value.verdict == "FAIL"

  # E5-6d: elided_intermediate_narrow_rne (drop mid-phase FALU_CVT band in rvv_falu_uop.jsonl)
  ce6d = _clone_capture(dual_cap, ce_root / "e5_6d_elided_cvt")
  w1_ref = [
    json.loads(ln)
    for ln in (dual_cap / "passive/probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]
  ]
  ctx0_r0 = next(
    int(r["edge"])
    for r in w1_ref
    if r.get("event_kind") == "tile_phase_release" and int(r["owner"]["ctx_slot"]) == 0
  )
  ctx0_o1 = [
    int(r["edge"])
    for r in w1_ref
    if r.get("event_kind") == "tile_phase_open" and int(r["owner"]["ctx_slot"]) == 0
  ][1]

  def _drop_mid_cvt(ls: list[str]) -> list[str]:
    kept: list[str] = []
    for x in ls[1:-1]:
      row = json.loads(x)
      if (
        int(row["ctx_slot"]) == 0
        and int(row["uop_type"]) == FALU_CVT
        and ctx0_r0 < int(row["edge"]) < ctx0_o1
      ):
        continue
      kept.append(x)
    assert len(kept) < len(ls) - 2
    trl = json.loads(ls[-1])
    trl["records"] = len(kept)
    return [ls[0], *kept, json.dumps(trl, separators=(",", ":"))]

  _mutate_jsonl_file(ce6d / "passive/probe/rvv_falu_uop.jsonl", _drop_mid_cvt)
  with pytest.raises(CaptureError, match=r"FALU_CVT total/split") as exc6d:
    verify_ex5_matmul_add_matmul(ce6d, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc6d.value.verdict == "FAIL"

  # E5-7: cross_context_tk_or_descriptor_aliasing (duplicate L2 backing_id across ctx0 and ctx1)
  ce7 = _clone_capture(dual_cap, ce_root / "e5_7_desc_alias")
  svc_path = ce7 / "passive/services.json"
  svc = json.loads(svc_path.read_text(encoding="utf-8"))
  svc["private_l2"][5]["backing_id"] = svc["private_l2"][0]["backing_id"]
  svc_path.write_text(json.dumps(svc, indent=2) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match="cross_context_tk_or_descriptor_aliasing") as exc7:
    verify_ex5_matmul_add_matmul(ce7, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc7.value.verdict == "FAIL"

  # E5-8a: ten_descriptor_mfe_overflow (2 concurrent in-flight inbound MOVEs for ctx0)
  ce8a = _clone_capture(dual_cap, ce_root / "e5_8a_concurrent_in")
  mfe_lines = (ce8a / "passive/probe/mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()
  sub_idx = [
    i
    for i, ln in enumerate(mfe_lines[1:-1], start=1)
    if json.loads(ln).get("event_kind") == "submit"
    and json.loads(ln).get("direction") == "inbound"
    and int(json.loads(ln)["owner"]["ctx_slot"]) == 0
  ]
  assert len(sub_idx) == 4
  # Duplicate 2nd inbound submit immediately after 1st inbound submit (before 1st completes).
  dup_row = json.loads(mfe_lines[sub_idx[1]])
  dup_row["edge"] = int(json.loads(mfe_lines[sub_idx[0]])["edge"])
  out_m = [
    *mfe_lines[: sub_idx[0] + 1],
    json.dumps(dup_row, separators=(",", ":")),
    *mfe_lines[sub_idx[0] + 1 :],
  ]
  _update_stream_trailer_and_request(ce8a, "mfe_w6", out_m)
  with pytest.raises(CaptureError, match="ten_descriptor_mfe_overflow") as exc8a:
    verify_ex5_matmul_add_matmul(ce8a, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc8a.value.verdict == "FAIL"

  # E5-8b: ten_descriptor_mfe_overflow (extra 6th MOVE descriptor on ctx0 -> 11 total)
  ce8b = _clone_capture(dual_cap, ce_root / "e5_8b_extra_desc")
  bnd_path = ce8b / "passive/boundary.json"
  bnd = json.loads(bnd_path.read_text(encoding="utf-8"))
  for m in bnd["messages"]:
    if m.get("type") == "TASK_BIND" and int(m["fields"]["ctx_slot"]) == 0:
      m["fields"]["desc_count"] = 6
      break
  bnd_path.write_text(json.dumps(bnd, indent=2) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match="ten_descriptor_mfe_overflow") as exc8b:
    verify_ex5_matmul_add_matmul(ce8b, dual_launch, dual_report, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc8b.value.verdict == "FAIL"


@requires_v4_builds
def test_ex5_stage2_local_preload_and_alt_layout_live_controls() -> None:
  root = V4_21_OUT_ROOT / "ex5_controls"
  if root.exists():
    shutil.rmtree(root)
  root.mkdir(parents=True)

  (in0_log, in1_log) = _ex5_dual_inputs()
  packed0, inter0, led0 = _pack_ex5_inputs(in0_log)
  packed1, inter1, led1 = _pack_ex5_inputs(in1_log)
  packed_by_ctx = {0: packed0, 1: packed1}
  inter_by_ctx = {0: inter0, 1: inter1}
  exp_by_ctx = {
    0: make_expected({"Y": pack_y(inter0["Y"], m=16, n=32).physical_bytes}, led0),
    1: make_expected({"Y": pack_y(inter1["Y"], m=16, n=32).physical_bytes}, led1),
  }

  # --- Control A: `gen_ex5_stage2_local_preload_control` (ctx0, ctx1, dual) ---
  rel_p, _, _ = _build_custom_v4_release(
    root / "s2preload_rel",
    "cu_n4_matmul_add_matmul_s2preload",
    _ex5_stage2_preload_mlir(),
    _ex5_stage2_preload_asm(),
    _ex5_stage2_preload_binding(),
    4,
  )
  preload_dual_cap: Path | None = None
  preload_dual_launch: V4Launch | None = None
  preload_dual_rep: dict[str, Any] | None = None

  for label, mode, slots in (
    ("s2p_ctx0", "ctx0", {0: "A"}),
    ("s2p_ctx1", "ctx1", {1: "B"}),
    ("s2p_dual", "dual", {0: "A", 1: "B"}),
  ):
    cap_dir, launch, scen_path, lib_path = _run_v4_scenario(
      root / label,
      rel_p,
      mode=mode,
      slots_by_context=slots,
      inputs_by_ctx=packed_by_ctx,
      profile_id=f"ex5_{label}",
    )
    pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]

    def _oracle_p(_raw: Mapping[str, bytes], *, _pins: list[int] = pins) -> dict[int, CuExpected]:
      return {c: exp_by_ctx[c] for c in _pins}

    gen_rep = check_v4_general_run(
      scen_path,
      _CFG_N4,
      lib_path,
      cap_dir,
      oracle=_oracle_p,
      expected_chain_macs_by_owner={(c, 0): {0: 8192, 1: 8192, 2: 8192, 3: 8192} for c in pins},
      expected_seed_count_by_owner={(c, 0): 4 for c in pins},
      expected_slots_by_owner={(c, 0): sl for c, sl in slots.items()},
    )
    assert gen_rep["verdict"] == "PASS"
    ex5_rep = verify_ex5_matmul_add_matmul(
      cap_dir,
      launch,
      gen_rep,
      expected_intermediates_by_ctx=inter_by_ctx,
      stage2_preload=True,
      require_dual_overlap=(mode == "dual"),
    )
    assert ex5_rep["stage2_preload"] is True
    pins = [0] if mode == "ctx0" else [1] if mode == "ctx1" else [0, 1]
    for c in pins:
      y_log = unpack_y((cap_dir / f"normal/ctx{c}_Y.bin").read_bytes(), m=16, n=32).logical_bytes
      assert y_log == inter_by_ctx[c]["Y"]
      assert _read_measured_flags(cap_dir, c) == (led0.as_tuple() if c == 0 else led1.as_tuple())
    if label == "s2p_dual":
      preload_dual_cap = cap_dir
      preload_dual_launch = launch
      preload_dual_rep = gen_rep

  assert preload_dual_cap is not None and preload_dual_launch is not None and preload_dual_rep is not None

  # Dynamic Control A counterexample 1: `local_tk_and_external_w_producer_confused`
  ce_p1 = _clone_capture(preload_dual_cap, root / "ce_p1_producer_confused")
  w4_lines = (ce_p1 / "passive/probe/w4_payload.jsonl").read_text(encoding="utf-8").splitlines()
  mutated = False
  out_l = [w4_lines[0]]
  for ln in w4_lines[1:-1]:
    r = json.loads(ln)
    if (
      not mutated
      and r.get("path_kind") == "vec_rsp"
      and r.get("producer_kind") == "local_frame"
      and r.get("preload_side") == "A"
    ):
      r["producer_kind"] = "external_move"
      r["move_txn"] = "0x1"
      mutated = True
    out_l.append(json.dumps(r, separators=(",", ":")))
  assert mutated
  out_l.append(w4_lines[-1])
  _update_stream_trailer_and_request(ce_p1, "w4_payload", out_l)
  with pytest.raises(CaptureError, match="local_tk_and_external_w_producer_confused") as exc_p1:
    verify_ex5_matmul_add_matmul(
      ce_p1,
      preload_dual_launch,
      preload_dual_rep,
      expected_intermediates_by_ctx=inter_by_ctx,
      stage2_preload=True,
    )
  assert exc_p1.value.verdict == "FAIL"

  # half_line_missing_marks_ready: remove all four observations for each of the eight missing SHs.
  # R04 must reject the full-width PRELOAD at the first uninitialized byte, not an orphan bank write.
  ce_p2 = _clone_capture(preload_dual_cap, root / "ce_p2_half_line_missing")
  with _edit_probe(ce_p2) as rows:
    tk_base = 65536 + 9216
    read = _first_vec_read(rows, tk_base)
    assert int(read["byte_mask"], 16) == 0xFFFFFFFF
    missing = [
      r
      for r in rows
      if r["path_kind"] == "scalar_req"
      and r["owner"] == read["owner"]
      and int(r["byte_enable"], 16) == 3
      and tk_base + 16 <= r["addr"] < tk_base + 32
    ]
    assert sorted(r["addr"] for r in missing) == list(range(tk_base + 16, tk_base + 32, 2))
    dropped = {r["seq"] for req in missing for r in (req, *_scalar_store(rows, req))}
    assert len(dropped) == 32
    rows[:] = [r for r in rows if r["seq"] not in dropped]
  first_missing = rf"uninitialized or cross-owner/cross-frame read .*cpu_addr={tk_base + 16:#x}\).*ctx=0 "
  with pytest.raises(CaptureError, match=first_missing) as exc_p2:
    verify_ex5_matmul_add_matmul(
      ce_p2,
      preload_dual_launch,
      preload_dual_rep,
      expected_intermediates_by_ctx=inter_by_ctx,
      stage2_preload=True,
    )
  assert exc_p2.value.verdict == "FAIL"

  # --- Control B: `gen_matmul_rvv_matmul_alt_layout` (dual, alt Frame offsets + alt regs, no `wide`) ---
  rel_alt, _, _ = _build_custom_v4_release(
    root / "alt_layout_rel",
    "cu_n4_ex5_alt_layout",
    _ex5_alt_layout_mlir(),
    _ex5_alt_layout_asm(),
    _ex5_alt_layout_binding(),
    4,
  )
  alt_cap, alt_launch, alt_scen, alt_lib = _run_v4_scenario(
    root / "alt_dual",
    rel_alt,
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    inputs_by_ctx=packed_by_ctx,
    profile_id="ex5_alt_dual",
  )

  def _oracle_alt(_raw: Mapping[str, bytes]) -> dict[int, CuExpected]:
    return {0: exp_by_ctx[0], 1: exp_by_ctx[1]}

  alt_gen = check_v4_general_run(
    alt_scen,
    _CFG_N4,
    alt_lib,
    alt_cap,
    oracle=_oracle_alt,
    expected_chain_macs_by_owner={(c, 0): {0: 8192, 1: 8192, 2: 8192, 3: 8192} for c in (0, 1)},
    expected_seed_count_by_owner={(c, 0): 4 for c in (0, 1)},
    expected_slots_by_owner={(0, 0): "A", (1, 0): "B"},
  )
  assert alt_gen["verdict"] == "PASS"
  # Passes cleanly with policy/frame_envelope-derived offsets (zero hardcoded Ex5 offsets!):
  alt_rep = verify_ex5_matmul_add_matmul(
    alt_cap,
    alt_launch,
    alt_gen,
    expected_intermediates_by_ctx=inter_by_ctx,
    stage2_preload=False,
    require_dual_overlap=True,
  )
  assert alt_rep["total_bound_descriptors"] == 10
  for c in (0, 1):
    y_log = unpack_y((alt_cap / f"normal/ctx{c}_Y.bin").read_bytes(), m=16, n=32).logical_bytes
    assert y_log == inter_by_ctx[c]["Y"]
    assert _read_measured_flags(alt_cap, c) == (led0.as_tuple() if c == 0 else led1.as_tuple())

  # Control B counterexample 1: `hardcoded_ex5_frame_offset_or_reg_fails` (passing canonical Ex5 scratch
  # offsets onto alt-layout trace MUST fail!)
  with pytest.raises(CaptureError) as exc_alt1:
    verify_ex5_matmul_add_matmul(
      alt_cap,
      alt_launch,
      alt_gen,
      expected_intermediates_by_ctx=inter_by_ctx,
      frame_offsets={"C": 7168, "T": 8192, "TK": 9216, "wide": 10240},
    )
  assert exc_alt1.value.verdict == "FAIL"

  # Control B counterexample 2: `leaked_intermediate_to_l2`
  ce_alt2 = _clone_capture(alt_cap, root / "ce_alt2_leaked_inter")
  mfe_lines = (ce_alt2 / "passive/probe/mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()
  out_m = [mfe_lines[0]]
  mutated = False
  for ln in mfe_lines[1:-1]:
    r = json.loads(ln)
    if not mutated and r.get("event_kind") == "submit" and r.get("direction") == "outbound":
      r["frame_offset"] = 9216  # alt-layout C
      mutated = True
    out_m.append(json.dumps(r, separators=(",", ":")))
  assert mutated
  out_m.append(mfe_lines[-1])
  _update_stream_trailer_and_request(ce_alt2, "mfe_w6", out_m)
  with pytest.raises(CaptureError, match="intermediate_C_T_TK_external_move") as exc_alt2:
    verify_ex5_matmul_add_matmul(ce_alt2, alt_launch, alt_gen, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc_alt2.value.verdict == "FAIL"

  # Control B counterexample 3: `dropped_fanout_consumer` (drop Chain 3 compute beats from edges.jsonl)
  ce_alt3 = _clone_capture(alt_cap, root / "ce_alt3_dropped_fanout")
  # Remove one Stage 2 Chain 3 `compute` beat from passive/edges.jsonl
  ed_path = ce_alt3 / "passive/edges.jsonl"
  ed_lines = ed_path.read_text(encoding="utf-8").splitlines()
  # Find the last compute row belonging to ctx0 and clear its compute list
  cleared = False
  for i in range(len(ed_lines) - 2, 0, -1):
    r = json.loads(ed_lines[i])
    if r.get("compute") and r.get("owner", {}).get("ctx_slot") == 0:
      r["compute"] = []
      ed_lines[i] = json.dumps(r, separators=(",", ":"))
      cleared = True
      break
  assert cleared
  ed_path.write_text("\n".join(ed_lines) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError, match="dropped_fanout_consumer") as exc_alt3:
    verify_ex5_matmul_add_matmul(ce_alt3, alt_launch, alt_gen, expected_intermediates_by_ctx=inter_by_ctx)
  assert exc_alt3.value.verdict == "FAIL"
