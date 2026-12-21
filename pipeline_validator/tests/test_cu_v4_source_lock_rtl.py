"""Card V4-11 acceptance: unified external/local source-lock authorization,
ordinary-VLE bypass, local byte provenance (scalar + vector + unaligned + split
cross-line + tail), shared local fanout + multi-lock external W (Ex5 ctx0 & dual),
AT-05a dynamic-range same-event_id overlap, live fail-stop negative controls,
first_group=1 live acceptance (wired in V4-12), lossless V4 probe fields, and
O(1)-memory streaming cu_v4_regrade.py verification + tampered-capture rejection."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import shutil
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import (
  cu_execution_check,
  cu_pipeline_check,
  cu_slice_program,
  cu_v4_probe_check,
  cu_v4_regrade,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from pipeline_validator.cosim import abi as cn_abi, cu_exec_abi as cu_exec, cu_plan
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.cu_launch import prepare_v4_launch
from pipeline_validator.cosim.run import REPO_ROOT, run_cosim
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_package_build import _ex5_asm, _ex5_binding, _ex5_mlir

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
V4_BUILD_ROOT = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None

requires_v4_builds = pytest.mark.skipif(
  V4_BUILD_ROOT is None or not (V4_BUILD_ROOT / "v4_n1/libcn_cosim.so").is_file(),
  reason="CN_CU_V4_BUILD_ROOT not set (build v4_n1..4 via CN_BUILD_CU_V4=1 cn build)",
)


def _cfg(n: int) -> dict[str, Any]:
  return yaml.safe_load((H / f"configs/cu_c2_n{n}.yaml").read_bytes())


def _v4_lib_and_receipt(n: int) -> tuple[Path, str]:
  assert V4_BUILD_ROOT is not None
  bdir = V4_BUILD_ROOT / f"v4_n{n}"
  lib = bdir / "libcn_cosim.so"
  meta = bdir / "build_meta.json"
  assert lib.is_file(), f"missing V4 library {lib}"
  assert meta.is_file(), f"missing V4 build receipt {meta}"
  return lib, hashlib.sha256(meta.read_bytes()).hexdigest()


def _repo_rel(path: Path) -> str:
  return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()


def _oracle_imports() -> tuple[Any, Any, Any, Any]:
  oracle_dir = str(H / "verification/oracle")
  if oracle_dir not in sys.path:
    sys.path.insert(0, oracle_dir)
  from bitwise_rvv_fp32 import vfadd_vv, vfncvtbf16_f_f_w
  from bitwise_vme_matmul import vtfmm_tile
  from vme_kernel_scenarios import bf16_bytes

  return vtfmm_tile, vfncvtbf16_f_f_w, vfadd_vv, bf16_bytes


def _bf16_from_f32(val: float) -> int:
  return struct.unpack("<I", struct.pack("<f", val))[0] >> 16


def _make_bf16_matrix(rows: int, cols: int, seed: int) -> bytes:
  vals = []
  for r in range(rows):
    for c in range(cols):
      v = (((r * 7 + c * 3 + seed) % 11) - 5) * 0.25
      vals.append(_bf16_from_f32(v))
  return struct.pack(f"<{len(vals)}H", *vals)


def _matmul_bf16_ref(
  a_bytes: bytes,
  b_bytes: bytes,
  *,
  m: int = 16,
  n: int = 16,
  k: int = 32,
  a_stride: int = 32,
  b_stride: int = 32,
  tk: int = 2,
) -> tuple[bytes, int, int]:
  """Bit-exact Coral NPU VME BF16 matmul + RNE BF16 narrow oracle."""
  vtfmm_tile, vfncvtbf16_f_f_w, _vfadd_vv, bf16_bytes = _oracle_imports()
  acc = ((0,) * 16,) * 16
  vme_flags = 0
  rvv_flags = 0
  for kk in range(0, k, tk):
    a_tile = [[0] * tk for _ in range(16)]
    b_tile = [[0] * tk for _ in range(16)]
    for t in range(tk):
      a_row = struct.unpack_from(f"<{m}H", a_bytes, (kk + t) * a_stride)
      b_row = struct.unpack_from(f"<{n}H", b_bytes, (kk + t) * b_stride)
      for r in range(m):
        a_tile[r][t] = a_row[r]
      for c in range(n):
        b_tile[c][t] = b_row[c]
    res = vtfmm_tile(acc, a_tile, b_tile, tm=m, tn=n, tk=tk)
    acc = res.tile
    vme_flags |= res.fflags_delta
  out_lanes: list[int] = []
  for r in range(m):
    row_fp32 = list(acc[r][:n])
    nr = vfncvtbf16_f_f_w(row_fp32)
    out_lanes.extend(nr.lanes)
    rvv_flags |= nr.fflags_delta
  return bf16_bytes(out_lanes), vme_flags, rvv_flags


def _build_custom_v4_release(
  tmp_path: Path, name: str, mlir_src: str, asm_src: str, binding: dict[str, Any], n: int
) -> tuple[Path, Path, dict[str, Any]]:
  scripts_lib = str(H / "scripts/lib")
  if scripts_lib not in sys.path:
    sys.path.insert(0, scripts_lib)
  builder: Any = importlib.import_module("cu_kernel_build")
  orig_lib = builder.LIB
  lib = tmp_path / f"lib_{name}_n{n}"
  source = lib / "cu"
  shutil.copytree(orig_lib / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(orig_lib / filename, lib / filename)
  (source / f"{name}.mlir").write_text(mlir_src)
  (source / f"{name}.S").write_text(asm_src)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  config = _cfg(n)
  out_dir = tmp_path / f"rel_{name}_n{n}"
  builder.LIB = lib
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


def _run_v4_scenario_raw(
  *,
  work_dir: Path,
  rel_dir: Path,
  n: int,
  mode: str,
  pins: list[int],
  slots_by_context: dict[int, str],
  inputs: dict[str, bytes],
  epoch: int,
  max_cycles: int = 80000,
) -> tuple[int, Path, Path, Path, Path]:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  inp_entries: dict[str, dict[str, str]] = {}
  for key, data in inputs.items():
    p = work_dir / "inputs" / f"{key}.bin"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    inp_entries[key] = {"path": _repo_rel(p), "sha256": hashlib.sha256(data).hexdigest()}
  scenario = {
    "schema": cu_plan.V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": _repo_rel(rel_dir),
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": slots_by_context,
    "inputs": inp_entries,
    "budget": {"max_cycles": max_cycles},
    "capture": cu_plan.default_v4_capture(n, include_rvv=False),
    "oracle_profile": None,
    "witness": None,
  }
  sc_path = work_dir / "scenario.yaml"
  sc_path.write_text(yaml.safe_dump(scenario, sort_keys=False))
  out_dir = work_dir / "run_out"
  rc = run_cosim(
    scenario=sc_path, backend="rtl", rtl_tile_mask=1, config=cfg_path, library=lib, out=out_dir
  )
  return rc, sc_path, cfg_path, lib, out_dir


def _run_v4_scenario(
  *,
  work_dir: Path,
  rel_dir: Path,
  n: int,
  mode: str,
  pins: list[int],
  slots_by_context: dict[int, str],
  inputs: dict[str, bytes],
  epoch: int,
  max_cycles: int = 80000,
) -> tuple[Path, Path, Path, Path]:
  rc, sc_path, cfg_path, lib, out_dir = _run_v4_scenario_raw(
    work_dir=work_dir,
    rel_dir=rel_dir,
    n=n,
    mode=mode,
    pins=pins,
    slots_by_context=slots_by_context,
    inputs=inputs,
    epoch=epoch,
    max_cycles=max_cycles,
  )
  report_path = out_dir / "report.json"
  assert report_path.is_file(), f"run_cosim returned {rc} without report.json"
  rep = json.loads(report_path.read_text())
  assert rep.get("verdict") in ("PASS", "NOT_EVALUATED"), f"run_cosim verdict={rep.get('verdict')} rc={rc}"
  return sc_path, cfg_path, lib, out_dir


# ---------------------------------------------------------------------------
# 1. Host-always unit tests: probe validation, tamper rejection, checker helpers
# ---------------------------------------------------------------------------


def test_v4_11_probe_check_and_helpers_host() -> None:
  # Valid provenance rows pass.
  cu_v4_probe_check._validate_v4_source_lock_fields(
    "w4_payload",
    {
      "producer_kind": "local_frame",
      "source_lock_id": 0,
      "move_txn": "0x0",
      "preload_side": "A",
      "last_reader_close": 1,
    },
    allow_fields=True,
    allow_bypass=True,
  )
  cu_v4_probe_check._validate_v4_source_lock_fields(
    "w4_payload",
    {
      "producer_kind": "external_move",
      "source_lock_id": 1,
      "move_txn": "0x1",
      "preload_side": "B",
      "last_reader_close": 0,
    },
    allow_fields=True,
    allow_bypass=True,
  )
  cu_v4_probe_check._validate_v4_source_lock_fields(
    "w4_payload",
    {
      "producer_kind": "bypass",
      "source_lock_id": None,
      "move_txn": None,
      "preload_side": None,
      "last_reader_close": 0,
    },
    allow_fields=True,
    allow_bypass=True,
  )

  # Invalid provenance combinations must raise CaptureError.
  bad_rows: list[tuple[str, dict[str, Any], bool, bool]] = [
    (
      "w4_payload",
      {"producer_kind": "local_frame", "source_lock_id": 0, "move_txn": "0x1", "preload_side": "A"},
      True,
      True,
    ),
    (
      "w4_payload",
      {"producer_kind": "external_move", "source_lock_id": 0, "move_txn": None, "preload_side": "A"},
      True,
      True,
    ),
    (
      "w4_payload",
      {
        "producer_kind": "external_move",
        "source_lock_id": 0,
        "move_txn": "0x100000000",
        "preload_side": "A",
      },
      True,
      True,
    ),
    (
      "w4_payload",
      {"producer_kind": "bypass", "source_lock_id": 0, "move_txn": None, "preload_side": None},
      True,
      True,
    ),
    (
      "w4_payload",
      {
        "producer_kind": "bypass",
        "source_lock_id": None,
        "move_txn": None,
        "preload_side": None,
        "last_reader_close": 1,
      },
      True,
      True,
    ),
    (
      "stall_and_am",
      {"producer_kind": "bypass", "source_lock_id": None, "move_txn": None, "preload_side": None},
      True,
      False,
    ),
    ("w4_payload", {"producer_kind": "local_frame", "source_lock_id": 0}, True, True),
    (
      "w4_payload",
      {"producer_kind": "local_frame", "source_lock_id": 0, "move_txn": "0x0", "preload_side": "A"},
      False,
      True,
    ),
  ]
  for stream, row, allow_f, allow_b in bad_rows:
    with pytest.raises(CaptureError):
      cu_v4_probe_check._validate_v4_source_lock_fields(
        stream, row, allow_fields=allow_f, allow_bypass=allow_b
      )

  # Checker helpers on Ex5 preload policy.
  ex5_pol = _ex5_binding(stage2_preload=True)["manifest_kernel"]["setup_policy"]
  bindings = cu_slice_program.v4_chain_source_lock_bindings(ex5_pol)
  assert bindings[(2, "A")] == ("local_frame", 0)
  assert bindings[(3, "A")] == ("local_frame", 0)
  assert bindings[(2, "B")][0] == "external_move"
  assert bindings[(3, "B")][0] == "external_move"
  assert bindings[(2, "B")][1] != bindings[(3, "B")][1]

  cu_pipeline_check.v4_validate_preload_provenance(
    ex5_pol, chain=2, side="A", producer_kind="local_frame", source_lock_id=0, move_txn=0
  )
  # BLOCKER-3: MFE txn_id is 0-indexed, so move_txn=0 is legal for external_move!
  ext_lock_id = bindings[(2, "B")][1]
  cu_pipeline_check.v4_validate_preload_provenance(
    ex5_pol,
    chain=2,
    side="B",
    producer_kind="external_move",
    source_lock_id=ext_lock_id,
    move_txn=0,
    observed_inbound_txns={0},
  )
  cu_pipeline_check.v4_validate_preload_provenance(
    ex5_pol, chain=2, side="B", producer_kind="external_move", source_lock_id=ext_lock_id, move_txn=0
  )
  with pytest.raises(CaptureError):
    cu_pipeline_check.v4_validate_preload_provenance(
      ex5_pol,
      chain=2,
      side="B",
      producer_kind="external_move",
      source_lock_id=ext_lock_id,
      move_txn=0,
      observed_inbound_txns={1, 2},
    )
  for bad_txn in (-1, 1 << 32):
    with pytest.raises(CaptureError):
      cu_pipeline_check.v4_validate_preload_provenance(
        ex5_pol,
        chain=2,
        side="B",
        producer_kind="external_move",
        source_lock_id=ext_lock_id,
        move_txn=bad_txn,
      )
  with pytest.raises(CaptureError):
    cu_pipeline_check.v4_validate_preload_provenance(
      ex5_pol, chain=2, side="A", producer_kind="local_frame", source_lock_id=0, move_txn=7
    )
  summary = cu_execution_check.v4_source_lock_summary(ex5_pol)
  assert summary == {
    "total_locks": 3,
    "external_move_locks": 2,
    "local_frame_locks": 1,
    "expected_reads_total": 128,
  }


# ---------------------------------------------------------------------------
# 2. Local A + External B + Ordinary VLE at live external lock address (N=1 & N=4, Slot A & B)
# ---------------------------------------------------------------------------


def _local_a_ext_b_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<32x16xbf16>,
      %bb : !nest.l2_buffer<32x16xbf16>,
      %yy : !nest.l2_buffer<16x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 4096> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.l2_view<16x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %y = tile.alloc shape = [16, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16x16xbf16>
    %al = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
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
      %A : !nest.global_memref<32x16xbf16>,
      %B : !nest.global_memref<32x16xbf16>,
      %Y : !nest.global_memref<16x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.global_view<16x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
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


def _local_a_ext_b_asm(
  name: str,
  *,
  use_selector: bool,
  skip_last_bytes: bool = False,
  foreign_pc_clobber: bool = False,
  move_clobber: bool = False,
) -> str:
  sel0 = "  CU_SELECT 0\n" if use_selector else ""
  sel1 = "  CU_SELECT 1\n" if use_selector else ""
  sel2 = "  CU_SELECT 2\n" if use_selector else ""
  copy_iters = 31 if skip_last_bytes else 32
  foreign_snippet = (
    """
  /* Foreign writer PC strictly outside __cn_view_begin_3..__cn_view_end_3 (authorized by view 5)! */
  li t0,3072
  add t0,a0,t0
