"""Card V4-17 live RTL acceptance: general-model proof (Plan §5.4, §7.1, AT-03, AT-04).

All live tests execute on the synchronized V4-16 `v4_n4` RTL library (`builds_sync/v4_n4/libcn_cosim.so`)
with zero RTL/C-ABI/freeze changes, writing isolated outputs under `out/coral_nexus/V4-17/pytest_live/`
and grading through `cu_v4_general_check` + `cu_v4_oracle`.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import struct
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import read_v4_entry
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import (
  check_v4_general_run,
  inspect_dyn2order_accesses,
  verify_delayed_last_reader_war,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_MAX,
  BF16_ONE,
  BF16_POS_ZERO,
  BF16_SNAN,
  FLAG_NV,
  FLAG_OF,
  FP32_NEG_1P5,
  FP32_THREE,
  OracleLedger,
  bf16_pack,
  bf16_unpack,
  eval_concat_2d,
  eval_rvv_add_bf16,
  eval_rvv_affine_bf16,
  eval_rvv_square_bf16,
  eval_transpose_2d,
  eval_vme_matmul_bf16,
  make_asymmetric_bf16_lanes,
  make_expected,
)
from pipeline_validator.cosim import (
  abi as cn_abi,
  cu_abi as cu,
  cu_capture,
  cu_exec_abi as cu_exec,
  program_prepare,
)
from pipeline_validator.cosim.cu_abi import V4_REJECT_CODES
from pipeline_validator.cosim.cu_exec_projection import CuExecProjection
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu, validate_inputs
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import REPO_ROOT, _fault_records, _residual_pending, drive_group
from pipeline_validator.execution_ir import launch_descriptors
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.package.seal import elf_exec_symbols
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _cfg,
  _run_v4_scenario,
  _v4_lib_and_receipt,
  requires_v4_builds,
)
from pipeline_validator.tile_group import TileGroup

import tempfile

V4_17_OUT_ROOT = Path(
  os.environ.get("CN_PYTEST_LIVE_ROOT", str(Path(tempfile.gettempdir()) / f"cn_v4_17_live_{os.getpid()}"))
)
_FRAME_CPU_BASE = 0x10000
_CSR_CU_SUBMIT = 0x7D4


def _fresh_dir(name: str) -> Path:
  out = V4_17_OUT_ROOT / name
  if out.exists():
    shutil.rmtree(out)
  out.mkdir(parents=True, exist_ok=True)
  return out


def _add_a0(reg: str, off: int) -> str:
  if off == 0:
    return f"  mv {reg},a0"
  if 0 < off < 2048:
    return f"  addi {reg},a0,{off}"
  return f"  li {reg},{off}\n  add {reg},a0,{reg}"


def _encode_vsetivli(rd: int, uimm: int, vtypei: int) -> int:
  return (
    (0b11 << 30)
    | ((vtypei & 0x3FF) << 20)
    | ((uimm & 0x1F) << 15)
    | (0b111 << 12)
    | ((rd & 0x1F) << 7)
    | 0x57
  )


def _encode_csrrwi(csr: int, uimm: int, rd: int = 0) -> int:
  return ((csr & 0xFFF) << 20) | ((uimm & 0x1F) << 15) | (0b101 << 12) | ((rd & 0x1F) << 7) | 0x73


def _encode_addi(rd: int, rs1: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((rd & 0x1F) << 7) | 0x13


def _generic_mlir(
  name: str,
  *,
  inputs: list[tuple[str, tuple[int, int]]],
  outputs: list[tuple[str, tuple[int, int]]],
  scratches: list[tuple[str, tuple[int, int]]] | None = None,
  l1_bytes: int = 16384,
  l2_bytes: int = 32768,
) -> str:
  """Generate a valid standalone MLIR module. Each `tile.alloc` <= 1024 B gets `idx * 1024`."""
  scratches = scratches or []
  tile_params = ["%task : !nest.task"]
  ctx_params: list[str] = []
  tile_subvs: list[str] = []
  tile_allocs: list[str] = []
  tile_loads: list[str] = []
  tile_stores: list[str] = []
  ctx_subvs: list[str] = []
  ctx_allocs: list[str] = []
  ctx_prefs: list[str] = []
  ctx_rels: list[str] = []
  ctx_stores: list[str] = []
  pref_evs: list[str] = []
  store_evs: list[str] = []
  all_bnames: list[str] = []
  in_bnames: list[str] = []
  out_bnames: list[str] = []

  for nm, (r, c) in inputs:
    tile_params.append(f"%{nm}l : !nest.l2_buffer<{r}x{c}xbf16>")
    ctx_params.append(f"%{nm.upper()} : !nest.global_memref<{r}x{c}xbf16>")
    tile_subvs.append(
      f"    %{nm}v = tile.subview %{nm}l offsets = [0, 0] sizes = [{r}, {c}] strides = [1, 1]"
      f" : !nest.l2_view<{r}x{c}xbf16>"
    )
    tile_allocs.append(
      f'    %{nm} = tile.alloc shape = [{r}, {c}] dtype = "bf16" alignment = 32'
      f" : !tile.l1_buffer<{r}x{c}xbf16>"
    )
    tile_loads.append(f'    %e_{nm} = tile.load.async %{nm}v into %{nm} : !tile.event<"load_{nm}">')
    tile_loads.append(f"    tile.await %e_{nm}")
    ctx_subvs.append(
      f"    %g{nm} = nest.subview %{nm.upper()} offsets = [0, 0] sizes = [{r}, {c}] strides = [1, 1]"
      f" : !nest.global_view<{r}x{c}xbf16>"
    )
    ctx_allocs.append(
      f'    %{nm} = nest.alloc slot = "{nm}" role = "in" shape = [{r}, {c}] dtype = "bf16"'
      f" alignment = 256 : !nest.l2_buffer<{r}x{c}xbf16>"
    )
    ctx_prefs.append(f'    %p_{nm} = nest.dma.prefetch.async %g{nm} into %{nm} : !nest.event<"p_{nm}">')
    ctx_rels.append(f"    nest.release %{nm} depends_on(%p_{nm}, %released)")
    pref_evs.append(f"%p_{nm}")
    all_bnames.append(f"%{nm}")
    in_bnames.append(f"%{nm}")

  for nm, (r, c) in outputs:
    tile_params.append(f"%{nm}l : !nest.l2_buffer<{r}x{c}xbf16>")
    ctx_params.append(f"%{nm.upper()} : !nest.global_memref<{r}x{c}xbf16>")
    tile_subvs.append(
      f"    %{nm}v = tile.subview %{nm}l offsets = [0, 0] sizes = [{r}, {c}] strides = [1, 1]"
      f" : !nest.l2_view<{r}x{c}xbf16>"
    )
    tile_allocs.append(
      f'    %{nm} = tile.alloc shape = [{r}, {c}] dtype = "bf16" alignment = 32'
      f" : !tile.l1_buffer<{r}x{c}xbf16>"
    )
    tile_stores.append(f'    %e_{nm} = tile.store.async %{nm} into %{nm}v : !tile.event<"store_{nm}">')
    tile_stores.append(f"    tile.await %e_{nm}")
    ctx_subvs.append(
      f"    %g{nm} = nest.subview %{nm.upper()} offsets = [0, 0] sizes = [{r}, {c}] strides = [1, 1]"
      f" : !nest.global_view<{r}x{c}xbf16>"
    )
    ctx_allocs.append(
      f'    %{nm} = nest.alloc slot = "{nm}" role = "out" shape = [{r}, {c}] dtype = "bf16"'
      f" alignment = 256 : !nest.l2_buffer<{r}x{c}xbf16>"
    )
    ctx_stores.append(
      f'    %s_{nm} = nest.dma.store.async %{nm} into %g{nm} depends_on(%ready) : !nest.event<"s_{nm}">'
    )
    ctx_stores.append(f"    nest.release %{nm} depends_on(%s_{nm})")
    store_evs.append(f"%s_{nm}")
    all_bnames.append(f"%{nm}")
    out_bnames.append(f"%{nm}")

  for nm, (r, c) in scratches:
    tile_allocs.append(
      f'    %{nm} = tile.alloc shape = [{r}, {c}] dtype = "bf16" alignment = 32'
      f" : !tile.l1_buffer<{r}x{c}xbf16>"
    )

  return (
    f"builtin.module {{\n"
    f"  tile.program @{name}({', '.join(tile_params)})\n"
    f"      resource_contract = #tile.resources<allowed_profiles = [0],\n"
    f"        tile_l1_spm_bytes_per_context = {l1_bytes}> {{\n"
    + "\n".join(tile_subvs)
    + "\n"
    + "\n".join(tile_allocs)
    + "\n"
    + "\n".join(tile_loads)
    + "\n    tile.signal input_released(%task)\n"
    + "\n".join(tile_stores)
    + "\n    tile.signal output_ready(%task)\n"
    + "    tile.return\n  }\n"
    + f"  nest.context @{name}_ctx({', '.join(ctx_params)}) placement = 1\n"
    + "      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],\n"
    + f"        logical_tasks = 1, l2_spm_bytes = {l2_bytes}, requested_contexts_per_tile = 1> {{\n"
    + "\n".join(ctx_subvs)
    + "\n"
    + "\n".join(ctx_allocs)
    + "\n"
    + "\n".join(ctx_prefs)
    + "\n    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range\n"
    + f"    %done, %released, %ready = nest.dispatch.tasks.async @{name} l1_mode = 0\n"
    + f"      tasks(%tasks) globals() bindings({', '.join(all_bnames)}) ins({', '.join(in_bnames)})"
    + f" outs({', '.join(out_bnames)})\n"
    + "      signal_policy { input_released = #nest.aggregate<all_tasks>,\n"
    + "        output_ready = #nest.aggregate<all_tasks> }\n"
    + f"      depends_on({', '.join(pref_evs)})"
    + ' : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)\n'
    + "\n".join(ctx_rels)
    + "\n"
    + "\n".join(ctx_stores)
    + f"\n    nest.await {', '.join(store_evs)}, %done\n"
    + "    nest.return\n  }\n}\n"
  )


def _binding_envelope(
  name: str,
  *,
  ins: list[tuple[str, str, list[int], int]],
  outs: list[tuple[str, str, list[int], int]],
  setup_policy: dict[str, Any],
  n: int = 4,
) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-17-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": h,
          "external": ext,
          "actual_view": f"l1:{vidx}",
          "shape": shape,
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        }
        for h, ext, shape, vidx in ins
      ],
      "outs": [
        {
          "handle": h,
          "external": ext,
          "actual_view": f"l1:{vidx}",
          "shape": shape,
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
        for h, ext, shape, vidx in outs
      ],
      "setup_policy": setup_policy,
    },
  }


def _patch_slot_a_projection(
  plan: CuProgram, new_text: bytes
) -> tuple[CuProgram, tuple[CuExecProjection, ...]]:
  """Build a fresh `CuProgram` + `CuExecProjection` pair with patched Slot A `.text` and fresh `CnV4Pin`."""
  old_pkg_a = plan.release.packages["A"]
  assert len(new_text) == len(old_pkg_a.text), "in-place patch must preserve .text length"
  new_text_sha = hashlib.sha256(new_text).digest()
  new_pkg_a = replace(old_pkg_a, text=new_text)
  new_pkgs = dict(plan.release.packages)
  new_pkgs["A"] = new_pkg_a
  new_rel = replace(plan.release, packages=new_pkgs)

  p0, p1 = plan.projections
  assert p0.v4_commit is not None
  new_id0 = replace(p0.identity, text_sha256=new_text_sha)
  new_vc0 = replace(p0.v4_commit, identity=new_id0)
  new_p0 = replace(p0, identity=new_id0, v4_commit=new_vc0)
  new_projs = (new_p0, p1)
  new_plan = replace(plan, release=new_rel, projections=new_projs)
  return new_plan, new_projs


def _run_direct_rtl_v4(
  *,
  plan: CuProgram,
  cfg: dict[str, Any],
  lib: Path,
  receipt_sha: str,
  inputs: dict[str, bytes],
  out_dir: Path,
  n: int = 4,
  max_cycles: int = 30000,
  sentinel_outputs: Mapping[str, bytes] | None = None,
  exercise: tuple[str, int, int, int] | None = None,
  enable_probe: bool = True,
  probe_run_id: str = "v4_17_direct",
  allow_patched_exec: bool = False,
) -> dict[str, Any]:
  """Drive `RtlTileBackend` + `drive_group` directly with optional V4 passive probe & exercise hook."""
  out_dir.mkdir(parents=True, exist_ok=True)
  probe_dir = out_dir / "passive" / "probe"
  store = ByteStore()
  probe_req: dict[str, Any] | None = None
  probe_run_hex: str | None = None

  def _body(port: RtlTileBackend) -> dict[str, Any]:
    nonlocal probe_req, probe_run_hex
    if enable_probe:
      probe_run_hex = hashlib.sha256(
        f"{probe_run_id}:{plan.projections[0].identity.program_epoch}:{exercise}".encode("ascii")
      ).hexdigest()
      probe_req = cu_capture.open_v4_probe(port.abi, probe_dir, probe_run_hex)
    if exercise is not None:
      ex_kind, ex_act, ex_val, ex_hold = exercise
      ex_fn = port.abi._lib.bp_cu_exercise_v1
      ex_fn.restype = ctypes.c_int
      ex_fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
      assert int(ex_fn(port.abi._sim, ex_kind.encode(), ex_act, ex_val, ex_hold)) == 0
    if sentinel_outputs and plan.bindings is not None:
      for bname, sbytes in sentinel_outputs.items():
        b = plan.bindings[bname]
        assert len(sbytes) == b.size_bytes
        store.seed_hbm(b.base_iova, sbytes)
    if allow_patched_exec:
      validate_inputs(plan, inputs)
      group = TileGroup(
        plan.hw,
        context_count=plan.target["capabilities"]["context_count"],
        backend_kind="rtl",
        byte_store=store,
        boundary_ports={0: port},
      )
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle == max_cycles:
          raise RuntimeError("INCOMPLETE_TIMEOUT: profile initialization")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(plan.program, plan.bindings)
      committed = {p.identity.program_id: p for p in port.bound_exec_projections}
      epochs: dict[int, int] = {}
      pkgs: dict[str, Any] = {}
      for slot, loaded in plan.release.packages.items():
        (entry_k,) = loaded.view["binding_manifest"]["kernels"]
        pid = entry_k.get("linked_slot", {}).get("program_id")
        if pid in committed:
          epochs[pid] = committed[pid].identity.program_epoch
          pkgs[slot] = loaded
      prepared = program_prepare._upload(plan.release, pkgs, group.hbm, epochs)
      identities = prepared.attach(group.program_table, 0)
      for role in plan.entry.role_bindings.values():
        descriptors = (
          plan.descriptors if plan.scheduled_bindings is None else tuple(launch_descriptors(role))
        )
        slot = plan.slot_for(role)
        group.admission.register_launch(
          plan.entry.binding_id, role_id=role.role_id, identity=identities[slot], descriptors=descriptors
        )
      for name, data in inputs.items():
        store.seed_hbm(plan.bindings[name].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(plan.entry, input_bindings=plan.bindings)
    else:
      group, _prepared, cycle = plan.launch(port, store, inputs, max_cycles)
    window = drive_group(group, {0: port}, cycle, max_cycles)
    faults = _fault_records(group)
    pending = _residual_pending(group, {0: port})
    outputs: dict[str, bytes] = {}
    if plan.bindings is not None:
      for bname, b in plan.bindings.items():
        if "w" in b.permissions:
          outputs[bname] = store.read_hbm(b.base_iova, b.size_bytes)
    vme_results = []
    while (vr := port.read_vme_result()) is not None:
      vme_results.append(vr)
    last_edge = int(window.status["0"]["posedge_count"])
    return {
      "window": window,
      "faults": faults,
      "faulted": bool(faults or group.sequencer.faulted),
      "incomplete": window.incomplete,
      "pending": pending,
      "outputs": outputs,
      "vme_results": vme_results,
      "last_edge": last_edge,
      "probe_dir": probe_dir,
      "probe_req": None,
    }

  if enable_probe:
    with cu_capture.scoped_v4_probe_env(probe_dir, None):
      port = RtlTileBackend(
        0,
        library=lib,
        is_unit_stub=False,
        exec_projections=plan.projections,
        exec_target=cfg,
        exec_receipt_sha256=receipt_sha,
        incomplete_out_dir=out_dir / "incomplete",
      )
      try:
        res = _body(port)
      finally:
        port.close()
    res["probe_req"] = json.loads((probe_dir / "request.json").read_text(encoding="utf-8"))
    return res

  port = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=out_dir / "incomplete",
  )
  try:
    return _body(port)
  finally:
    port.close()


# ===========================================================================
# Case 1: Dynamic 2-order same-ELF (`P->Q` vs `Q->P`), delayed-last-reader WAR,
#         and v4 `cu_c2_n4` `binding_select` (`selector=0/1` pass, `selector=2` fault)
# ===========================================================================


def _build_case1_dyn2order(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  """Same-ELF dynamic 2-order kernel: reads S (0->P then Q; 1->Q then P), shared load/store PC."""
  name = "gen_v4_17_dyn2order"
  # 1024-B rounded Frame slots: S@0(2B), P@1024(256B), Q@2048(256B), YP@3072(256B), YQ@4096(256B).
  mlir_src = _generic_mlir(
    name,
    inputs=[("s", (1, 1)), ("p", (8, 16)), ("q", (8, 16))],
    outputs=[("yp", (8, 16)), ("yq", (8, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  asm_src = f"""/* V4-17 Case 1: Dynamic 2-order same-ELF (S=0 -> P->Q, S=1 -> Q->P). */