__cn_view_begin_5:
  sh x0,0(t0)
__cn_view_end_5:
"""
    if foreign_pc_clobber
    else ""
  )
  move_clobber_snippet = (
    """
  /* Inbound MOVE overwriting local scratch A_loc @3072 before preload read! */
  CU_SUBMIT 4
  CN_WAIT 4
  CN_SIGNAL_PHASE 0
"""
    if move_clobber
    else ""
  )
  early_phase = "" if move_clobber else "  CN_SIGNAL_PHASE 0\n"
  finish_act = 5 if move_clobber else 4
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
{early_phase}
  /* Copy A_raw @0 -> local A_loc @3072 within view 3 writer PC window */
  mv t0,a0
  li t1,3072
  add t1,a0,t1
  li t3,{copy_iters}
__cn_view_begin_3:
.Lcp_a:
  CN_VSET_E16_M2 16
  vle16.v v4,(t0)
  vse16.v v4,(t1)
  addi t0,t0,32
  addi t1,t1,32
  addi t3,t3,-1
  bne t3,x0,.Lcp_a
__cn_view_end_3:
{foreign_snippet}{move_clobber_snippet}
  /* Ordinary VLE reading live external lock B @1024 OUTSIDE preload PC windows -> bypass! */
  li t1,1024
  add t1,a0,t1
  CN_VSET_E16_M2 16
  vle16.v v28,(t1)

  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
{sel0}  VTZERO 0

  li t0,3072
  add t0,a0,t0
  li t1,1024
  add t1,a0,t1
  li t3,16
.Lkloop:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32
  CU_TK2_MODE 16
{sel1}  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lkloop

  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr:
  CU_ACC_MODE
{sel2}  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH {finish_act}
"""