#include "cu_fuse.inc"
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
  CU_SUBMIT 2
  CN_WAIT 2
  lhu t2,0(a0)
  bne t2,x0,.Lq_first
{_add_a0("t0", 1024)}
{_add_a0("t1", 3072)}
  li t4,1024
  bne t4,x0,.Lloop_init
.Lq_first:
{_add_a0("t0", 2048)}
{_add_a0("t1", 4096)}
  li t4,-1024
.Lloop_init:
  li s0,2
.Louter:
  mv s1,t0
  mv s2,t1
  li s3,16
.Linner:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(s1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  vse16.v v6,(s2)
  addi s1,s1,16
  addi s2,s2,16
  addi s3,s3,-1
  bne s3,x0,.Linner
  add t0,t0,t4
  add t1,t1,t4
  addi s0,s0,-1
  bne s0,x0,.Louter
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CN_WAIT 4
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 0,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 2,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 256,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 256,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 256,
        "event": 3,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 256,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [1]}, {"after": [2]}, {"after": [3]}],
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 2, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 256, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 256, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 256, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 256, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "shape": [8, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "shape": [8, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [4]},
      {"op": "fmul", "in": [5, 5]},
      {"op": "narrow_rne", "in": [6]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [8, 16],
        "value_id": 3,
      },
      {
        "binding": 4,
        "l2_offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [8, 16],
        "value_id": 7,
      },
    ],
    "last_use": {"mode": "none"},
  }
  binding = _binding_envelope(
    name,
    ins=[("s", "S", [1, 1], 0), ("p", "P", [8, 16], 1), ("q", "Q", [8, 16], 2)],
    outs=[("yp", "YP", [8, 16], 3), ("yq", "YQ", [8, 16], 4)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
def test_v4_17_case1_dyn2order_same_elf_and_delayed_war() -> None:
  work = _fresh_dir("case1_dyn2order")
  rel_dir, _cfg_path, _cfg_obj = _build_case1_dyn2order(work, n=4)

  pkg_a_hash = json.loads((rel_dir / "A/package.json").read_text())["package_hash"]
  img_a_sha = hashlib.sha256((rel_dir / "A/image.elf").read_bytes()).hexdigest()

  p_lanes = make_asymmetric_bf16_lanes(8, 16, seed=11)
  q_lanes = make_asymmetric_bf16_lanes(8, 16, seed=29)
  p_bytes = bf16_pack(p_lanes)
  q_bytes = bf16_pack(q_lanes)

  ledger = OracleLedger()
  yp_exp = bf16_pack(eval_rvv_square_bf16(p_lanes, ledger))
  yq_exp = bf16_pack(eval_rvv_square_bf16(q_lanes, ledger))
  assert yp_exp != yq_exp

  access_by_sel: dict[int, dict[str, Any]] = {}
  for sel in (0, 1):
    s_bytes = struct.pack("<H", sel)
    sc, cp, lb, out_dir = _run_v4_scenario(
      work_dir=work / f"sel_{sel}",
      rel_dir=rel_dir,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"S": s_bytes, "P": p_bytes, "Q": q_bytes},
      epoch=17010 + sel,
    )
    assert json.loads((rel_dir / "A/package.json").read_text())["package_hash"] == pkg_a_hash
    assert hashlib.sha256((rel_dir / "A/image.elf").read_bytes()).hexdigest() == img_a_sha

    rep = check_v4_general_run(
      sc, cp, lb, out_dir, oracle=lambda _inps: {0: make_expected({"YP": yp_exp, "YQ": yq_exp}, ledger)}
    )
    assert rep["verdict"] == "PASS"
    access_by_sel[sel] = inspect_dyn2order_accesses(
      out_dir / "passive",
      slot_text_base=0,
      p_range=(1024, 1280),
      q_range=(2048, 2304),
      yp_range=(3072, 3328),
      yq_range=(4096, 4352),
    )

  a0, a1 = access_by_sel[0], access_by_sel[1]
  assert a0["p_load_pcs"] and a0["p_load_pcs"] == a0["q_load_pcs"] == a1["p_load_pcs"] == a1["q_load_pcs"]
  assert (
    a0["p_store_pcs"] and a0["p_store_pcs"] == a0["q_store_pcs"] == a1["p_store_pcs"] == a1["q_store_pcs"]
  )
  assert a0["p_max_edge"] < a0["q_min_edge"], f"S=0 expected P->Q, got {a0}"
  assert a1["q_max_edge"] < a1["p_min_edge"], f"S=1 expected Q->P, got {a1}"

  # Live delayed-last-reader WAR control via `hold_vec_read` on Frame SCR@2048 (R3-NOTE-3).
  lib, receipt_sha = _v4_lib_and_receipt(4)
  war_name = "gen_v4_17_war_ctrl"
  # 1024-B rounded slots: X@0(32B), Y@1024(32B), SCR@2048(32B).
  war_mlir = _generic_mlir(
    war_name,
    inputs=[("x", (1, 16))],
    outputs=[("y", (1, 16))],
    scratches=[("scr", (1, 16))],
    l1_bytes=4096,
    l2_bytes=8192,
  )
  war_asm = f"""/* V4-17 Case 1 live delayed-last-reader WAR control on Frame SCR@2048.
 * Pre-computes independent v8 = sq(X[0:8]) BEFORE the held load `vle16.v v2,(t0)`, so the
 * immediate overwrite `vse16.v v8,(t0)` has ZERO register RAW dependency on `v2` and genuinely
 * races in W4 while `hold_vec_read` holds `v2`. Final output Y[0:8] is computed from `v2` so
 * any WAR corruption turns Y[0:8] into X^4 != X^2 and fails bitwise oracle grading! */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl {war_name}
  .globl _start
_start:
{war_name}:
  CU_SUBMIT 0
  CN_WAIT 0
  /* Load X[0:8] -> v0, X[8:16] -> v1, and write original X into SCR@2048[0:32]. */
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(a0)
  addi t3,a0,16
  vle16.v v1,(t3)
{_add_a0("t0", 2048)}
  vse16.v v0,(t0)
  addi t1,t0,16
  vse16.v v1,(t1)
  /* Pre-compute independent overwrite payload v8 = sq(v0) and upper half v14 = sq(v1). */
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v0
  vsll.vi v4,v4,16
  vfmul.vv v6,v4,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v8,v6
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v10,v1
  vsll.vi v10,v10,16
  vfmul.vv v12,v10,v10
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v14,v12
  /* Genuine in-flight W4 WAR race: held last reader `v2` + immediate independent overwrite `v8`! */
  vle16.v v2,(t0)
  vse16.v v8,(t0)
  /* Compute Y[0:8] from `v2` (NOT `v8`): WAR corruption would yield sq(sq(X)) != sq(X)! */
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v16,v2
  vsll.vi v16,v16,16
  vfmul.vv v18,v16,v16
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v20,v18
{_add_a0("t2", 1024)}
  vse16.v v20,(t2)
  addi t4,t2,16
  vse16.v v14,(t4)
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  war_policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 0,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 32,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 32,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 32, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "shape": [1, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [1, 16],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "none"},
  }
  war_binding = _binding_envelope(
    war_name, ins=[("x", "X", [1, 16], 0)], outs=[("y", "Y", [1, 16], 1)], setup_policy=war_policy, n=4
  )
  war_rel, war_cfg_path, war_cfg = _build_custom_v4_release(
    work, war_name, war_mlir, war_asm, war_binding, 4
  )
  x_lanes = make_asymmetric_bf16_lanes(1, 16, seed=7)
  x_bytes = bf16_pack(x_lanes)
  war_ledger = OracleLedger()
  y_war_exp = bf16_pack(eval_rvv_square_bf16(x_lanes, war_ledger))

  plan_war = compile_cu(war_rel, "A", war_cfg_path, war_cfg, epoch=17020, pins=(0,))
  base_res = _run_direct_rtl_v4(
    plan=plan_war,
    cfg=war_cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"X": x_bytes},
    out_dir=work / "war_base",
    probe_run_id="v4_17_war_base",
  )
  assert not base_res["faulted"] and base_res["incomplete"] is None
  assert base_res["outputs"]["Y"] == y_war_exp

  base_req = base_res["probe_req"]
  assert base_req is not None
  target_vread_seq: int | None = None
  for row in iter_v4_probe_stream(
    base_res["probe_dir"] / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=base_req["streams"]["w4_payload"],
    run=str(base_req["run"]),
    instances=4,
    last_edge=base_res["last_edge"],
  ):
    if (
      row["path_kind"] == "vec_req"
      and int(row["addr"]) == _FRAME_CPU_BASE + 2048
      and int(str(row["byte_enable"]), 16) == 0
    ):
      target_vread_seq = int(str(row["req_id"]), 16) >> 8
      break
  assert target_vread_seq is not None, "could not locate vle16.v op_seq at SCR@2048"

  base_war = verify_delayed_last_reader_war(
    base_res["probe_dir"],
    2048,
    byte_length=16,
    target_read_op_seq=target_vread_seq,
    last_edge=base_res["last_edge"],
  )

  held_res = _run_direct_rtl_v4(
    plan=plan_war,
    cfg=war_cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"X": x_bytes},
    out_dir=work / "war_held",
    exercise=("hold_vec_read", 0, target_vread_seq, 48),
    probe_run_id="v4_17_war_held",
  )
  assert not held_res["faulted"] and held_res["incomplete"] is None
  assert held_res["outputs"]["Y"] == y_war_exp
  held_war = verify_delayed_last_reader_war(
    held_res["probe_dir"],
    2048,
    byte_length=16,
    target_read_op_seq=target_vread_seq,
    last_edge=held_res["last_edge"],
  )
  assert held_war["last_read_deliver_edge"] >= base_war["last_read_deliver_edge"] + 30
  assert held_war["earliest_post_read_write_issue_edge"] is not None
  assert held_war["earliest_post_read_write_issue_edge"] < held_war["last_read_deliver_edge"], (
    f"overwrite must issue BEFORE held read delivers to create a genuine W4 WAR race: {held_war}"
  )
  assert held_war["earliest_post_read_write_edge"] > held_war["last_read_deliver_edge"]
  assert held_war["earliest_post_read_write_edge"] >= base_war["earliest_post_read_write_edge"] + 30


def _build_case1_binding_select(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  """v4 `cu_c2_n4` `binding_select` (`offsets=[0, 32]`, `slice_bytes=32`): selector=0/1 valid, 2 OOB."""
  name = "gen_v4_17_binding_select"
  # 1024-B rounded slots: S@0(2B), X@1024(64B = 2x32B), Y@2048(32B).
  mlir_src = _generic_mlir(
    name, inputs=[("s", (1, 1)), ("x", (2, 16))], outputs=[("y", (1, 16))], l1_bytes=4096, l2_bytes=8192
  )
  asm_src = f"""/* V4-17 Case 1: v4 cu_c2_n4 binding_select (offsets=[0, 32], slice_bytes=32). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl {name}
  .globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  lhu t0,0(a0)
  slli t1,t0,5          /* l2_offset = selector * 32 */
  addi t2,t1,1024       /* frame_offset = 1024 + selector * 32 */
  li t3,32              /* length = 32 */
  addi s2,x0,1          /* token = 1 (event 1) */
  csrw CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t1
  csrw CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrw CN_CSR_NEXUS_CU_PARAM_LENGTH,t3
  csrw CN_CSR_NEXUS_CU_PARAM_TOKEN,s2
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  add t4,a0,t2
{_add_a0("t5", 2048)}
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t4)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  vse16.v v6,(t5)
  addi t4,t4,16
  addi t5,t5,16
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t4)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  vse16.v v6,(t5)
  CU_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 0,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 2,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 64,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 32,
        "event": 2,
      },
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [1]}],
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 2, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 64, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 32, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_select",
        "binding": 1,
        "offsets": [0, 32],
        "slice_bytes": 32,
        "dtype": "bf16",
        "shape": [1, 16],
        "layout": "contiguous_row_major",
        "selector_binding": 0,
        "selector_offset": 0,
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [1, 16],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "none"},
  }
  binding = _binding_envelope(
    name,
    ins=[("s", "S", [1, 1], 0), ("x", "X", [2, 16], 1)],
    outs=[("y", "Y", [1, 16], 2)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
def test_v4_17_case1_binding_select_pass_and_oob_zero_transfer() -> None:
  work = _fresh_dir("case1_binding_select")
  rel_dir, cfg_path, cfg = _build_case1_binding_select(work, n=4)
  lib, receipt_sha = _v4_lib_and_receipt(4)

  x0 = make_asymmetric_bf16_lanes(1, 16, seed=3)
  x1 = make_asymmetric_bf16_lanes(1, 16, seed=19)
  x_bytes = bf16_pack(x0) + bf16_pack(x1)

  y_by_sel: dict[int, bytes] = {}
  for sel, lanes in ((0, x0), (1, x1)):
    ledger = OracleLedger()
    y_exp = bf16_pack(eval_rvv_square_bf16(lanes, ledger))
    y_by_sel[sel] = y_exp
    sc, cp, lb, out_dir = _run_v4_scenario(
      work_dir=work / f"sel_{sel}",
      rel_dir=rel_dir,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"S": struct.pack("<H", sel), "X": x_bytes},
      epoch=17030 + sel,
    )

    def _oracle(
      _inps: Mapping[str, bytes], ye: bytes = y_exp, lg: OracleLedger = ledger
    ) -> Mapping[int, CuExpected]:
      return {0: make_expected({"Y": ye}, lg)}

    rep = check_v4_general_run(sc, cp, lb, out_dir, oracle=_oracle)
    assert rep["verdict"] == "PASS"
  assert y_by_sel[0] != y_by_sel[1]

  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=17032, pins=(0,))
  sentinel = bytes([0xA5, 0x5A]) * 16
  oob_res = _run_direct_rtl_v4(
    plan=plan,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"S": struct.pack("<H", 2), "X": x_bytes},
    out_dir=work / "sel_2_oob",
    sentinel_outputs={"Y": sentinel},
    probe_run_id="v4_17_bsel_oob",
  )
  assert oob_res["incomplete"] is None, "selector=2 timed out instead of controlled fault"
  assert oob_res["faulted"], "selector=2 did not fault in RTL"
  assert oob_res["outputs"]["Y"] == sentinel, "selector=2 mutated output sentinel Y"

  req = oob_res["probe_req"]
  assert req is not None
  submits = [
    row
    for row in iter_v4_probe_stream(
      oob_res["probe_dir"] / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=req["streams"]["mfe_w6"],
      run=str(req["run"]),
      instances=4,
      last_edge=oob_res["last_edge"],
    )
    if row["event_kind"] == "submit"
  ]
  assert all(row["direction"] == "inbound" and int(row["byte_length"]) == 2 for row in submits), (
    f"unexpected mfe_w6 submits on OOB selector=2: {submits}"
  )


# ===========================================================================
# Case 2: `{left_local, right_local, dual_local} x {vrf, preload}` (6 live runs)
# ===========================================================================


def _build_case2_local_operand_kernel(
  tmp_dir: Path, mode_kind: str, source: str, n: int = 4
) -> tuple[Path, Path, dict[str, Any]]:
  """Build Matmul(RVV(X), B) / Matmul(A, RVV(X)) / Matmul(RVV(X), RVV(Z)) over VRF or PRELOAD (k=4)."""
  name = f"gen_v4_17_c2_{mode_kind}_{source}"
  k_dim = 4
  mat_bytes = k_dim * 32  # 128 B
  # 1024-B rounded slots: A@0(128B), B@1024(128B), Y@2048(512B), LocA@3072(128B), LocB@4096(128B).
  mlir_src = _generic_mlir(
    name,
    inputs=[("a", (k_dim, 16)), ("b", (k_dim, 16))],
    outputs=[("y", (16, 16))],
    scratches=[("loc_a", (k_dim, 16)), ("loc_b", (k_dim, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )

  left_local = mode_kind in ("left_local", "dual_local")
  right_local = mode_kind in ("right_local", "dual_local")

  rvv_asm_parts: list[str] = []
  if left_local:
    rvv_asm_parts.append(
      f"""{_add_a0("t0", 0)}
{_add_a0("t1", 3072)}
  li t3,8
.Lprod_a:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
__cn_view_begin_3:
  vse16.v v6,(t1)
__cn_view_end_3:
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lprod_a"""
    )
  if right_local:
    v_idx = 4 if left_local else 3
    rvv_asm_parts.append(
      f"""{_add_a0("t0", 1024)}
{_add_a0("t1", 4096)}
  li t3,8
.Lprod_b:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfadd.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
__cn_view_begin_{v_idx}:
  vse16.v v6,(t1)
__cn_view_end_{v_idx}:
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lprod_b"""
    )

  a_off = 3072 if left_local else 0
  b_off = 4096 if right_local else 1024

  if source == "preload":
    load_a_blk = """  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32"""
    load_b_blk = """__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32"""
  else:
    load_a_blk = """  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32"""
    load_b_blk = """  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32"""

  asm_src = f"""/* V4-17 Case 2 ({mode_kind}, source={source}). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {name}
{chr(10).join(rvv_asm_parts)}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{_add_a0("t0", a_off)}
{_add_a0("t1", b_off)}
  li t3,2
.Lkloop:
{load_a_blk}
{load_b_blk}
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lkloop
  CN_SIGNAL_PHASE 0
{_add_a0("t1", 2048)}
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

  views: list[dict[str, Any]] = [
    {"offset": 0, "byte_length": mat_bytes, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": mat_bytes, "readable": True, "writable": True},
    {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
  ]
  loc_a_wr_view: int | None = None
  loc_a_rd_view: int | None = None
  loc_b_wr_view: int | None = None
  loc_b_rd_view: int | None = None
  if left_local:
    loc_a_wr_view = len(views)
    views.append({"offset": 3072, "byte_length": mat_bytes, "readable": True, "writable": True})
  if right_local:
    loc_b_wr_view = len(views)
    views.append({"offset": 4096, "byte_length": mat_bytes, "readable": True, "writable": True})
  if left_local:
    loc_a_rd_view = len(views)
    views.append({"offset": 3072, "byte_length": mat_bytes, "readable": True, "writable": False})
  if right_local:
    loc_b_rd_view = len(views)
    views.append({"offset": 4096, "byte_length": mat_bytes, "readable": True, "writable": False})

  chain_def: dict[str, Any] = {
    "phase": 0,
    "family": "reference",
    "m": 16,
    "n": 16,
    "k": k_dim,
    "m_mask": 0xFFFF,
    "n_mask": 0xFFFF,
    "source": source,
  }
  if source == "preload":
    chain_def.update(
      {
        "slice_k": k_dim,
        "first_group": 0,
        "a_view": loc_a_rd_view if left_local else 0,
        "b_view": loc_b_rd_view if right_local else 1,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 32,
        "b_stride": 32,
        "a_ref": loc_a_wr_view if left_local else 0,
        "b_ref": loc_b_wr_view if right_local else 1,
      }
    )

  values: list[dict[str, Any]] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": mat_bytes,
      "dtype": "bf16",
      "shape": [k_dim, 16],
      "layout": "k_major",
    },
    {
      "op": "binding_in",
      "binding": 1,
      "offset": 0,
      "byte_length": mat_bytes,
      "dtype": "bf16",
      "shape": [k_dim, 16],
      "layout": "k_major",
    },
  ]
  a_val_id = 0
  b_val_id = 1
  if left_local:
    w_id = len(values)
    values.append({"op": "widen_bf16_fp32", "in": [0]})
    m_id = len(values)
    values.append({"op": "fmul", "in": [w_id, w_id]})
    a_val_id = len(values)
    values.append({"op": "narrow_rne", "in": [m_id]})
  if right_local:
    w_id = len(values)
    values.append({"op": "widen_bf16_fp32", "in": [1]})
    ad_id = len(values)
    values.append({"op": "fadd", "in": [w_id, w_id]})
    b_val_id = len(values)
    values.append({"op": "narrow_rne", "in": [ad_id]})
  acc_id = len(values)
  values.append({"op": "chain_acc", "chain": 0, "occurrence": 0})
  out_id = len(values)
  values.append({"op": "narrow_rne", "in": [acc_id]})

  policy: dict[str, Any] = {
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
        "byte_length": mat_bytes,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": mat_bytes,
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
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": views,
    "chains": [chain_def],
    "values": values,
    "chain_inputs": [
      {
        "a_src": "local" if left_local else "external",
        "a": a_val_id,
        "b_src": "local" if right_local else "external",
        "b": b_val_id,
      }
    ],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": out_id,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  binding = _binding_envelope(
    name,
    ins=[("a", "A", [k_dim, 16], 0), ("b", "B", [k_dim, 16], 1)],
    outs=[("y", "Y", [16, 16], 2)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
@pytest.mark.parametrize("mode_kind", ["left_local", "right_local", "dual_local"])
@pytest.mark.parametrize("source", ["vrf", "preload"])
def test_v4_17_case2_local_operands_vrf_and_preload(mode_kind: str, source: str) -> None:
  work = _fresh_dir(f"case2_{mode_kind}_{source}")
  rel_dir, _cfg_path, _cfg_obj = _build_case2_local_operand_kernel(work, mode_kind, source, n=4)

  a_lanes = make_asymmetric_bf16_lanes(4, 16, seed=13)
  b_lanes = make_asymmetric_bf16_lanes(4, 16, seed=31)
  a_bytes = bf16_pack(a_lanes)
  b_bytes = bf16_pack(b_lanes)

  ledger = OracleLedger()
  a_eff = (
    bf16_pack(eval_rvv_square_bf16(a_lanes, ledger))
    if mode_kind in ("left_local", "dual_local")
    else a_bytes
  )
  b_eff = (
    bf16_pack(eval_rvv_add_bf16(b_lanes, b_lanes, ledger))
    if mode_kind in ("right_local", "dual_local")
    else b_bytes
  )
  y_exp = bf16_pack(
    eval_vme_matmul_bf16(
      a_eff, b_eff, m=16, n=16, k=4, a_stride=32, b_stride=32, tk_schedule=(2, 2), ledger=ledger
    )
  )

  sc, cp, lb, out_dir = _run_v4_scenario(
    work_dir=work / "run",
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_bytes, "B": b_bytes},
    epoch=17100
    + (0 if source == "vrf" else 10)
    + ("left_local", "right_local", "dual_local").index(mode_kind),
  )

  adm = json.loads((out_dir / "passive/window.json").read_text())["admissions"][0]["owner"]
  owner = (int(adm["ctx_slot"]), int(adm["ctx_generation"]))
  preload_spec = None
  if source == "preload":
    preload_spec = {
      owner: {
        "sides": {
          "A": "local_frame" if mode_kind in ("left_local", "dual_local") else "external_move",
          "B": "local_frame" if mode_kind in ("right_local", "dual_local") else "external_move",
        },
        "expected_locks": 2,
        "expect_ordinary_vle_bypass": True,
      }
    }

  rep = check_v4_general_run(
    sc,
    cp,
    lb,
    out_dir,
    oracle=lambda _inps: {0: make_expected({"Y": y_exp}, ledger)},
    expected_chain_macs_by_owner={owner: {0: 1024}},
    expected_preload_specs_by_owner=preload_spec,
  )
  assert rep["verdict"] == "PASS"


# ===========================================================================
# Case 3: `(A @ B) @ C` direct matrix relay (NO identity post-op), 2 phases
#         reusing bank 0 with 2 distinct VTZERO seeds, VRF AND PRELOAD
# ===========================================================================


def _build_case3_chained_matmul(
  tmp_dir: Path, stage2_source: str, n: int = 4
) -> tuple[Path, Path, dict[str, Any]]:
  """(A @ B) @ C: Chain 0 (16x16x4, bank 0) -> P -> transpose PK -> Chain 1 (16x16x16, bank 0) -> Y."""
  name = f"gen_v4_17_c3_ab_c_{stage2_source}"
  # 1024-B rounded slots: A@0(128B), B@1024(128B), C@2048(512B), Y@3072(512B), P@4096(512B), PK@5120(512B).
  mlir_src = _generic_mlir(
    name,
    inputs=[("a", (4, 16)), ("b", (4, 16)), ("c", (16, 16))],
    outputs=[("y", (16, 16))],
    scratches=[("p_buf", (16, 16)), ("pk_buf", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  tr_inner = "\n".join(f"  lhu t4,{2 * col}(t0)\n  sh t4,{32 * col}(t1)" for col in range(16))
  if stage2_source == "preload":
    s2_load = """  CN_VSET_E16_M2 16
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
  addi t1,t1,32"""
  else:
    s2_load = """  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32"""

  asm_src = f"""/* V4-17 Case 3: (A @ B) @ C direct matrix relay, 2 phases bank 0 ({stage2_source}). */
#include "cu_fuse.inc"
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
  CU_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 0
  /* Phase 0: Chain 0 (bank 0) = A @ B (16x16x4) -> P@4096 */
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,2
.Lc0_mac:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0_mac
{_add_a0("t1", 4096)}
  li t0,0
  li t3,16
.Lc0_dr:
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc0_dr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 4

  /* Direct scalar transpose P@4096 -> PK@5120 (NO identity RVV post-op!) */
{_add_a0("t0", 4096)}
{_add_a0("t1", 5120)}
  li t3,16
.Ltr:
__cn_view_begin_5:
{tr_inner}
__cn_view_end_5:
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr

  /* Phase 1: Chain 1 (reuses bank 0 with distinct 2nd VTZERO 0 seed) = PK @ C (16x16x16) -> Y@3072 */
  CU_SUBMIT 5
  CN_WAIT 5
  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
{_add_a0("t0", 5120)}
{_add_a0("t1", 2048)}
  li t3,8
.Lc1_mac:
{s2_load}
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc1_mac
{_add_a0("t1", 3072)}
  li t0,0
  li t3,16
.Lc1_dr:
  CU_ACC_MODE
  CU_SELECT 5
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc1_dr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6
  CU_FINISH 7
"""

  c1_def: dict[str, Any] = {
    "phase": 1,
    "family": "reference",
    "m": 16,
    "n": 16,
    "k": 16,
    "m_mask": 0xFFFF,
    "n_mask": 0xFFFF,
    "source": stage2_source,
  }
  if stage2_source == "preload":
    c1_def.update(
      {
        "slice_k": 16,
        "first_group": 0,
        "a_view": 6,
        "b_view": 2,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 32,
        "b_stride": 32,
        "a_ref": 5,
        "b_ref": 2,
      }
    )

  policy: dict[str, Any] = {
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
        "byte_length": 128,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 128,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 2,
      },
      {"kind": "phase", "instances": 1, "event": 3},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 4},
      {"kind": "phase", "instances": 1, "event": 5},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 6},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 512,
        "event": 7,
      },
    ],
    "events": [
      {"after": []},
      {"after": [0]},
      {"after": [1]},
      {"after": [0, 1]},
      {"after": [3]},
      {"after": [2, 4]},
      {"after": [5]},
      {"after": [6]},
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
      {"offset": 0, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 5120, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 5120, "byte_length": 512, "readable": True, "writable": False},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
      c1_def,
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [3]},
      {"op": "transpose", "in": [4]},
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [6]},
    ],
    "chain_inputs": [
      {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
      {"a_src": "local", "a": 5, "b_src": "external", "b": 2},
    ],
    "outputs": [
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 7,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  binding = _binding_envelope(
    name,
    ins=[("a", "A", [4, 16], 0), ("b", "B", [4, 16], 1), ("c", "C", [16, 16], 2)],
    outs=[("y", "Y", [16, 16], 3)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
def test_v4_17_case3_chained_matmul_bank0_reuse_vrf_and_preload() -> None:
  work = _fresh_dir("case3_chained_ab_c")
  a_bytes = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=5))
  b_bytes = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=17))
  c_bytes = bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=23))

  ledger = OracleLedger()
  p_lanes = eval_vme_matmul_bf16(
    a_bytes, b_bytes, m=16, n=16, k=4, a_stride=32, b_stride=32, tk_schedule=(2, 2), ledger=ledger
  )
  pk_bytes = bf16_pack(eval_transpose_2d(p_lanes, 16, 16))
  y_exp = bf16_pack(
    eval_vme_matmul_bf16(
      pk_bytes, c_bytes, m=16, n=16, k=16, a_stride=32, b_stride=32, tk_schedule=(2,) * 8, ledger=ledger
    )
  )

  observed_outputs: dict[str, bytes] = {}
  for idx, src in enumerate(("vrf", "preload")):
    rel_dir, _cp, _cfg = _build_case3_chained_matmul(work / src, src, n=4)
    sc, cp, lb, out_dir = _run_v4_scenario(
      work_dir=work / f"run_{src}",
      rel_dir=rel_dir,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"A": a_bytes, "B": b_bytes, "C": c_bytes},
      epoch=17200 + idx,
    )

    adm = json.loads((out_dir / "passive/window.json").read_text())["admissions"][0]["owner"]
    owner = (int(adm["ctx_slot"]), int(adm["ctx_generation"]))
    preload_spec = (
      {owner: {"sides": {"A": "local_frame", "B": "external_move"}, "expected_locks": 2}}
      if src == "preload"
      else None
    )
    rep = check_v4_general_run(
      sc,
      cp,
      lb,
      out_dir,
      oracle=lambda _inps: {0: make_expected({"Y": y_exp}, ledger)},
      expected_chain_macs_by_owner={owner: {0: 1024, 1: 4096}},
      expected_seed_count_by_owner={owner: 2},
      expected_reused_banks_by_owner={owner: {0}},
      expected_preload_specs_by_owner=preload_spec,
    )
    assert rep["verdict"] == "PASS"
    observed_outputs[src] = (out_dir / "passive/ctx0_Y.bin").read_bytes()

  assert observed_outputs["vrf"] == observed_outputs["preload"] == y_exp


# ===========================================================================
# Case 4: `(A @ B) + (C @ D)` confluence + shared fanout `Y1 = P + E`,
#         disjoint VME-OF at P[0,0] and VME-NV at Q[1,1] -> vme_flags == 0x14
# ===========================================================================


def _build_case4_confluence_fanout(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  """Chain 0 (16x16x4 -> P), Chain 1 (16x16x6 -> Q), Y0 = P + Q, Y1 = P + E."""
  name = "gen_v4_17_c4_confluence"
  # 1024-B slots: A@0, B@1024, C@2048, D@3072, E@4096, Y0@5120, Y1@6144, P@7168, Q@8192.
  mlir_src = _generic_mlir(
    name,
    inputs=[("a", (4, 16)), ("b", (4, 16)), ("c", (6, 16)), ("d", (6, 16)), ("e", (16, 16))],
    outputs=[("y0", (16, 16)), ("y1", (16, 16))],
    scratches=[("p_buf", (16, 16)), ("q_buf", (16, 16))],
    l1_bytes=16384,
    l2_bytes=16384,
  )
  asm_src = f"""/* V4-17 Case 4: (A @ B) + (C @ D) confluence + fanout Y1 = P + E. */
#include "cu_fuse.inc"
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
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CN_WAIT 4
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 5
  CN_WAIT 5
  CU_SUBMIT 6
  CU_SUBMIT 7
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  CU_SELECT 3
  VTZERO 0

{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,2
.Lc0_mac:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0_mac

{_add_a0("t0", 2048)}
{_add_a0("t1", 3072)}
  li t3,3
.Lc1_mac:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc1_mac

  CU_CLOSE 0,2,7168
  CU_CLOSE 1,5,8192
  CN_WAIT 6
  CN_WAIT 7

{_add_a0("t0", 7168)}
{_add_a0("t1", 8192)}
{_add_a0("t2", 5120)}
  li t3,32
.Ladd_pq:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vle16.v v1,(t1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vzext.vf2 v4,v1
  vsll.vi v4,v4,16
  vfadd.vv v6,v2,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v8,v6
  vse16.v v8,(t2)
  addi t0,t0,16
  addi t1,t1,16
  addi t2,t2,16
  addi t3,t3,-1
  bne t3,x0,.Ladd_pq

{_add_a0("t0", 7168)}
{_add_a0("t1", 4096)}
{_add_a0("t2", 6144)}
  li t3,32
.Ladd_pe:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vle16.v v1,(t1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vzext.vf2 v4,v1
  vsll.vi v4,v4,16
  vfadd.vv v6,v2,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v8,v6
  vse16.v v8,(t2)
  addi t0,t0,16
  addi t1,t1,16
  addi t2,t2,16
  addi t3,t3,-1
  bne t3,x0,.Ladd_pe

  CU_SUBMIT 8
  CN_WAIT 8
  CU_SUBMIT 9
  CN_WAIT 9
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 2,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 128,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 128,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 192,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 192,
        "event": 3,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 512,
        "event": 4,
      },
      {"kind": "phase", "instances": 2, "event": 5},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 6},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 7},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 5,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 5120,
        "byte_length": 512,
        "event": 8,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 6,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 6144,
        "byte_length": 512,
        "event": 9,
      },
    ],
    "events": [
      {"after": []},
      {"after": [0]},
      {"after": [1]},
      {"after": [2]},
      {"after": [3]},
      {"after": [0, 1, 2, 3]},
      {"after": [5]},
      {"after": [5]},
      {"after": [6, 7]},
      {"after": [4, 6, 8]},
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
      {"offset": 0, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 192, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 192, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 5120, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 6144, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 7168, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 8192, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 6,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 192,
        "dtype": "bf16",
        "shape": [6, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 3,
        "offset": 0,
        "byte_length": 192,
        "dtype": "bf16",
        "shape": [6, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 4,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [5]},
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [7]},
      {"op": "widen_bf16_fp32", "in": [6]},
      {"op": "widen_bf16_fp32", "in": [8]},
      {"op": "fadd", "in": [9, 10]},
      {"op": "narrow_rne", "in": [11]},
      {"op": "widen_bf16_fp32", "in": [4]},
      {"op": "fadd", "in": [9, 13]},
      {"op": "narrow_rne", "in": [14]},
    ],
    "chain_inputs": [
      {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
      {"a_src": "external", "a": 2, "b_src": "external", "b": 3},
    ],
    "outputs": [
      {
        "binding": 5,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 12,
      },
      {
        "binding": 6,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 15,
      },
    ],
    "last_use": {"mode": "whole_task"},
  }
  binding = _binding_envelope(
    name,
    ins=[
      ("a", "A", [4, 16], 0),
      ("b", "B", [4, 16], 1),
      ("c", "C", [6, 16], 2),
      ("d", "D", [6, 16], 3),
      ("e", "E", [16, 16], 4),
    ],
    outs=[("y0", "Y0", [16, 16], 5), ("y1", "Y1", [16, 16], 6)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
def test_v4_17_case4_confluence_disjoint_flags_and_fanout() -> None:
  work = _fresh_dir("case4_confluence")
  rel_dir, _cp, _cfg = _build_case4_confluence_fanout(work, n=4)

  a_list = list(make_asymmetric_bf16_lanes(4, 16, seed=2))
  b_list = list(make_asymmetric_bf16_lanes(4, 16, seed=4))
  for kk in range(4):
    a_list[kk * 16 + 0] = BF16_MAX if kk == 0 else BF16_POS_ZERO
    b_list[kk * 16 + 0] = BF16_MAX if kk == 0 else BF16_POS_ZERO

  c_list = list(make_asymmetric_bf16_lanes(6, 16, seed=6))
  d_list = list(make_asymmetric_bf16_lanes(6, 16, seed=8))
  c_list[0 * 16 + 1] = BF16_SNAN
  d_list[0 * 16 + 1] = BF16_ONE

  e_lanes = make_asymmetric_bf16_lanes(16, 16, seed=10)
  a_bytes, b_bytes = bf16_pack(a_list), bf16_pack(b_list)
  c_bytes, d_bytes = bf16_pack(c_list), bf16_pack(d_list)
  e_bytes = bf16_pack(e_lanes)

  ledger = OracleLedger()
  p_lanes = eval_vme_matmul_bf16(
    a_bytes, b_bytes, m=16, n=16, k=4, a_stride=32, b_stride=32, tk_schedule=(2, 2), ledger=ledger
  )
  assert ledger.vme_flags == FLAG_OF
  q_lanes = eval_vme_matmul_bf16(
    c_bytes, d_bytes, m=16, n=16, k=6, a_stride=32, b_stride=32, tk_schedule=(2, 2, 2), ledger=ledger
  )
  assert ledger.vme_flags == (FLAG_OF | FLAG_NV) == 0x14
  y0_exp = bf16_pack(eval_rvv_add_bf16(p_lanes, q_lanes, ledger))
  y1_exp = bf16_pack(eval_rvv_add_bf16(p_lanes, e_lanes, ledger))
  assert y0_exp != y1_exp

  sc, cp, lb, out_dir = _run_v4_scenario(
    work_dir=work / "run",
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_bytes, "B": b_bytes, "C": c_bytes, "D": d_bytes, "E": e_bytes},
    epoch=17300,
  )
  adm = json.loads((out_dir / "passive/window.json").read_text())["admissions"][0]["owner"]
  owner = (int(adm["ctx_slot"]), int(adm["ctx_generation"]))
  rep = check_v4_general_run(
    sc,
    cp,
    lb,
    out_dir,
    oracle=lambda _inps: {0: make_expected({"Y0": y0_exp, "Y1": y1_exp}, ledger)},
    expected_chain_macs_by_owner={owner: {0: 1024, 1: 1536}},
  )
  assert rep["verdict"] == "PASS"
  hw_flags = rep["flags"][0]
  assert hw_flags["vme"] == 0x14 and hw_flags["rvv"] == ledger.rvv_flags


# ===========================================================================
# Case 5: Alternate-layout & alternate-register `Matmul -> RVV -> Matmul`
#         on Slot B AND dual-context (`ctx0 -> Slot A, ctx1 -> Slot B`)
# ===========================================================================


def _build_case5_alt_layout_mrm(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  """Alternate-layout & alternate-register 2-phase fanout Matmul -> RVV -> Matmul (distinct from Ex5)."""
  name = "gen_v4_17_c5_alt_mrm"
  # 1024-B slots: A@0, B@1024, D@2048, W0@3072, W1@4096, Y0@5120, Y1@6144, C@7168, T@8192, TK@9216.
  mlir_src = _generic_mlir(
    name,
    inputs=[("a", (4, 16)), ("b", (4, 16)), ("d", (16, 16)), ("w0", (16, 16)), ("w1", (16, 16))],
    outputs=[("y0", (16, 16)), ("y1", (16, 16))],
    scratches=[("c_buf", (16, 16)), ("t_buf", (16, 16)), ("tk_buf", (16, 16))],
    l1_bytes=16384,
    l2_bytes=16384,
  )
  tr_inner = "\n".join(f"  lhu s8,{2 * col}(s4)\n  sh s8,{32 * col}(s5)" for col in range(16))
  asm_src = f"""/* V4-17 Case 5: Alt-layout & alt-reg Matmul -> RVV -> Matmul (2 phases, fanout). */
#include "cu_fuse.inc"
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
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CN_WAIT 4
  CN_SIGNAL_PHASE 0

  CU_SUBMIT 5
  CN_WAIT 5
  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{_add_a0("s4", 0)}
{_add_a0("s5", 1024)}
  li s6,2
.Lp0_mac:
  CN_VSET_E16_M2 16
  vle16.v v8,(s4)
  addi s4,s4,32
  vle16.v v12,(s4)
  addi s4,s4,32
  vle16.v v16,(s5)
  addi s5,s5,32
  vle16.v v20,(s5)
  addi s5,s5,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi s6,s6,-1
  bne s6,x0,.Lp0_mac
  CU_CLOSE 0,2,7168
  CN_WAIT 6

{_add_a0("s4", 7168)}
{_add_a0("s5", 2048)}
{_add_a0("s6", 8192)}
  li s7,32
.Lrvv_add:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v10,(s4)
  vle16.v v11,(s5)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v12,v10
  vsll.vi v12,v12,16
  vzext.vf2 v14,v11
  vsll.vi v14,v14,16
  vfadd.vv v18,v12,v14
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v26,v18
  vse16.v v26,(s6)
  addi s4,s4,16
  addi s5,s5,16
  addi s6,s6,16
  addi s7,s7,-1
  bne s7,x0,.Lrvv_add

{_add_a0("s4", 8192)}
{_add_a0("s5", 9216)}
  li s6,16
.Ltr:
{tr_inner}
  addi s4,s4,32
  addi s5,s5,2
  addi s6,s6,-1
  bne s6,x0,.Ltr

  CU_SUBMIT 7
  CN_WAIT 7
  CU_SUBMIT 8
  CU_SUBMIT 9
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  CU_SELECT 6
  VTZERO 0

{_add_a0("s4", 9216)}
{_add_a0("s5", 3072)}
{_add_a0("s6", 4096)}
  li s7,8
.Lp1_mac:
  CN_VSET_E16_M2 16
  vle16.v v8,(s4)
  addi s4,s4,32
  vle16.v v12,(s4)
  addi s4,s4,32
  vle16.v v16,(s5)
  addi s5,s5,32
  vle16.v v20,(s5)
  addi s5,s5,32
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  CN_VSET_E16_M2 16
  vle16.v v16,(s6)
  addi s6,s6,32
  vle16.v v20,(s6)
  addi s6,s6,32
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,8,16
  addi s7,s7,-1
  bne s7,x0,.Lp1_mac

  CU_CLOSE 1,5,5120
  CU_CLOSE 2,8,6144
  CN_WAIT 8
  CN_WAIT 9
  CU_SUBMIT 10
  CN_WAIT 10
  CU_SUBMIT 11
  CN_WAIT 11
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 2,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 128,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 128,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 512,
        "event": 3,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 512,
        "event": 4,
      },
      {"kind": "phase", "instances": 1, "event": 5},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 6},
      {"kind": "phase", "instances": 2, "event": 7},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 8},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 9},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 5,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 5120,
        "byte_length": 512,
        "event": 10,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 6,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 6144,
        "byte_length": 512,
        "event": 11,
      },
    ],
    "events": [
      {"after": []},
      {"after": [0]},
      {"after": [1]},
      {"after": [2]},
      {"after": [3]},
      {"after": [0, 1]},
      {"after": [5]},
      {"after": [2, 3, 4, 6]},
      {"after": [7]},
      {"after": [7]},
      {"after": [8]},
      {"after": [9, 10]},
    ],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
      {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
      {"chain": 2, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 2, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 2, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 5120, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 6144, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 7168, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 8192, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 9216, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
      {
        "phase": 1,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 16,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
      {
        "phase": 1,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 16,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      },
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "contiguous_row_major",
      },
      {
        "op": "binding_in",
        "binding": 3,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 4,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [5]},
      {"op": "widen_bf16_fp32", "in": [6]},
      {"op": "widen_bf16_fp32", "in": [2]},
      {"op": "fadd", "in": [7, 8]},
      {"op": "narrow_rne", "in": [9]},
      {"op": "transpose", "in": [10]},
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [12]},
      {"op": "chain_acc", "chain": 2, "occurrence": 0},
      {"op": "narrow_rne", "in": [14]},
    ],
    "chain_inputs": [
      {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
      {"a_src": "local", "a": 11, "b_src": "external", "b": 3},
      {"a_src": "local", "a": 11, "b_src": "external", "b": 4},
    ],
    "outputs": [
      {
        "binding": 5,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 13,
      },
      {
        "binding": 6,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 15,
      },
    ],
    "last_use": {"mode": "whole_task"},
  }
  binding = _binding_envelope(
    name,
    ins=[
      ("a", "A", [4, 16], 0),
      ("b", "B", [4, 16], 1),
      ("d", "D", [16, 16], 2),
      ("w0", "W0", [16, 16], 3),
      ("w1", "W1", [16, 16], 4),
    ],
    outs=[("y0", "Y0", [16, 16], 5), ("y1", "Y1", [16, 16], 6)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


def _eval_case5_oracle(
  a_bytes: bytes, b_bytes: bytes, d_bytes: bytes, w0_bytes: bytes, w1_bytes: bytes
) -> CuExpected:
  ledger = OracleLedger()
  c_lanes = eval_vme_matmul_bf16(
    a_bytes, b_bytes, m=16, n=16, k=4, a_stride=32, b_stride=32, tk_schedule=(2, 2), ledger=ledger
  )
  t_lanes = eval_rvv_add_bf16(c_lanes, bf16_unpack(d_bytes), ledger)
  tk_bytes = bf16_pack(eval_transpose_2d(t_lanes, 16, 16))
  y0 = bf16_pack(
    eval_vme_matmul_bf16(
      tk_bytes, w0_bytes, m=16, n=16, k=16, a_stride=32, b_stride=32, tk_schedule=(2,) * 8, ledger=ledger
    )
  )
  y1 = bf16_pack(
    eval_vme_matmul_bf16(
      tk_bytes, w1_bytes, m=16, n=16, k=16, a_stride=32, b_stride=32, tk_schedule=(2,) * 8, ledger=ledger
    )
  )
  return make_expected({"Y0": y0, "Y1": y1}, ledger)


@requires_v4_builds
def test_v4_17_case5_alt_layout_slot_b_and_dual_context() -> None:
  work = _fresh_dir("case5_alt_layout")
  rel_dir, _cp, _cfg = _build_case5_alt_layout_mrm(work, n=4)

  a0 = list(make_asymmetric_bf16_lanes(4, 16, seed=1))
  b0 = list(make_asymmetric_bf16_lanes(4, 16, seed=3))
  for kk in range(4):
    a0[kk * 16 + 0] = BF16_MAX if kk == 0 else BF16_POS_ZERO
    b0[kk * 16 + 0] = BF16_MAX if kk == 0 else BF16_POS_ZERO
  in_c0 = {
    "A": bf16_pack(a0),
    "B": bf16_pack(b0),
    "D": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=5)),
    "W0": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=7)),
    "W1": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=9)),
  }
  exp_c0 = _eval_case5_oracle(in_c0["A"], in_c0["B"], in_c0["D"], in_c0["W0"], in_c0["W1"])

  in_c1 = {
    "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=21)),
    "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=23)),
    "D": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=25)),
    "W0": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=27)),
    "W1": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=29)),
  }
  exp_c1 = _eval_case5_oracle(in_c1["A"], in_c1["B"], in_c1["D"], in_c1["W0"], in_c1["W1"])
  assert exp_c0.vme_flags != exp_c1.vme_flags

  sc_b, cp_b, lb_b, out_b = _run_v4_scenario(
    work_dir=work / "slot_b_only",
    rel_dir=rel_dir,
    n=4,
    mode="ctx1",
    pins=[1],
    slots_by_context={1: "B"},
    inputs={f"ctx1_{k}": v for k, v in in_c1.items()},
    epoch=17400,
    max_cycles=120000,
  )
  adm_b = json.loads((out_b / "passive/window.json").read_text())["admissions"][0]["owner"]
  own_b = (int(adm_b["ctx_slot"]), int(adm_b["ctx_generation"]))
  rep_b = check_v4_general_run(
    sc_b,
    cp_b,
    lb_b,
    out_b,
    oracle=lambda _i: {1: exp_c1},
    expected_chain_macs_by_owner={own_b: {0: 1024, 1: 4096, 2: 4096}},
    expected_slots_by_owner={own_b: "B"},
  )
  assert rep_b["verdict"] == "PASS"
  assert rep_b["executed_slots"]["executed_slots_set"] == ["B"]

  dual_inps = {**in_c0, **{f"ctx1_{k}": v for k, v in in_c1.items()}}
  sc_d, cp_d, lb_d, out_d = _run_v4_scenario(
    work_dir=work / "dual_ab",
    rel_dir=rel_dir,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inps,
    epoch=17401,
    max_cycles=160000,
  )
  adms = json.loads((out_d / "passive/window.json").read_text())["admissions"]
  owners = {(int(a["owner"]["ctx_slot"]), int(a["owner"]["ctx_generation"])) for a in adms}
  expected_macs = {p: {0: 1024, 1: 4096, 2: 4096} for p in owners}
  expected_slots = {p: ("A" if p[0] == 0 else "B") for p in owners}
  rep_d = check_v4_general_run(
    sc_d,
    cp_d,
    lb_d,
    out_d,
    oracle=lambda _i: {0: exp_c0, 1: exp_c1},
    expected_chain_macs_by_owner=expected_macs,
    expected_slots_by_owner=expected_slots,
  )
  assert rep_d["verdict"] == "PASS"
  assert rep_d["executed_slots"]["distinct_slots_executed"] is True
  flags_by_ctx = {int(r["ctx_slot"]): (int(r["vme"]), int(r["rvv"])) for r in rep_d["flags"]}
  assert flags_by_ctx[0] == (exp_c0.vme_flags, exp_c0.rvv_flags)
  assert flags_by_ctx[1] == (exp_c1.vme_flags, exp_c1.rvv_flags)


# ===========================================================================
# Case 6: Non-built-in affine fusion `3.0*(A@B) - 1.5` (out-of-place & in-place)
# ===========================================================================


def _build_case6_custom_affine(
  tmp_dir: Path, *, inplace: bool, n: int = 4
) -> tuple[Path, Path, dict[str, Any]]:
  """Non-built-in affine `3.0 * (A @ B) - 1.5` (`sw -> vle32.v` constants + `vzext.vf2 + vsll.vi 16`)."""
  name = f"gen_v4_17_c6_affine_{'inplace' if inplace else 'oop'}"
  # 1024-B slots: A@0(128B), B@1024(128B), Y@2048(512B), C_buf@3072(512B), CONSTS@4096(64B).
  c_off = 2048 if inplace else 3072
  mlir_src = _generic_mlir(
    name,
    inputs=[("a", (4, 16)), ("b", (4, 16))],
    outputs=[("y", (16, 16))],
    scratches=[("c_buf", (16, 16)), ("consts", (2, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  sw_scale = "\n".join(f"  sw t4,{4 * lane}(t0)" for lane in range(8))
  sw_bias = "\n".join(f"  sw t5,{4 * lane}(t1)" for lane in range(8))
  if n > 1:
    seed_block = "  CU_SELECT 0\n  VTZERO 0"
    mac_block = "  CU_SELECT 1\n  VTFMM_ALT 0,8,16"
    close_block = f"  CU_CLOSE 0,2,{c_off}"
  else:
    seed_block = "__cn_op_begin_0:\n  VTZERO 0\n__cn_op_end_0:"
    mac_block = "__cn_op_begin_1:\n  VTFMM_ALT 0,8,16\n__cn_op_end_1:"
    close_block = f"""  li t1,{c_off}
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldrain_n1:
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
  bne t3,x0,.Ldrain_n1
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0"""
  asm_src = f"""/* V4-17 Case 6: Non-built-in affine 3.0*(A@B) - 1.5 (inplace={inplace}, n={n}). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
{seed_block}
{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,2
.Lkloop:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
{mac_block}
  addi t3,t3,-1
  bne t3,x0,.Lkloop
  CN_SIGNAL_PHASE 0
{close_block}
  CN_WAIT 3

{_add_a0("t0", 4096)}
  addi t1,t0,32
  li t4,0x40400000
  li t5,0xBFC00000
{sw_scale}
{sw_bias}
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v10,(t0)
  vle32.v v12,(t1)

{_add_a0("t0", c_off)}
{_add_a0("t1", 2048)}
  li t3,32
.Laff:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v10
  vfadd.vv v6,v4,v12
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v8,v6
  vse16.v v8,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Laff
  CU_FINISH 4
"""
  policy: dict[str, Any] = {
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
        "byte_length": 128,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 128,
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
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 64, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [2]},
      {"op": "widen_bf16_fp32", "in": [3]},
      {"op": "const_fp32", "bits": FP32_THREE},
      {"op": "fmul", "in": [4, 5]},
      {"op": "const_fp32", "bits": FP32_NEG_1P5},
      {"op": "fadd", "in": [6, 7]},
      {"op": "narrow_rne", "in": [8]},
    ],
    "chain_inputs": [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 9,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  binding = _binding_envelope(
    name,
    ins=[("a", "A", [4, 16], 0), ("b", "B", [4, 16], 1)],
    outs=[("y", "Y", [16, 16], 2)],
    setup_policy=policy,
    n=n,
  )
  return _build_custom_v4_release(tmp_dir, name, mlir_src, asm_src, binding, n)


@requires_v4_builds
def test_v4_17_case6_non_builtin_affine_and_inplace_control() -> None:
  work = _fresh_dir("case6_affine")
  a_bytes = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=37))
  b_bytes = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=41))

  ledger_mm = OracleLedger()
  c_lanes = eval_vme_matmul_bf16(
    a_bytes, b_bytes, m=16, n=16, k=4, a_stride=32, b_stride=32, tk_schedule=(2, 2), ledger=ledger_mm
  )
  y_pure_mm = bf16_pack(c_lanes)

  ledger = OracleLedger(vme_flags=ledger_mm.vme_flags, rvv_flags=ledger_mm.rvv_flags)
  y_exp = bf16_pack(eval_rvv_affine_bf16(c_lanes, FP32_THREE, FP32_NEG_1P5, ledger))
  assert y_exp != y_pure_mm

  outs: dict[bool, bytes] = {}
  for inplace in (False, True):
    rel_dir, _cp, _cfg = _build_case6_custom_affine(work / f"inpl_{int(inplace)}", inplace=inplace, n=4)
    sc, cp, lb, out_dir = _run_v4_scenario(
      work_dir=work / f"run_{int(inplace)}",
      rel_dir=rel_dir,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"A": a_bytes, "B": b_bytes},
      epoch=17500 + int(inplace),
    )
    adm = json.loads((out_dir / "passive/window.json").read_text())["admissions"][0]["owner"]
    owner = (int(adm["ctx_slot"]), int(adm["ctx_generation"]))
    rep = check_v4_general_run(
      sc,
      cp,
      lb,
      out_dir,
      oracle=lambda _i: {0: make_expected({"Y": y_exp}, ledger)},
      expected_chain_macs_by_owner={owner: {0: 1024}},
    )
    assert rep["verdict"] == "PASS"
    outs[inplace] = (out_dir / "passive/ctx0_Y.bin").read_bytes()

  assert outs[False] == outs[True] == y_exp


# ===========================================================================
# Case 7: Non-square transpose + concat(axis=0/1); `ta, ma` VRF tail-retention
#         witness (R2-BLOCKER-1); `c048_tm12` 12x11x5 (1x5, 660 MACs + tail sNaN
#         isolation + active-lane positive NV); `reference` 16x16x5 (2+2+1, 1280 MACs);
#         live `bp_cu_exec_attach_v4` unwired-21 on `reference 12x11x5`.
# ===========================================================================


@requires_v4_builds
def test_v4_17_case7_nonsquare_transpose_and_two_axis_concat() -> None:
  """Live RTL unseen composition: RVV square on two 8x16 inputs -> non-square 8x16->16x8 transpose ->
  concat(axis=0) [16,16] AND concat(axis=1) [16,16], bitwise-exact against `cu_v4_oracle`."""
  work = _fresh_dir("case7_nonsquare_concat")
  name = "gen_v4_17_c7_nonsquare"
  # 1024-B slots: U0@0(256B), U1@1024(256B), Y_AX0@2048(512B), Y_AX1@3072(512B).
  mlir_src = _generic_mlir(
    name,
    inputs=[("u0", (8, 16)), ("u1", (8, 16))],
    outputs=[("y_ax0", (16, 16)), ("y_ax1", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  tr_block_0 = "\n".join(f"  lhu t4,{2 * c}(t0)\n  sh t4,{32 * c}(t1)" for c in range(16))
  tr_block_1 = "\n".join(f"  lhu t4,{2 * c}(t0)\n  sh t4,{32 * c + 16}(t1)" for c in range(16))
  asm_src = f"""/* V4-17 Case 7: Non-square 8x16->16x8 transpose + concat(axis=0) + concat(axis=1). */
#include "cu_fuse.inc"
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

  /* RVV square of U0@0 (16 stripes) -> Y_AX0[0:8,:] @ 2048 */
{_add_a0("t0", 0)}
{_add_a0("t1", 2048)}
  li t3,16
.Lsq0:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  vse16.v v6,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lsq0

  /* RVV square of U1@1024 (16 stripes) -> Y_AX0[8:16,:] @ 2304 */
{_add_a0("t0", 1024)}
{_add_a0("t1", 2304)}
  li t3,16
.Lsq1:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  vse16.v v6,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lsq1

  /* Non-square 8x16 -> 16x8 transpose of sq(U0)@2048 -> Y_AX1[:, 0:8] @ 3072 */
{_add_a0("t0", 2048)}
{_add_a0("t1", 3072)}
  li t3,8
.Ltr0:
{tr_block_0}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr0

  /* Non-square 8x16 -> 16x8 transpose of sq(U1)@2304 -> Y_AX1[:, 8:16] @ 3072+16 */
{_add_a0("t0", 2304)}
{_add_a0("t1", 3072)}
  li t3,8
.Ltr1:
{tr_block_1}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr1

  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 0,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 256,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 256,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 512,
        "event": 3,
      },
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [1]}, {"after": [2]}],
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 256, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 256, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "shape": [8, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 256,
        "dtype": "bf16",
        "shape": [8, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [4]},
      {"op": "fmul", "in": [5, 5]},
      {"op": "narrow_rne", "in": [6]},
      {"op": "concat", "in": [3, 7], "axis": 0},
      {"op": "transpose", "in": [3]},
      {"op": "transpose", "in": [7]},
      {"op": "concat", "in": [9, 10], "axis": 1},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 8,
      },
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 11,
      },
    ],
    "last_use": {"mode": "none"},
  }
  binding = _binding_envelope(
    name,
    ins=[("u0", "U0", [8, 16], 0), ("u1", "U1", [8, 16], 1)],
    outs=[("y_ax0", "Y_AX0", [16, 16], 2), ("y_ax1", "Y_AX1", [16, 16], 3)],
    setup_policy=policy,
    n=4,
  )
  rel_dir, _cp, _cfg = _build_custom_v4_release(work, name, mlir_src, asm_src, binding, 4)

  u0_lanes = make_asymmetric_bf16_lanes(8, 16, seed=43)
  u1_lanes = make_asymmetric_bf16_lanes(8, 16, seed=47)
  ledger = OracleLedger()
  s0 = eval_rvv_square_bf16(u0_lanes, ledger)
  s1 = eval_rvv_square_bf16(u1_lanes, ledger)
  y_ax0 = bf16_pack(eval_concat_2d(s0, (8, 16), s1, (8, 16), axis=0))
  t0 = eval_transpose_2d(s0, 8, 16)
  t1 = eval_transpose_2d(s1, 8, 16)
  y_ax1 = bf16_pack(eval_concat_2d(t0, (16, 8), t1, (16, 8), axis=1))
  assert y_ax0 != y_ax1

  sc, cp, lb, out_dir = _run_v4_scenario(
    work_dir=work / "run",
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"U0": bf16_pack(u0_lanes), "U1": bf16_pack(u1_lanes)},
    epoch=17600,
  )
  rep = check_v4_general_run(
    sc, cp, lb, out_dir, oracle=lambda _i: {0: make_expected({"Y_AX0": y_ax0, "Y_AX1": y_ax1}, ledger)}
  )
  assert rep["verdict"] == "PASS"