def _local_a_ext_b_binding(
  name: str, n: int, *, move_clobber: bool = False, foreign_pc: bool = False
) -> dict[str, Any]:
  actions: list[dict[str, Any]] = [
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
      "frame_offset": 1024,
      "byte_length": 1024,
      "event": 1,
    },
    {"kind": "phase", "instances": 1, "event": 2},
    {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
  ]
  events: list[dict[str, Any]] = [
    {"after": []},
    {"after": []},
    {"after": [0, 1, 4] if move_clobber else [0, 1]},
    {"after": [2]},
  ]
  views: list[dict[str, Any]] = [
    {"offset": 0, "byte_length": 1024, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 1024, "readable": True, "writable": True},
    {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
    {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
    {"offset": 3072, "byte_length": 1024, "readable": True, "writable": False},
  ]
  if move_clobber:
    actions.append(
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 32,
        "event": 4,
      }
    )
    events.append({"after": [0]})
    actions.append(
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 5,
      }
    )
    events.append({"after": [3]})
    views.append({"offset": 3072, "byte_length": 32, "readable": True, "writable": True})
  else:
    actions.append(
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 4,
      }
    )
    events.append({"after": [3]})
    if foreign_pc:
      views.append({"offset": 3072, "byte_length": 1024, "readable": True, "writable": True})

  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-11-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [32, 16],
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
        "schema": V4_SCHEMA,
        "task_pairs": 1,
        "actions": actions,
        "events": events,
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": views,
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 4,
            "b_view": 1,
            "a_offset": 0,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
            "a_ref": 3,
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
        "chain_inputs": [{"a_src": "local", "a": 0, "b_src": "external", "b": 1}],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 3,
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


@requires_v4_builds
@pytest.mark.parametrize(("n", "slot"), [(1, "A"), (1, "B"), (4, "A"), (4, "B")])
def test_live_v4_11_local_a_ext_b_and_ordinary_vle_bypass(tmp_path: Path, n: int, slot: str) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live" / f"loc_a_ext_b_n{n}_{slot}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_11_laeb_n{n}"
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work,
    name,
    _local_a_ext_b_mlir(name),
    _local_a_ext_b_asm(name, use_selector=(n > 1)),
    _local_a_ext_b_binding(name, n),
    n,
  )
  a_bytes = _make_bf16_matrix(32, 16, seed=1 + n)
  b_bytes = _make_bf16_matrix(32, 16, seed=17 + (0 if slot == "A" else 3))
  y_exp, vme_f, rvv_f = _matmul_bf16_ref(a_bytes, b_bytes)

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: slot},
    inputs={"A": a_bytes, "B": b_bytes},
    epoch=(1 << 40) + n * 10 + (0 if slot == "A" else 1),
  )

  def _oracle(_inputs: Any) -> dict[int, CuExpected]:
    return {0: CuExpected(outputs={"Y": y_exp}, vme_flags=vme_f, rvv_flags=rvv_f)}

  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=_oracle)
  assert report["verdict"] == "PASS"
  assert report["executed_slots"]["by_context"] == {"ctx0": slot}
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  assert sl_rep["vec_rsp_by_producer"]["local_frame"] == 32
  assert sl_rep["vec_rsp_by_producer"]["external_move"] == 32
  assert sl_rep["vec_rsp_by_producer"]["bypass"] >= 1
  assert sl_rep["preload_fill_by_producer"] == {"external_move": 32, "local_frame": 32}
  assert sl_rep["preload_l_write_by_producer"]["local_frame"] > 0
  assert sl_rep["preload_l_write_by_producer"]["external_move"] > 0
  assert sl_rep["last_reader_closes"] == 2
  locks_obs = sl_rep["verified_locks_by_owner"]["ctx0_gen0"]
  assert "local_frame:lock0:A:txn0x0" in locks_obs
  assert any(x.startswith("external_move:lock1:B:txn0x") for x in locks_obs)

  # Tampered-capture rejection on real N=4 Slot A capture!
  if n == 4 and slot == "A":
    launch = prepare_v4_launch(yaml.safe_load(sc_path.read_bytes()), sc_path, cfg_path, lib, mask=1)
    for tamper_kind in ("forged_local_txn", "wrong_lock_id", "dropped_fields"):
      tdir = work / f"tamper_{tamper_kind}"
      shutil.copytree(out_dir, tdir)
      w4_path = tdir / "passive/probe/w4_payload.jsonl"
      lines = w4_path.read_text().splitlines()
      mutated = False
      out_lines = []
      for idx, raw in enumerate(lines):
        if idx == 0 or idx == len(lines) - 1 or mutated:
          out_lines.append(raw)
          continue
        obj = json.loads(raw)
        if obj.get("path_kind") == "vec_rsp" and obj.get("producer_kind") == "local_frame":
          if tamper_kind == "forged_local_txn":
            obj["move_txn"] = "0x1"
          elif tamper_kind == "wrong_lock_id":
            obj["source_lock_id"] = 1
          elif tamper_kind == "dropped_fields":
            for k in ("producer_kind", "source_lock_id", "move_txn", "preload_side"):
              obj.pop(k, None)
          mutated = True
          out_lines.append(json.dumps(obj, separators=(",", ":")))
        else:
          out_lines.append(raw)
      assert mutated
      w4_path.write_text("\n".join(out_lines) + "\n")
      with pytest.raises(CaptureError):
        cu_v4_regrade.regrade_v4_pair(launch, tdir, oracle=_oracle, verify_published=False)


# ---------------------------------------------------------------------------
# 3. Dual Local (A & B) + Strided Tail (m=12, n=11) + Split Cross-Line Offset
# ---------------------------------------------------------------------------


def _dual_local_tail_split_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<32x12xbf16>,
      %bb : !nest.l2_buffer<32x11xbf16>,
      %yy : !nest.l2_buffer<12x11xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 8192> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 12] strides = [1, 1] : !nest.l2_view<32x12xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [32, 11] strides = [1, 1] : !nest.l2_view<32x11xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [12, 11] strides = [1, 1] : !nest.l2_view<12x11xbf16>
    %a = tile.alloc shape = [32, 12] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x12xbf16>
    %b = tile.alloc shape = [32, 11] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x11xbf16>
    %y = tile.alloc shape = [12, 11] dtype = "bf16" alignment = 32 : !tile.l1_buffer<12x11xbf16>
    %al = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %bl = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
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
      %A : !nest.global_memref<32x12xbf16>,
      %B : !nest.global_memref<32x11xbf16>,
      %Y : !nest.global_memref<12x11xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 12] strides = [1, 1] : !nest.global_view<32x12xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [32, 11] strides = [1, 1] : !nest.global_view<32x11xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [12, 11] strides = [1, 1] : !nest.global_view<12x11xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 12] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x12xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [32, 11] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x11xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [12, 11] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<12x11xbf16>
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


def _dual_local_tail_split_asm(name: str) -> str:
  # Frame layout (1024B stripe-rounded Arena):
  #   A_raw: 0:768 (32*24), B_raw: 1024:704 (32*22), Y: 2048:264 (12*22)
  #   A_loc view 3: 3072:1024, chain a_offset=16 -> starts at 3088 (3088%32=16 -> SPLIT cross-line!)
  #   B_loc view 4: 4096:1024, chain b_offset=18 -> starts at 4114 (4114%32=18 -> SPLIT cross-line!)
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0

  /* Scalar copy A_raw @0 -> A_loc @3088 (768B = 384 halfwords) inside view 3 */
  mv t0,a0
  li t1,3088
  add t1,a0,t1
  li t3,384
__cn_view_begin_3:
.Lcp_al:
  lhu t4,0(t0)
  sh t4,0(t1)
  addi t0,t0,2
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Lcp_al
__cn_view_end_3:

  /* Scalar copy B_raw @1024 -> B_loc @4114 (704B = 352 halfwords) inside view 4 */
  li t0,1024
  add t0,a0,t0
  li t1,4114
  add t1,a0,t1
  li t3,352
__cn_view_begin_4:
.Lcp_bl:
  lhu t4,0(t0)
  sh t4,0(t1)
  addi t0,t0,2
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Lcp_bl
__cn_view_end_4:

  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  /* Tail FP32-MAC seed (M=12, physical TN=16): mtype=VME_MTYPE_FP32_TAIL */
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 0
  VTZERO 0

  li t0,3088
  add t0,a0,t0
  li t1,4114
  add t1,a0,t1
  li t3,32
.Ltk1:
  vsetivli zero,12,e16,m2,ta,ma
__cn_load_a_begin_0:
  vle16.v v8,(t0)
__cn_load_a_end_0:
  addi t0,t0,24
  vsetivli zero,11,e16,m2,ta,ma
__cn_load_b_begin_0:
  vle16.v v16,(t1)
__cn_load_b_end_0:
  addi t1,t1,22
  li t4,VME_MTYPE_BF16_TAIL
  li t5,VME_VTYPE_BF16_TAIL
  MSETMTYPE t4,t5
  li t2,11
  MSETTN x0,t2
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Ltk1

  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,12