@requires_v4_builds
def test_v4_17_case7_tail_12x11x5_and_odd_k_2_2_1_and_unwired_ref() -> None:
  """Case 7b/c/d + R2-BLOCKER-1 live `ta, ma` VRF tail-retention witness on `builds_sync/v4_n4`."""
  work = _fresh_dir("case7_tail_and_221")
  lib, receipt_sha = _v4_lib_and_receipt(4)

  # -------------------------------------------------------------------------
  # (a) R2-BLOCKER-1: Live RTL `ta, ma` VRF tail-retention witness on `v4_n4`
  # -------------------------------------------------------------------------
  wit_name = "gen_v4_17_c7_tail_witness"
  # 1024-B slots: SNAN@0(32B), AROW@1024(32B), BROW@2048(32B), OUTA@3072(32B), OUTB@4096(32B), Y@5120(512B).
  wit_mlir = _generic_mlir(
    wit_name,
    inputs=[("snan", (1, 16)), ("arow", (1, 16)), ("brow", (1, 16))],
    outputs=[("outa", (1, 16)), ("outb", (1, 16)), ("y", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  wit_asm = f"""/* V4-17 R2-BLOCKER-1 live RTL ta,ma VRF tail-retention witness. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl {wit_name}
  .globl _start
_start:
{wit_name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  CN_VSET_E16_M2 16
  vle16.v v8,(a0)
  vle16.v v16,(a0)
{_add_a0("t0", 1024)}
{_add_a0("t1", 2048)}
.globl __v4_17_patch_vl12
__v4_17_patch_vl12:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
.globl __v4_17_patch_vl11
__v4_17_patch_vl11:
  CN_VSET_E16_M2 16
  vle16.v v16,(t1)
  CN_VSET_E16_M2 16
{_add_a0("t2", 3072)}
  vse16.v v8,(t2)
{_add_a0("t2", 4096)}
  vse16.v v16,(t2)
  li t4,VME_MTYPE_BF16_TK1
  li t5,VME_VTYPE_BF16_TK1
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_CLOSE 0,2,5120
  CN_WAIT 4
  CU_SUBMIT 5
  CN_WAIT 5
  CU_SUBMIT 6
  CN_WAIT 6
  CU_SUBMIT 7
  CN_WAIT 7
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  wit_policy: dict[str, Any] = {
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
        "byte_length": 32,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 32,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 32,
        "event": 2,
      },
      {"kind": "phase", "instances": 1, "event": 3},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 4},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 32,
        "event": 5,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 32,
        "event": 6,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 5,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 5120,
        "byte_length": 512,
        "event": 7,
      },
    ],
    "events": [
      {"after": []},
      {"after": [0]},
      {"after": [1]},
      {"after": [0, 1, 2]},
      {"after": [3]},
      {"after": [4]},
      {"after": [5]},
      {"after": [6]},
    ],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK1"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 4096, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 5120, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 1,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "shape": [1, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "shape": [1, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}],
    "outputs": [
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "k_major",
        "shape": [1, 16],
        "value_id": 0,
      },
      {
        "binding": 4,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "k_major",
        "shape": [1, 16],
        "value_id": 1,
      },
      {
        "binding": 5,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 3,
      },
    ],
    "last_use": {"mode": "whole_task"},
  }
  wit_binding = _binding_envelope(
    wit_name,
    ins=[("snan", "SNAN", [1, 16], 0), ("arow", "AROW", [1, 16], 1), ("brow", "BROW", [1, 16], 2)],
    outs=[("outa", "OUTA", [1, 16], 3), ("outb", "OUTB", [1, 16], 4), ("y", "Y", [16, 16], 5)],
    setup_policy=wit_policy,
    n=4,
  )
  wit_rel, wit_cfg_path, wit_cfg = _build_custom_v4_release(
    work / "witness", wit_name, wit_mlir, wit_asm, wit_binding, 4
  )
  syms_a, _ = elf_exec_symbols((wit_rel / "A/image.elf").read_bytes())
  off12 = syms_a["__v4_17_patch_vl12"]
  off11 = syms_a["__v4_17_patch_vl11"]
  plan_wit_base = compile_cu(wit_rel, "A", wit_cfg_path, wit_cfg, epoch=17610, pins=(0,))
  patched_text = bytearray(plan_wit_base.release.packages["A"].text)
  assert struct.unpack_from("<I", patched_text, off12)[0] == _encode_vsetivli(0, 16, 0xC9)
  assert struct.unpack_from("<I", patched_text, off11)[0] == _encode_vsetivli(0, 16, 0xC9)
  struct.pack_into("<I", patched_text, off12, _encode_vsetivli(0, 12, 0xC9))
  struct.pack_into("<I", patched_text, off11, _encode_vsetivli(0, 11, 0xC9))
  plan_wit, _ = _patch_slot_a_projection(plan_wit_base, bytes(patched_text))

  finite_a12 = make_asymmetric_bf16_lanes(1, 12, seed=51)
  finite_b11 = make_asymmetric_bf16_lanes(1, 11, seed=53)
  wit_res = _run_direct_rtl_v4(
    plan=plan_wit,
    cfg=wit_cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={
      "SNAN": bf16_pack([BF16_SNAN] * 16),
      "AROW": bf16_pack(list(finite_a12) + [BF16_POS_ZERO] * 4),
      "BROW": bf16_pack(list(finite_b11) + [BF16_POS_ZERO] * 5),
    },
    out_dir=work / "witness_run",
    probe_run_id="v4_17_tail_witness",
    allow_patched_exec=True,
  )
  assert not wit_res["faulted"] and wit_res["incomplete"] is None
  got_outa = bf16_unpack(wit_res["outputs"]["OUTA"])
  got_outb = bf16_unpack(wit_res["outputs"]["OUTB"])
  assert got_outa[:12] == finite_a12
  assert got_outa[12:] == (BF16_SNAN,) * 4, (
    f"RTL did not retain sNaN in v8[12..15]: {[hex(x) for x in got_outa]}"
  )
  assert got_outb[:11] == finite_b11
  assert got_outb[11:] == (BF16_SNAN,) * 5, (
    f"RTL did not retain sNaN in v16[11..15]: {[hex(x) for x in got_outb]}"
  )
  assert len(wit_res["vme_results"]) == 1
  assert (wit_res["vme_results"][0].vme_flags & FLAG_NV) != 0, (
    "reference 16x16x1 on tail-sNaN v8/v16 failed to raise VME NV: "
    f"flags={wit_res['vme_results'][0].vme_flags:#x}"
  )

  # -------------------------------------------------------------------------
  # (b) Live RTL `c048_tm12` `12x11x5` (`1x5`, exact 660 HW MACs + tail sNaN
  #     isolation + paired active-lane sNaN positive-NV control)
  # -------------------------------------------------------------------------
  tail_name = "gen_v4_17_c7_tail12x11x5"
  # 1024-B slots: A@0(120B), B@1024(110B), Y@2048(264B), SNAN@3072(32B).
  tail_mlir = _generic_mlir(
    tail_name,
    inputs=[("a", (5, 12)), ("b", (5, 11))],
    outputs=[("y", (12, 11))],
    scratches=[("snan", (1, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  sh_snan = "\n".join(f"  sh t4,{2 * i}(t6)" for i in range(16))
  tail_asm = f"""/* V4-17 Case 7b: c048_tm12 12x11x5 (1x5, 660 MACs) with 0x7F81 VRF tail pre-seed. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {tail_name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
{_add_a0("t6", 3072)}
  li t4,0x7F81
{sh_snan}
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 0
  VTZERO 0
{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,5
.Lmac_tail:
  CN_VSET_E16_M2 16
  vle16.v v8,(t6)
  vle16.v v16,(t6)
  CN_VSET_E16_M2 12
  vle16.v v8,(t0)
  CN_VSET_E16_M2 11
  vle16.v v16,(t1)
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_BF16_TAIL
  li t5,VME_VTYPE_BF16_TAIL
  MSETMTYPE t4,t5
  li t2,11
  MSETTN x0,t2
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t0,t0,24
  addi t1,t1,22
  addi t3,t3,-1
  bne t3,x0,.Lmac_tail
  CN_SIGNAL_PHASE 0
{_add_a0("t1", 2048)}
  li t0,0
  li t3,12
.Ldr_tail:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_TAIL
  li t5,VME_VTYPE_FP32_TAIL
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 11
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,22
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr_tail
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
"""
  tail_policy: dict[str, Any] = {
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
        "byte_length": 120,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 110,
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
      {"offset": 0, "byte_length": 120, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 110, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 264, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 32, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "c048_tm12",
        "m": 12,
        "n": 11,
        "k": 5,
        "m_mask": 0xFFF,
        "n_mask": 0x7FF,
        "source": "vrf",
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 120,
        "dtype": "bf16",
        "shape": [5, 12],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 110,
        "dtype": "bf16",
        "shape": [5, 11],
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
        "byte_length": 264,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [12, 11],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  tail_binding = _binding_envelope(
    tail_name,
    ins=[("a", "A", [5, 12], 0), ("b", "B", [5, 11], 1)],
    outs=[("y", "Y", [12, 11], 2)],
    setup_policy=tail_policy,
    n=4,
  )
  tail_rel, _tcp, _tcfg = _build_custom_v4_release(
    work / "tail12x11x5", tail_name, tail_mlir, tail_asm, tail_binding, 4
  )

  ta_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 12, seed=59))
  tb_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 11, seed=61))
  t_ledger = OracleLedger()
  ty_exp = bf16_pack(
    eval_vme_matmul_bf16(
      ta_bytes,
      tb_bytes,
      m=12,
      n=11,
      k=5,
      a_stride=24,
      b_stride=22,
      tk_schedule=(1, 1, 1, 1, 1),
      ledger=t_ledger,
    )
  )
  assert t_ledger.vme_flags == 0
  sc_t, cp_t, lb_t, out_t = _run_v4_scenario(
    work_dir=work / "run_tail_clean",
    rel_dir=tail_rel,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": ta_bytes, "B": tb_bytes},
    epoch=17620,
  )
  adm_t = json.loads((out_t / "passive/window.json").read_text())["admissions"][0]["owner"]
  own_t = (int(adm_t["ctx_slot"]), int(adm_t["ctx_generation"]))
  rep_t = check_v4_general_run(
    sc_t,
    cp_t,
    lb_t,
    out_t,
    oracle=lambda _i: {0: make_expected({"Y": ty_exp}, t_ledger)},
    expected_chain_macs_by_owner={own_t: {0: 660}},
  )
  assert rep_t["verdict"] == "PASS"
  assert rep_t["flags"][0]["vme"] == 0

  t_req = json.loads((out_t / "passive/probe/request.json").read_text())
  a_bmasks: set[int] = set()
  b_bmasks: set[int] = set()
  for row in iter_v4_probe_stream(
    out_t / "passive/probe/w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=t_req["streams"]["w4_payload"],
    run=str(t_req["run"]),
    instances=4,
    last_edge=int(rep_t["posedge_count"]),
  ):
    if row["path_kind"] == "vec_rsp" and int(row["visible"]) == 0:
      addr = int(row["addr"]) - _FRAME_CPU_BASE
      bm = int(str(row["byte_mask"]), 16)
      if addr == 0:
        a_bmasks.add(bm)
      elif addr == 1024:
        b_bmasks.add(bm)
  assert 0x00FFFFFF in a_bmasks, f"expected 24B byte_mask 0x00ffffff for vl=12 A load, got {a_bmasks}"
  assert 0x003FFFFF in b_bmasks, f"expected 22B byte_mask 0x003fffff for vl=11 B load, got {b_bmasks}"

  # Paired active-lane sNaN positive-NV control (0x7F81 at active edge cell A[k=0, m=11]).
  ta_nv_list = list(bf16_unpack(ta_bytes))
  ta_nv_list[0 * 12 + 11] = BF16_SNAN
  ta_nv_bytes = bf16_pack(ta_nv_list)
  nv_ledger = OracleLedger()
  ty_nv_exp = bf16_pack(
    eval_vme_matmul_bf16(
      ta_nv_bytes,
      tb_bytes,
      m=12,
      n=11,
      k=5,
      a_stride=24,
      b_stride=22,
      tk_schedule=(1,) * 5,
      ledger=nv_ledger,
    )
  )
  assert (nv_ledger.vme_flags & FLAG_NV) != 0
  sc_nv, cp_nv, lb_nv, out_nv = _run_v4_scenario(
    work_dir=work / "run_tail_active_snan",
    rel_dir=tail_rel,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": ta_nv_bytes, "B": tb_bytes},
    epoch=17621,
  )
  adm_nv = json.loads((out_nv / "passive/window.json").read_text())["admissions"][0]["owner"]
  own_nv = (int(adm_nv["ctx_slot"]), int(adm_nv["ctx_generation"]))
  rep_nv = check_v4_general_run(
    sc_nv,
    cp_nv,
    lb_nv,
    out_nv,
    oracle=lambda _i: {0: make_expected({"Y": ty_nv_exp}, nv_ledger)},
    expected_chain_macs_by_owner={own_nv: {0: 660}},
  )
  assert rep_nv["verdict"] == "PASS"
  assert (rep_nv["flags"][0]["vme"] & FLAG_NV) != 0

  # -------------------------------------------------------------------------
  # (c) Live RTL `reference` `16x16x5` (`2+2+1` = TK2+TK2+TK1, exact 1280 MACs)
  # -------------------------------------------------------------------------
  oddk_name = "gen_v4_17_c7_ref_16x16x5"
  # 1024-B slots: A@0(160B), B@1024(160B), Y@2048(512B).
  oddk_mlir = _generic_mlir(
    oddk_name,
    inputs=[("a", (5, 16)), ("b", (5, 16))],
    outputs=[("y", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  oddk_asm = f"""/* V4-17 Case 7c: reference 16x16x5 with exact 2+2+1 (TK2+TK2+TK1) schedule (1280 MACs). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {oddk_name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,2
.Ltk2:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Ltk2
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  vle16.v v16,(t1)
  li t4,VME_MTYPE_BF16_TK1
  li t5,VME_VTYPE_BF16_TK1
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  CU_SELECT 2
  VTFMM_ALT 0,8,16
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,3,2048
  CN_WAIT 3
  CU_FINISH 4
"""
  oddk_policy: dict[str, Any] = {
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
        "byte_length": 160,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 160,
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
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK1"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 160, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 160, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 5,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 160,
        "dtype": "bf16",
        "shape": [5, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 160,
        "dtype": "bf16",
        "shape": [5, 16],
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
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  oddk_binding = _binding_envelope(
    oddk_name,
    ins=[("a", "A", [5, 16], 0), ("b", "B", [5, 16], 1)],
    outs=[("y", "Y", [16, 16], 2)],
    setup_policy=oddk_policy,
    n=4,
  )
  oddk_rel, oddk_cfg_path, oddk_cfg = _build_custom_v4_release(
    work / "ref_16x16x5", oddk_name, oddk_mlir, oddk_asm, oddk_binding, 4
  )
  oa_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=67))
  ob_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=71))
  o_ledger = OracleLedger()
  oy_exp = bf16_pack(
    eval_vme_matmul_bf16(
      oa_bytes, ob_bytes, m=16, n=16, k=5, a_stride=32, b_stride=32, tk_schedule=(2, 2, 1), ledger=o_ledger
    )
  )
  sc_o, cp_o, lb_o, out_o = _run_v4_scenario(
    work_dir=work / "run_ref_16x16x5",
    rel_dir=oddk_rel,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": oa_bytes, "B": ob_bytes},
    epoch=17630,
  )
  adm_o = json.loads((out_o / "passive/window.json").read_text())["admissions"][0]["owner"]
  own_o = (int(adm_o["ctx_slot"]), int(adm_o["ctx_generation"]))
  rep_o = check_v4_general_run(
    sc_o,
    cp_o,
    lb_o,
    out_o,
    oracle=lambda _i: {0: make_expected({"Y": oy_exp}, o_ledger)},
    expected_chain_macs_by_owner={own_o: {0: 1280}},
  )
  assert rep_o["verdict"] == "PASS"

  # -------------------------------------------------------------------------
  # (d) Live `bp_cu_exec_attach_v4` unwired-capability proof on `reference 12x11x5`
  # -------------------------------------------------------------------------
  from pipeline_validator.cosim.cu_exec_projection import project_v4_table
  from pipeline_validator.package.binding_ir import canonical

  plan_oddk = compile_cu(oddk_rel, "A", oddk_cfg_path, oddk_cfg, epoch=17640, pins=(0,))
  p0, p1 = plan_oddk.projections
  assert p0.v4_commit is not None
  ref_tail_pol = json.loads(p0.v4_commit.policy.decode("utf-8"))
  ref_tail_pol["bindings"][0]["byte_length"] = 120
  ref_tail_pol["bindings"][1]["byte_length"] = 110
  ref_tail_pol["bindings"][2]["byte_length"] = 264
  ref_tail_pol["actions"][0]["byte_length"] = 120
  ref_tail_pol["actions"][1]["byte_length"] = 110
  ref_tail_pol["actions"][4]["byte_length"] = 264
  ref_tail_pol["views"][0]["byte_length"] = 120
  ref_tail_pol["views"][1]["byte_length"] = 110
  ref_tail_pol["views"][2]["byte_length"] = 264
  ref_tail_pol["chains"][0].update(
    {"family": "reference", "m": 12, "n": 11, "k": 5, "m_mask": 0xFFF, "n_mask": 0x7FF}
  )
  ref_tail_pol["values"][0].update({"byte_length": 120, "shape": [5, 12]})
  ref_tail_pol["values"][1].update({"byte_length": 110, "shape": [5, 11]})
  ref_tail_pol["outputs"][0].update({"byte_length": 264, "shape": [12, 11]})
  ref_tail_pol_bytes = canonical(ref_tail_pol)
  unwired_bytes = project_v4_table(
    ref_tail_pol,
    target=oddk_cfg,
    expected_sha256=hashlib.sha256(ref_tail_pol_bytes).hexdigest(),
    text_bytes=p0.identity.text_bytes,
  )
  unwired_p0 = replace(
    p0,
    table_bytes=unwired_bytes,
    v4_commit=replace(
      p0.v4_commit,
      policy=ref_tail_pol_bytes,
      expected_policy_sha256=hashlib.sha256(ref_tail_pol_bytes).hexdigest(),
      expected_table_sha256=hashlib.sha256(unwired_bytes).digest(),
    ),
  )
  abi = cn_abi.load(lib)
  session = cu_exec.CuExecSession(abi, target=oddk_cfg, table_version=4, receipt_sha256=receipt_sha)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  session.bind((unwired_p0, p1), cfg=begin_cfg)
  try:
    with pytest.raises(cu_exec.CuExecError) as exc_info:
      session.attach((unwired_p0, p1))
    assert exc_info.value.code == "EXEC_ATTACH_REJECTED"
    rej_code, rej_name = session.last_reject()
    assert rej_code == V4_REJECT_CODES["unwired_capability"] == 21
    assert rej_name == "unwired_capability"
  finally:
    abi.destroy()


# ===========================================================================
# Case 8: AT-04 & Live RTL Runtime Rejections on `v4_n4`
# ===========================================================================


@requires_v4_builds
def test_v4_17_case8_live_rtl_runtime_rejections_and_stall_release() -> None:
  work = _fresh_dir("case8_runtime_rejects")
  lib, receipt_sha = _v4_lib_and_receipt(4)
  cfg_path = H / "configs/cu_c2_n4.yaml"
  cfg = _cfg(4)

  # 8.1 `reopen_closed_phase` (A@0, B@1024, Y@2048)
  reopen_name = "gen_v4_17_c8_reopen"
  reopen_mlir = _generic_mlir(
    reopen_name,
    inputs=[("a", (4, 16)), ("b", (4, 16))],
    outputs=[("y", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  reopen_asm = f"""/* V4-17 Case 8.1: reopen_closed_phase probe. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {reopen_name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{_add_a0("t0", 0)}
{_add_a0("t1", 1024)}
  li t3,2
.Lmk:
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  addi t0,t0,32
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lmk
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,2,2048
  CN_WAIT 3
  addi t5,x0,16
.Lwait_lu:
  addi t5,t5,-1
  bne t5,x0,.Lwait_lu
.globl __v4_17_reopen_patch
__v4_17_reopen_patch:
  nop
  CU_FINISH 4
"""
  reopen_policy: dict[str, Any] = {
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
        "byte_length": 128,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 128,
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
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "operations": [
      {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 4,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "source": "vrf",
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 128,
        "dtype": "bf16",
        "shape": [4, 16],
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
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3]},
  }
  reopen_binding = _binding_envelope(
    reopen_name,
    ins=[("a", "A", [4, 16], 0), ("b", "B", [4, 16], 1)],
    outs=[("y", "Y", [16, 16], 2)],
    setup_policy=reopen_policy,
    n=4,
  )
  reopen_rel, _, _ = _build_custom_v4_release(
    work / "reopen_rel", reopen_name, reopen_mlir, reopen_asm, reopen_binding, 4
  )
  syms_ro, _ = elf_exec_symbols((reopen_rel / "A/image.elf").read_bytes())
  plan_ro_base = compile_cu(reopen_rel, "A", cfg_path, cfg, epoch=17701, pins=(0,))
  ro_txt = bytearray(plan_ro_base.release.packages["A"].text)
  off_ro = syms_ro["__v4_17_reopen_patch"]
  assert struct.unpack_from("<I", ro_txt, off_ro)[0] == 0x00000013
  struct.pack_into("<I", ro_txt, off_ro, _encode_csrrwi(_CSR_CU_SUBMIT, 2))
  plan_ro, _ = _patch_slot_a_projection(plan_ro_base, bytes(ro_txt))
  a_in = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=73))
  b_in = bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=79))
  y_sent_512 = bytes([0xA5, 0x5A]) * 256
  ro_res = _run_direct_rtl_v4(
    plan=plan_ro,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"A": a_in, "B": b_in},
    out_dir=work / "run_reopen",
    sentinel_outputs={"Y": y_sent_512},
    probe_run_id="v4_17_c8_reopen",
    allow_patched_exec=True,
  )
  assert ro_res["incomplete"] is None and ro_res["faulted"], "reopen_closed_phase must fault closed"
  assert ro_res["outputs"]["Y"] == y_sent_512, "reopen_closed_phase must not publish Y"
  ro_req = ro_res["probe_req"]
  assert ro_req is not None
  phase_opens = [
    r
    for r in iter_v4_probe_stream(
      ro_res["probe_dir"] / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=ro_req["streams"]["w1_budget"],
      run=str(ro_req["run"]),
      instances=4,
      last_edge=ro_res["last_edge"],
    )
    if r["event_kind"] == "tile_phase_open"
  ]
  assert len(phase_opens) == 1, f"expected zero 2nd phase open after last_use, got {len(phase_opens)}"

  # 8.2 `bad_token`
  bsel_rel, _, _ = _build_case1_binding_select(work / "bsel_rel", n=4)
  plan_bt_base = compile_cu(bsel_rel, "A", cfg_path, cfg, epoch=17702, pins=(0,))
  bt_txt = bytearray(plan_bt_base.release.packages["A"].text)
  want_tok1 = _encode_addi(18, 0, 1)
  tok_hits = [
    off for off in range(0, len(bt_txt), 4) if struct.unpack_from("<I", bt_txt, off)[0] == want_tok1
  ]
  assert len(tok_hits) == 1
  struct.pack_into("<I", bt_txt, tok_hits[0], _encode_addi(18, 0, 7))
  plan_bt, _ = _patch_slot_a_projection(plan_bt_base, bytes(bt_txt))
  y_sent_32 = bytes([0xA5, 0x5A]) * 16
  bt_res = _run_direct_rtl_v4(
    plan=plan_bt,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"S": struct.pack("<H", 0), "X": bf16_pack(make_asymmetric_bf16_lanes(2, 16, seed=83))},
    out_dir=work / "run_bad_token",
    sentinel_outputs={"Y": y_sent_32},
    probe_run_id="v4_17_c8_bad_token",
    allow_patched_exec=True,
  )
  assert bt_res["incomplete"] is None and bt_res["faulted"], "bad_token must fault closed"
  assert bt_res["outputs"]["Y"] == y_sent_32
  bt_req = bt_res["probe_req"]
  assert bt_req is not None
  bt_subs = [
    r
    for r in iter_v4_probe_stream(
      bt_res["probe_dir"] / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=bt_req["streams"]["mfe_w6"],
      run=str(bt_req["run"]),
      instances=4,
      last_edge=bt_res["last_edge"],
    )
    if r["event_kind"] == "submit"
  ]
  assert all(r["direction"] == "inbound" and int(r["byte_length"]) == 2 for r in bt_subs), bt_subs

  # 8.3 `duplicate_move_submission` (X@0, Y@1024)
  dup_name = "gen_v4_17_c8_dup_move"
  dup_mlir = _generic_mlir(
    dup_name, inputs=[("x", (1, 16))], outputs=[("y", (1, 16))], l1_bytes=4096, l2_bytes=8192
  )
  dup_asm = f"""/* V4-17 Case 8.3 & 8.6: RVV copy + nop slot for dup submit & hold_write release. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  .section .text._start,"ax",@progbits
  .option norvc
  .globl {dup_name}
  .globl _start
_start:
{dup_name}:
  CU_SUBMIT 0
.globl __v4_17_dup_patch
__v4_17_dup_patch:
  nop
  CN_WAIT 0
  CN_SIGNAL_PHASE 0
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(a0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
{_add_a0("t0", 1024)}
  vse16.v v6,(t0)
  addi t1,a0,16
  vle16.v v0,(t1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vfmul.vv v4,v2,v2
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v6,v4
  addi t0,t0,16
  vse16.v v6,(t0)
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  dup_policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "task_pairs": 0,
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 32,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 32,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 32, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 32, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "shape": [1, 16],
        "layout": "contiguous_row_major",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [1, 16],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "none"},
  }
  dup_binding = _binding_envelope(
    dup_name, ins=[("x", "X", [1, 16], 0)], outs=[("y", "Y", [1, 16], 1)], setup_policy=dup_policy, n=4
  )
  dup_rel, _, _ = _build_custom_v4_release(work / "dup_rel", dup_name, dup_mlir, dup_asm, dup_binding, 4)
  syms_dup, _ = elf_exec_symbols((dup_rel / "A/image.elf").read_bytes())
  plan_dup_base = compile_cu(dup_rel, "A", cfg_path, cfg, epoch=17703, pins=(0,))
  dup_txt = bytearray(plan_dup_base.release.packages["A"].text)
  off_dup = syms_dup["__v4_17_dup_patch"]
  assert struct.unpack_from("<I", dup_txt, off_dup)[0] == 0x00000013
  struct.pack_into("<I", dup_txt, off_dup, _encode_csrrwi(_CSR_CU_SUBMIT, 0))
  plan_dup, _ = _patch_slot_a_projection(plan_dup_base, bytes(dup_txt))

  x16_lanes = make_asymmetric_bf16_lanes(1, 16, seed=89)
  x16_bytes = bf16_pack(x16_lanes)
  dup_ledger = OracleLedger()
  y16_exp = bf16_pack(eval_rvv_square_bf16(x16_lanes, dup_ledger))

  dup_res = _run_direct_rtl_v4(
    plan=plan_dup,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"X": x16_bytes},
    out_dir=work / "run_dup_submit",
    sentinel_outputs={"Y": y_sent_32},
    probe_run_id="v4_17_c8_dup",
    allow_patched_exec=True,
  )
  assert dup_res["incomplete"] is None and dup_res["faulted"], "duplicate_move_submission must fault closed"
  assert dup_res["outputs"]["Y"] == y_sent_32
  dup_req = dup_res["probe_req"]
  assert dup_req is not None
  dup_subs = [
    r
    for r in iter_v4_probe_stream(
      dup_res["probe_dir"] / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=dup_req["streams"]["mfe_w6"],
      run=str(dup_req["run"]),
      instances=4,
      last_edge=dup_res["last_edge"],
    )
    if r["event_kind"] == "submit"
  ]
  assert len(dup_subs) <= 1, f"duplicate_move_submission produced {len(dup_subs)} submits: {dup_subs}"

  # 8.4 `missing_trusted_table` (unattached -> CN_ERR_STATE; hold_table -> zero entry/retire)
  abi_un = cn_abi.load(lib)
  session_un = cu_exec.CuExecSession(abi_un, target=cfg, table_version=4, receipt_sha256=receipt_sha)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  session_un.bind(plan_dup_base.projections, cfg=begin_cfg)
  try:
    tick_fn = abi_un._lib.bp_tick
    tick_fn.restype = ctypes.c_int
    tick_fn.argtypes = [ctypes.c_void_p]
    assert int(tick_fn(abi_un._sim)) == cu.CN_ERR_STATE
  finally:
    abi_un.destroy()

  v4_entry_dir = work / "probe_hold_table"
  v4_entry_dir.mkdir(parents=True, exist_ok=True)
  old_env = os.environ.get("CN041_PROBE_DIR")
  os.environ["CN041_PROBE_DIR"] = str(v4_entry_dir)
  try:
    ht_res = _run_direct_rtl_v4(
      plan=plan_dup_base,
      cfg=cfg,
      lib=lib,
      receipt_sha=receipt_sha,
      inputs={"X": x16_bytes},
      out_dir=work / "run_hold_table",
      exercise=("hold_table", 0, 0, 2600),
      enable_probe=False,
    )
  finally:
    if old_env is None:
      os.environ.pop("CN041_PROBE_DIR", None)
    else:
      os.environ["CN041_PROBE_DIR"] = old_env
  assert not ht_res["faulted"] and ht_res["incomplete"] is None
  assert ht_res["outputs"]["Y"] == y16_exp
  entries, _ = read_v4_entry(v4_entry_dir / "v4_entry.jsonl", instances=4, last_edge=ht_res["last_edge"])
  held_rows = [r for r in entries if (r["complete"] & 1) == 0 and r["accepted"] > 0]
  assert held_rows, "expected held edges on v4_n4 while table incomplete"
  assert all(
    r["live"] == 0 and r["start"] == 0 and r["mfe_fire"] == 0 and r["submit"] == 0 for r in held_rows
  )
  # AT-04: after the trusted table completes, UCE enters (`live > 0`) strictly BEFORE the first MOVE!
  first_live = next((int(r["edge"]) for r in entries if r["live"] > 0), None)
  first_submit = next((int(r["edge"]) for r in entries if r["submit"] > 0), None)
  first_mfe_fire = next((int(r["edge"]) for r in entries if r["mfe_fire"] > 0), None)
  assert first_live is not None and first_submit is not None and first_mfe_fire is not None
  assert first_live < first_submit and first_live < first_mfe_fire, (
    f"AT-04 violation: UCE live ({first_live}) must precede first MOVE submit ({first_submit}) / "
    f"mfe_fire ({first_mfe_fire})"
  )

  # 8.5 `write_readonly` & `stale_generation` on `v4_n4`
  for ctl_kind in ("write_readonly", "stale_generation"):
    ctl_res = _run_direct_rtl_v4(
      plan=plan_dup_base,
      cfg=cfg,
      lib=lib,
      receipt_sha=receipt_sha,
      inputs={"X": x16_bytes},
      out_dir=work / f"run_{ctl_kind}",
      sentinel_outputs={"Y": y_sent_32},
      exercise=(ctl_kind, 0, 0, 0),
      probe_run_id=f"v4_17_c8_{ctl_kind}",
    )
    assert ctl_res["incomplete"] is None and ctl_res["faulted"], f"{ctl_kind} must fault closed on v4_n4"
    assert ctl_res["outputs"]["Y"] == y_sent_32
    creq = ctl_res["probe_req"]
    assert creq is not None
    csubs = [
      r
      for r in iter_v4_probe_stream(
        ctl_res["probe_dir"] / "mfe_w6.jsonl",
        stream="mfe_w6",
        request_bounds=creq["streams"]["mfe_w6"],
        run=str(creq["run"]),
        instances=4,
        last_edge=ctl_res["last_edge"],
      )
      if r["event_kind"] == "submit"
    ]
    assert csubs == [], f"{ctl_kind} emitted unexpected mfe_w6 submits: {csubs}"

  # 8.6 AT-04 Stall-release single-submission via `hold_write` (NOTE-2, NO hold_table!)
  base_sr = _run_direct_rtl_v4(
    plan=plan_dup_base,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"X": x16_bytes},
    out_dir=work / "sr_base",
    probe_run_id="v4_17_c8_sr_base",
  )
  assert not base_sr["faulted"] and base_sr["incomplete"] is None
  assert base_sr["outputs"]["Y"] == y16_exp

  def _extract_sr_edges(res: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    req = res["probe_req"]
    assert req is not None
    subs = [
      r
      for r in iter_v4_probe_stream(
        res["probe_dir"] / "mfe_w6.jsonl",
        stream="mfe_w6",
        request_bounds=req["streams"]["mfe_w6"],
        run=str(req["run"]),
        instances=4,
        last_edge=res["last_edge"],
      )
      if r["event_kind"] == "submit"
    ]
    out_subs = [r for r in subs if r["direction"] == "outbound"]
    assert len(subs) == 2 and len(out_subs) == 1, f"expected exact 1 submit per action, got {subs}"
    vwr_edges = [
      int(r["edge"])
      for r in iter_v4_probe_stream(
        res["probe_dir"] / "w4_payload.jsonl",
        stream="w4_payload",
        request_bounds=req["streams"]["w4_payload"],
        run=str(req["run"]),
        instances=4,
        last_edge=res["last_edge"],
      )
      if r["path_kind"] == "vec_rsp" and int(r["visible"]) == 1 and int(r["addr"]) >= _FRAME_CPU_BASE + 1024
    ]
    assert vwr_edges, "missing visible vector store response for Y"
    uce_issue_edges = [
      int(r["edge"])
      for r in iter_v4_probe_stream(
        res["probe_dir"] / "uce_issue.jsonl",
        stream="uce_issue",
        request_bounds=req["streams"]["uce_issue"],
        run=str(req["run"]),
        instances=4,
        last_edge=res["last_edge"],
      )
      if str(r["stage"]) == "issue"
    ]
    assert uce_issue_edges and min(uce_issue_edges) <= min(int(s["edge"]) for s in subs)
    return subs, int(out_subs[0]["edge"]), max(vwr_edges)

  _base_subs, base_out_edge, _base_wr_edge = _extract_sr_edges(base_sr)

  base_req = base_sr["probe_req"]
  assert base_req is not None
  y_vse_seq: int | None = None
  for r in iter_v4_probe_stream(
    base_sr["probe_dir"] / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=base_req["streams"]["w4_payload"],
    run=str(base_req["run"]),
    instances=4,
    last_edge=base_sr["last_edge"],
  ):
    if (
      r["path_kind"] == "vec_req"
      and int(r["addr"]) == _FRAME_CPU_BASE + 1024
      and (int(str(r["byte_enable"]), 16) >> 16) != 0
    ):
      y_vse_seq = int(str(r["req_id"]), 16) >> 8
      break
  assert y_vse_seq is not None

  held_sr = _run_direct_rtl_v4(
    plan=plan_dup_base,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    inputs={"X": x16_bytes},
    out_dir=work / "sr_held",
    exercise=("hold_write", 0, y_vse_seq, 48),
    probe_run_id="v4_17_c8_sr_held",
  )
  assert not held_sr["faulted"] and held_sr["incomplete"] is None
  assert held_sr["outputs"]["Y"] == y16_exp
  held_subs, held_out_edge, held_wr_edge = _extract_sr_edges(held_sr)
  assert len(held_subs) == 2
  assert held_out_edge >= base_out_edge + 30, (
    f"hold_write did not stall outbound MOVE offer: held={held_out_edge}, base={base_out_edge}"
  )
  assert held_out_edge > held_wr_edge, (
    f"outbound MOVE submitted ({held_out_edge}) before held vector store visible ({held_wr_edge})"
  )