.Ldr_t:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  vsetivli zero,11,e16,m2,ta,ma
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,22
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr_t
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
"""


def _dual_local_tail_split_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-V4-11-DUAL-LOCAL-TAIL",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [32, 12],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [32, 11],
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
          "shape": [12, 11],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 768,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 1024,
            "byte_length": 704,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": 264,
            "event": 4,
          },
        ],
        "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-TAIL"},
          {"chain": 0, "step": "mac", "mode": "BF16-TAIL"},
          {"chain": 0, "step": "drain", "mode": "FP32-TAIL"},
        ],
        "views": [
          {"offset": 0, "byte_length": 768, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 704, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 264, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 1024, "readable": True, "writable": False},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": False},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "c048_tm12",
            "m": 12,
            "n": 11,
            "k": 32,
            "m_mask": (1 << 12) - 1,
            "n_mask": (1 << 11) - 1,
            "slice_k": 4,
            "first_group": 0,
            "a_view": 5,
            "b_view": 6,
            "a_offset": 16,
            "b_offset": 18,
            "a_stride": 24,
            "b_stride": 22,
            "a_ref": 3,
            "b_ref": 4,
          }
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 768,
            "dtype": "bf16",
            "shape": [32, 12],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 704,
            "dtype": "bf16",
            "shape": [32, 11],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [2]},
        ],
        "chain_inputs": [{"a_src": "local", "a": 0, "b_src": "local", "b": 1}],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 264,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [12, 11],
            "value_id": 3,
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


@requires_v4_builds
def test_live_v4_11_dual_local_strided_tail_and_split_cross_line(tmp_path: Path) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live/dual_local_tail_split"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_11_tail_split"
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work,
    name,
    _dual_local_tail_split_mlir(name),
    _dual_local_tail_split_asm(name),
    _dual_local_tail_split_binding(name),
    4,
  )
  a_bytes = _make_bf16_matrix(32, 12, seed=5)
  b_bytes = _make_bf16_matrix(32, 11, seed=9)
  y_exp, vme_f, rvv_f = _matmul_bf16_ref(a_bytes, b_bytes, m=12, n=11, k=32, a_stride=24, b_stride=22, tk=1)
  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_bytes, "B": b_bytes},
    epoch=(1 << 40) + 55,
  )

  def _oracle(_inputs: Any) -> dict[int, CuExpected]:
    return {0: CuExpected(outputs={"Y": y_exp}, vme_flags=vme_f, rvv_flags=rvv_f)}

  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=_oracle)
  assert report["verdict"] == "PASS"
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  # Split cross-line rows emit 2 vec_rsp beats -> strictly > 64 beats for 64 logical preload rows!
  assert sl_rep["vec_rsp_by_producer"]["local_frame"] > 64
  assert "external_move" not in sl_rep["vec_rsp_by_producer"]
  assert sl_rep["preload_fill_by_producer"] == {"local_frame": 64}
  assert sl_rep["last_reader_closes"] == 2
  assert set(sl_rep["verified_locks_by_owner"]["ctx0_gen0"]) == {
    "local_frame:lock0:A:txn0x0",
    "local_frame:lock1:B:txn0x0",
  }


# ---------------------------------------------------------------------------
# 4. Ex5 Shared Local Fanout + Multi-Lock External W (ctx0 & dual concurrent!)
# ---------------------------------------------------------------------------


def _ex5_oracle(a_bytes: bytes, b_bytes: bytes, d_bytes: bytes, w_bytes: bytes) -> CuExpected:
  _vtfmm_tile, vfncvtbf16_f_f_w, vfadd_vv, _bf16_bytes = _oracle_imports()
  vme_flags = 0
  rvv_flags = 0
  # Stage 1: C0 = A * B0 (k=2), C1 = A * B1 (k=2)
  c0_bytes, vf0, rf0 = _matmul_bf16_ref(a_bytes, b_bytes[:64], k=2)
  c1_bytes, vf1, rf1 = _matmul_bf16_ref(a_bytes, b_bytes[64:128], k=2)
  vme_flags |= vf0 | vf1
  rvv_flags |= rf0 | rf1
  c_all = c0_bytes + c1_bytes  # 1024B = 512 BF16
  # RVV Add: T = N(W(C) + W(D))
  t_lanes: list[int] = []
  c_u16 = struct.unpack("<512H", c_all)
  d_u16 = struct.unpack("<512H", d_bytes)
  for base in range(0, 512, 8):
    cw = [x << 16 for x in c_u16[base : base + 8]]
    dw = [x << 16 for x in d_u16[base : base + 8]]
    ar = vfadd_vv(cw, dw)
    nr = vfncvtbf16_f_f_w(ar.lanes)
    t_lanes.extend(nr.lanes)
    rvv_flags |= ar.fflags_delta | nr.fflags_delta
  # Scalar transpose per 16x16 block: T -> TK
  tk_u16 = [0] * 512
  for blk in range(2):
    bo = blk * 256
    for r in range(16):
      for col in range(16):
        tk_u16[bo + col * 16 + r] = t_lanes[bo + r * 16 + col]
  tk_bytes = struct.pack("<512H", *tk_u16)
  # Stage 2: Y0 = TK * W0, Y1 = TK * W1
  y0_bytes, vf2, rf2 = _matmul_bf16_ref(tk_bytes, w_bytes[:1024], k=32)
  y1_bytes, vf3, rf3 = _matmul_bf16_ref(tk_bytes, w_bytes[1024:2048], k=32)
  vme_flags |= vf2 | vf3
  rvv_flags |= rf2 | rf3
  return CuExpected(outputs={"Y": y0_bytes + y1_bytes}, vme_flags=vme_flags, rvv_flags=rvv_flags)


@requires_v4_builds
@pytest.mark.parametrize("mode", ["ctx0", "dual"])
def test_live_v4_11_ex5_shared_local_fanout_and_dual_context(tmp_path: Path, mode: str) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live" / f"ex5_fanout_{mode}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  binding = copy.deepcopy(_ex5_binding(stage2_preload=True))
  pol = binding["manifest_kernel"]["setup_policy"]
  pol["chains"][3]["first_group"] = 0  # V4-11 wires first_group=0 (first_group=1 is V4-12)
  pol["last_use"] = {"mode": "whole_task"}  # last_use is V4-15
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work, "v4_ex5", _ex5_mlir(), _ex5_asm(stage2_preload=True), binding, 4
  )

  a0 = _make_bf16_matrix(2, 16, seed=1)
  b0 = _make_bf16_matrix(4, 16, seed=2)
  d0 = _make_bf16_matrix(32, 16, seed=3)
  w0 = _make_bf16_matrix(64, 16, seed=4)
  inputs: dict[str, bytes] = {"A": a0, "B": b0, "D": d0, "W": w0}
  exp_map: dict[int, CuExpected] = {0: _ex5_oracle(a0, b0, d0, w0)}
  if mode == "dual":
    a1 = _make_bf16_matrix(2, 16, seed=11)
    b1 = _make_bf16_matrix(4, 16, seed=12)
    d1 = _make_bf16_matrix(32, 16, seed=13)
    w1 = _make_bf16_matrix(64, 16, seed=14)
    inputs.update({"ctx1_A": a1, "ctx1_B": b1, "ctx1_D": d1, "ctx1_W": w1})
    exp_map[1] = _ex5_oracle(a1, b1, d1, w1)
    pins = [0, 1]
    slots = {0: "A", 1: "B"}
  else:
    pins = [0]
    slots = {0: "A"}

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=4,
    mode=mode,
    pins=pins,
    slots_by_context=slots,
    inputs=inputs,
    epoch=(1 << 40) + (71 if mode == "ctx0" else 72),
    max_cycles=140000,
  )
  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=lambda _in: exp_map)
  assert report["verdict"] == "PASS"
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  mult = 2 if mode == "dual" else 1
  # Each Context reads shared local TK twice (64 rows) + external W0 (32) + external W1 (32).
  assert sl_rep["preload_fill_by_producer"] == {"external_move": 64 * mult, "local_frame": 64 * mult}
  assert sl_rep["last_reader_closes"] == 3 * mult
  for c in pins:
    obs = sl_rep["verified_locks_by_owner"][f"ctx{c}_gen0"]
    assert "local_frame:lock0:A:txn0x0" in obs
    assert any(x.startswith("external_move:lock1:B:txn0x") for x in obs)
    assert any(x.startswith("external_move:lock2:B:txn0x") for x in obs)


# ---------------------------------------------------------------------------
# 5. AT-05a Dynamic-Range Same-event_id Overlap (Half 0 waited, Half 1 resubmitted before Half 0 read)
# ---------------------------------------------------------------------------


def _at05a_dyn_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<64x16xbf16>,
      %bb : !nest.l2_buffer<32x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 4096> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.l2_view<64x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %b = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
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
      %A : !nest.global_memref<64x16xbf16>,
      %B : !nest.global_memref<32x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.global_view<64x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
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


def _at05a_dyn_asm(name: str) -> str:
  # Action 0 (dynamic_range, event 0): Half 0 [0..1024), then resubmit Half 1 [1024..2048) on SAME event 0!
  # Action 1 (static_index, event 1): B [2048..3072) shared across both chains.
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  /* Dynamic Half 0: l2=0, frame=0, len=1024 on action/event 0 */
  li t0,0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t0
  li t0,1024
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  CU_SUBMIT 0
  CU_SUBMIT 1
  CN_WAIT 0
  CN_WAIT 1

  /* Open phase 0 (2 instances) and chains 0 & 1 */
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_SUBMIT 4

  /* IMMEDIATELY resubmit action/event 0 for Half 1 [1024..2048) BEFORE Chain 0 reads Half 0!
   * This clears cu_tile_issue.consumed[0] while Half 0's alloc_key wait stays latched in ext_mv! */
  li t0,1024
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  CU_SUBMIT 0

  /* Chain 0 reads Half 0 (@0) + shared B (@2048) while Half 1 is in flight on SAME event_id=0! */
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,16
.Lc0:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0
  CU_CLOSE 0,2,3072

  /* Now WAIT 0 for Half 1, signal input_released, and run Chain 1 on Half 1 (@1024) + shared B (@2048)! */
  CN_WAIT 0
  CN_SIGNAL_PHASE 0
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  li t0,1024
  add t0,a0,t0
  li t1,2048
  add t1,a0,t1
  li t3,16
.Lc1:
  CN_VSET_E16_M2 16
__cn_load_a_begin_1:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_1:
  addi t0,t0,32
__cn_load_b_begin_1:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_1:
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc1
  CU_CLOSE 1,5,3584

  CN_WAIT 3
  CN_WAIT 4
  CU_FINISH 5
"""


def _at05a_dyn_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-V4-11-AT05A-DYN",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [64, 16],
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
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
        "task_pairs": 2,
        "actions": [
          {
            "kind": "move",
            "carrier": "dynamic_range",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 2048,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": 1024,
            "event": 1,
          },
          {"kind": "phase", "instances": 2, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 4},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 1024,
            "event": 5,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": [2]},
          {"after": [3, 4]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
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
          },
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_offset": 1024,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
            "a_ref": 0,
            "b_ref": 1,
          },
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
            "binding": 0,
            "offset": 1024,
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
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "narrow_rne", "in": [4]},
        ],
        "chain_inputs": [
          {"a_src": "external", "a": 0, "b_src": "external", "b": 2},
          {"a_src": "external", "a": 1, "b_src": "external", "b": 2},
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 5,
          },
          {
            "binding": 2,
            "l2_offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 6,
          },
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


@requires_v4_builds
def test_live_v4_11_at05a_dynamic_same_event_overlap(tmp_path: Path) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live/at05a_dyn"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_11_at05a"
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work, name, _at05a_dyn_mlir(name), _at05a_dyn_asm(name), _at05a_dyn_binding(name), 4
  )
  a0 = _make_bf16_matrix(32, 16, seed=21)
  a1 = _make_bf16_matrix(32, 16, seed=22)
  b = _make_bf16_matrix(32, 16, seed=23)
  y0, vf0, rf0 = _matmul_bf16_ref(a0, b)
  y1, vf1, rf1 = _matmul_bf16_ref(a1, b)
  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a0 + a1, "B": b},
    epoch=(1 << 40) + 88,
  )
  exp = {0: CuExpected(outputs={"Y": y0 + y1}, vme_flags=vf0 | vf1, rvv_flags=rf0 | rf1)}
  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=lambda _in: exp)
  assert report["verdict"] == "PASS"
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  assert sl_rep["preload_fill_by_producer"] == {"external_move": 128}
  assert sl_rep["last_reader_closes"] == 3
  obs = sl_rep["verified_locks_by_owner"]["ctx0_gen0"]
  # Lock 0 (Half 0) and Lock 2 (Half 1) must have TWO DISTINCT move_txns despite sharing event_id=0!
  half0_txns = {x.split("txn")[1] for x in obs if x.startswith("external_move:lock0:A:txn")}
  half1_txns = {x.split("txn")[1] for x in obs if x.startswith("external_move:lock2:A:txn")}
  assert len(half0_txns) == 1 and len(half1_txns) == 1 and half0_txns != half1_txns


# ---------------------------------------------------------------------------
# 6. Live Fail-Stop Negative Controls + first_group=1 Admission (wired in V4-12)
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize(
  ("defect", "expected_code"),
  [
    ("incomplete_local", "CU_UNINITIALIZED_READ"),
    ("foreign_pc", "CU_OPERAND_SOURCE"),
    ("move_clobber", "CU_MOVE_REGION_KIND"),
  ],
)
def test_v4_11_static_w5_local_provenance_refusals(tmp_path: Path, defect: str, expected_code: str) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live" / f"neg_{defect}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_11_neg_{defect}"
  asm_src = _local_a_ext_b_asm(
    name,
    use_selector=True,
    skip_last_bytes=(defect == "incomplete_local"),
    foreign_pc_clobber=(defect == "foreign_pc"),
    move_clobber=(defect == "move_clobber"),
  )
  binding = _local_a_ext_b_binding(
    name, 4, move_clobber=(defect == "move_clobber"), foreign_pc=(defect == "foreign_pc")
  )
  # Defense-in-depth: static audit_cu_progress v7 refuses all three local provenance defects
  # before sealing (independent live RTL fail-stop on cu_v4_operand_ingress is verified in
  # test_w3_v4_source_lock.py T2/T3/T5 + 6 killed W3 mutants + 7 killed Lean RTL mutants).
  with pytest.raises(Exception, match=expected_code):
    _build_custom_v4_release(work, name, _local_a_ext_b_mlir(name), asm_src, binding, 4)


@requires_v4_builds
def test_live_v4_11_first_group_1_wired_and_last_use_unwired_refusal(tmp_path: Path) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live/neg_last_use_unwired"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  # V4-12 wired first_group == 1: with last_use=whole_task, attach succeeds!
  binding_fg1 = copy.deepcopy(_ex5_binding(stage2_preload=True))
  binding_fg1["manifest_kernel"]["setup_policy"]["last_use"] = {"mode": "whole_task"}
  assert binding_fg1["manifest_kernel"]["setup_policy"]["chains"][3]["first_group"] == 1
  rel_fg1, cfg_fg1, doc_fg1 = _build_custom_v4_release(
    work / "fg1_wired", "v4_ex5", _ex5_mlir(), _ex5_asm(stage2_preload=True), binding_fg1, 4
  )
  lib, receipt_sha = _v4_lib_and_receipt(4)
  plan_fg1 = compile_cu(rel_fg1, "A", cfg_fg1, doc_fg1, epoch=(1 << 40) + 98, pins=(0,))
  abi = cn_abi.load(lib)
  session = cu_exec.CuExecSession(abi, target=doc_fg1, table_version=4, receipt_sha256=receipt_sha)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  session.bind(plan_fg1.projections, cfg=begin_cfg)
  try:
    session.attach(plan_fg1.projections)
    assert session.last_reject() == (0, "NONE")
  finally:
    abi.destroy()

  # V4-15: last_use.mode == final_matrix_wait is now wired and accepted at attach!
  binding_lu = copy.deepcopy(_ex5_binding(stage2_preload=True))
  assert binding_lu["manifest_kernel"]["setup_policy"]["last_use"]["mode"] == "final_matrix_wait"
  rel_dir, cfg_path, cfg_doc = _build_custom_v4_release(
    work / "last_use_wired", "v4_ex5", _ex5_mlir(), _ex5_asm(stage2_preload=True), binding_lu, 4
  )
  plan = compile_cu(rel_dir, "A", cfg_path, cfg_doc, epoch=(1 << 40) + 99, pins=(0,))
  abi = cn_abi.load(lib)
  session = cu_exec.CuExecSession(abi, target=cfg_doc, table_version=4, receipt_sha256=receipt_sha)
  session.bind(plan.projections, cfg=begin_cfg)
  try:
    session.attach(plan.projections)
    assert session.last_reject() == (0, "NONE")
  finally:
    abi.destroy()


# ---------------------------------------------------------------------------
# 7. ADVISORY-1: Asymmetric External A (txn0x0) + Local B (txn0x0) on Live N=4 RTL
# ---------------------------------------------------------------------------


def _ext_a_local_b_asm(name: str) -> str:
  # Frame layout (1024B stripe-rounded Arena):
  #   A @0 (1024B, external MOVE txn0x0), B_raw @1024 (1024B), Y @2048 (512B), B_loc @3072 (1024B).
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0

  /* Copy B_raw @1024 -> local B_loc @3072 within view 3 writer PC window */
  li t0,1024
  add t0,a0,t0
  li t1,3072
  add t1,a0,t1
  li t3,32
__cn_view_begin_3:
.Lcp_b:
  CN_VSET_E16_M2 16
  vle16.v v4,(t0)
  vse16.v v4,(t1)
  addi t0,t0,32
  addi t1,t1,32
  addi t3,t3,-1
  bne t3,x0,.Lcp_b
__cn_view_end_3:

  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0

  mv t0,a0
  li t1,3072
  add t1,a0,t1
  li t3,16
.Lkloop:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lkloop

  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr:
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
"""


def _ext_a_local_b_binding(name: str) -> dict[str, Any]:
  doc = copy.deepcopy(_local_a_ext_b_binding(name, 4))
  pol = doc["manifest_kernel"]["setup_policy"]
  pol["chains"][0].update(a_view=0, b_view=4, a_ref=0, b_ref=3)
  pol["chain_inputs"] = [{"a_src": "external", "a": 0, "b_src": "local", "b": 1}]
  return doc


@requires_v4_builds
def test_live_v4_11_ext_a_local_b_n4(tmp_path: Path) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live/ext_a_loc_b_n4"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_11_ealb_n4"
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work, name, _local_a_ext_b_mlir(name), _ext_a_local_b_asm(name), _ext_a_local_b_binding(name), 4
  )
  a_bytes = _make_bf16_matrix(32, 16, seed=41)
  b_bytes = _make_bf16_matrix(32, 16, seed=43)
  y_exp, vme_f, rvv_f = _matmul_bf16_ref(a_bytes, b_bytes)
  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_bytes, "B": b_bytes},
    epoch=(1 << 40) + 121,
  )
  exp = {0: CuExpected(outputs={"Y": y_exp}, vme_flags=vme_f, rvv_flags=rvv_f)}
  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=lambda _in: exp)
  assert report["verdict"] == "PASS"
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  assert sl_rep["preload_fill_by_producer"] == {"external_move": 32, "local_frame": 32}
  assert sl_rep["last_reader_closes"] == 2
  obs = sl_rep["verified_locks_by_owner"]["ctx0_gen0"]
  # First inbound MOVE gets 0-indexed txn 0x0; local B has txn 0x0 too!
  assert "external_move:lock0:A:txn0x0" in obs
  assert "local_frame:lock1:B:txn0x0" in obs


# ---------------------------------------------------------------------------
# 8. BLOCKER-1 & BLOCKER-2: N=1 2-Phase Shared Local A + Overlapping Sub-Slices of Static Ext MOVE B
# ---------------------------------------------------------------------------


def _multiphase_n1_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<32x16xbf16>,
      %bb : !nest.l2_buffer<48x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 6144> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [48, 16] strides = [1, 1] : !nest.l2_view<48x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [48, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<48x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %al = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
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
      %A : !nest.global_memref<32x16xbf16>,
      %B : !nest.global_memref<48x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [48, 16] strides = [1, 1] : !nest.global_view<48x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [48, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<48x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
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


def _multiphase_n1_asm(name: str) -> str:
  # Arena layout (1024B stripe-rounded):
  #   A_raw: 0:1024, B: 1024:1536 (padded to 3072), Y: 3072:1024, A_loc: 4096:1024.
  # Phase 0 (chain 0): Y0 @3072 = A_loc @4096 * B[0..32) @1024
  # Phase 1 (chain 1): Y1 @3584 = A_loc @4096 * B[16..48) @1536  (overlapping static MOVE B!)
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0

  /* Copy A_raw @0 -> local A_loc @4096 within view 3 writer PC window */
  mv t0,a0
  li t1,4096
  add t1,a0,t1
  li t3,32
__cn_view_begin_3:
.Lcp_mp:
  CN_VSET_E16_M2 16
  vle16.v v4,(t0)
  vse16.v v4,(t1)
  addi t0,t0,32
  addi t1,t1,32
  addi t3,t3,-1
  bne t3,x0,.Lcp_mp
__cn_view_end_3:

  /* Phase 0: chain 0 reads shared local A_loc @4096 + static external B[0..1024) @1024 */
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
  li t0,4096
  add t0,a0,t0
  li t1,1024
  add t1,a0,t1
  li t3,16
.Lmp0:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32
  CU_TK2_MODE 16
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lmp0
  li t1,3072
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr0:
  CU_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 4,RX_T0
__cn_op_end_2:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* Phase 1: chain 1 reuses SAME local A_loc @4096 + overlapping static B[512..1536) @1536! */
  CU_SUBMIT 4
  CN_WAIT 4
  CU_SUBMIT 5
  CU_ACC_MODE
__cn_op_begin_3:
  VTZERO 0
__cn_op_end_3:
  li t0,4096
  add t0,a0,t0
  li t1,1536
  add t1,a0,t1
  li t3,16
.Lmp1:
  CN_VSET_E16_M2 16
__cn_load_a_begin_1:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_1:
  addi t0,t0,32
__cn_load_b_begin_1:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_1:
  addi t1,t1,32
  CU_TK2_MODE 16
__cn_op_begin_4:
  VTFMM_ALT 0,8,16
__cn_op_end_4:
  addi t3,t3,-1
  bne t3,x0,.Lmp1
  li t1,3584
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr1:
  CU_ACC_MODE
__cn_op_begin_5:
  VTMV_V_T 4,RX_T0
__cn_op_end_5:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr1
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 5
  CU_FINISH 6
"""


def _multiphase_n1_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-V4-11-MULTIPHASE-N1",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [48, 16],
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
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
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
            "frame_offset": 1024,
            "byte_length": 1536,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {"kind": "phase", "instances": 1, "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 1024,
            "event": 6,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": [3]},
          {"after": [4]},
          {"after": [5]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 1536, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": False},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 4,
            "b_view": 1,
            "a_offset": 0,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
            "a_ref": 3,
            "b_ref": 1,
          },
          {
            "phase": 1,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 4,
            "b_view": 1,
            "a_offset": 0,
            "b_offset": 512,
            "a_stride": 32,
            "b_stride": 32,
            "a_ref": 3,
            "b_ref": 1,
          },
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
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 512,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "narrow_rne", "in": [4]},
        ],
        "chain_inputs": [
          {"a_src": "local", "a": 0, "b_src": "external", "b": 1},
          {"a_src": "local", "a": 0, "b_src": "external", "b": 2},
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 5,
          },
          {
            "binding": 2,
            "l2_offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 6,
          },
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


@requires_v4_builds
def test_live_v4_11_multiphase_shared_local_and_static_ext_n1(tmp_path: Path) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-11/pytest_live/multiphase_n1"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_11_mp_n1"
  rel_dir, _cfg_path, _cfg_doc = _build_custom_v4_release(
    work, name, _multiphase_n1_mlir(name), _multiphase_n1_asm(name), _multiphase_n1_binding(name), 1
  )
  a_bytes = _make_bf16_matrix(32, 16, seed=51)
  b_bytes = _make_bf16_matrix(48, 16, seed=53)
  y0, vf0, rf0 = _matmul_bf16_ref(a_bytes, b_bytes[:1024])
  y1, vf1, rf1 = _matmul_bf16_ref(a_bytes, b_bytes[512:1536])
  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_bytes, "B": b_bytes},
    epoch=(1 << 40) + 129,
    max_cycles=100000,
  )
  exp = {0: CuExpected(outputs={"Y": y0 + y1}, vme_flags=vf0 | vf1, rvv_flags=rf0 | rf1)}
  report = cu_v4_regrade.regrade_v4_directory(sc_path, cfg_path, lib, out_dir, oracle=lambda _in: exp)
  assert report["verdict"] == "PASS"
  sl_rep = report["probe_bundle"]["streams"]["source_locks"]
  assert sl_rep["preload_fill_by_producer"] == {"external_move": 64, "local_frame": 64}
  assert sl_rep["last_reader_closes"] == 3
  obs = sl_rep["verified_locks_by_owner"]["ctx0_gen0"]
  assert "local_frame:lock0:A:txn0x0" in obs
  # Lock 1 (Phase 0 [1024..2048)) and Lock 2 (Phase 1 [1536..2560)) share the SAME static MOVE txn!
  l1_txns = {x.split("txn")[1] for x in obs if x.startswith("external_move:lock1:B:txn")}
  l2_txns = {x.split("txn")[1] for x in obs if x.startswith("external_move:lock2:B:txn")}
  assert len(l1_txns) == 1 and l1_txns == l2_txns
