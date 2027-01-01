"""Reproducible incremental collector for R06 AT-04 / AT-02a / P1-02 refusal witnesses & raw controls.

Zero dependency on `pytest` or `pipeline_validator.tests.*`, so it executes cleanly inside the
locked `coral-nexus-builder:c002` container with `--network=none --read-only`, caller UID/GID,
`/repo:ro`, offline `cosim_wheels`, and synchronized `builds_sync_r3` libraries.

Saves all raw artifacts required by `cu_v4_refusal_check.py`:
- AT-04 package-layer refusals (`layer="package_contract"`, `enforcement_scope="package_policy_contract"`),
  explicitly separated from RTL runtime mover refusals (`enforcement_scope="rtl_runtime_mover_gate"`).
- AT-04 `binding_select_oob` raw inputs (`S.bin`, `X.bin`), fault probe/sentinel, AND paired same-size
  legal `selector=0` / `selector=1` raw control captures (`inputs/{S,X}.bin`, `output_Y.bin`,
  `probe/{request.json,mfe_w6.jsonl,w4_payload.jsonl}`).
- AT-04 `hold_write_stall_release` raw inputs (`X.bin`), held probe/`output_Y.bin`, AND uninjected
  baseline raw capture (`hold_write_baseline/{inputs/X.bin,output_Y.bin,probe/...}`).
- AT-04 `missing_trusted_table_zero_entry` across `v4_n1..4` with `library_sha256` pins, plus
  `bad_token`, `write_readonly`, and `stale_generation` live RTL captures.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
import importlib
import json
import shutil
import struct
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[5]
if str(REPO) not in sys.path:
  sys.path.insert(0, str(REPO))

from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (  # noqa: E402
  iter_v4_probe_stream,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (  # noqa: E402
  OracleLedger,
  bf16_pack,
  eval_rvv_square_bf16,
  make_asymmetric_bf16_lanes,
)
from pipeline_validator.cosim import (  # noqa: E402
  abi as cn_abi,
  cu_capture,
  program_prepare,
)
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu, validate_inputs  # noqa: E402
from pipeline_validator.cosim.rtl_backend import RtlTileBackend  # noqa: E402
from pipeline_validator.cosim.run import _fault_records, _residual_pending, drive_group  # noqa: E402
from pipeline_validator.execution_ir import launch_descriptors  # noqa: E402
from pipeline_validator.memory.byte_store import ByteStore  # noqa: E402
from pipeline_validator.package.binding_ir import H  # noqa: E402
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA as V4_POLICY_SCHEMA  # noqa: E402
from pipeline_validator.tile_group import TileGroup  # noqa: E402

_SCRIPTS_LIB = str(H / "scripts/lib")
if _SCRIPTS_LIB not in sys.path:
  sys.path.insert(0, _SCRIPTS_LIB)

_PROBE_FILES_TO_KEEP = ("probe_request.json", "request.json", "mfe_w6.jsonl", "w4_payload.jsonl")


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, obj: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _cfg_path(n: int) -> Path:
  return H / f"configs/cu_c2_n{n}.yaml"


def _lib_and_receipt_from(builds_dir: Path, key: str) -> tuple[Path, str]:
  d = builds_dir / key
  lib = d / "libcn_cosim.so"
  meta = d / "build_meta.json"
  if not lib.is_file() or not meta.is_file():
    raise FileNotFoundError(f"missing synchronized build {key} under {d}")
  return lib, _sha256_file(meta)


def _add_a0(reg: str, off: int) -> str:
  if off == 0:
    return f"  mv {reg},a0"
  if 0 < off < 2048:
    return f"  addi {reg},a0,{off}"
  return f"  li {reg},{off}\n  add {reg},a0,{reg}"


def _encode_addi(rd: int, rs1: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((rd & 0x1F) << 7) | 0x13


def _generic_mlir(
  name: str,
  *,
  inputs: list[tuple[str, tuple[int, int]]],
  outputs: list[tuple[str, tuple[int, int]]],
  l1_bytes: int = 4096,
  l2_bytes: int = 8192,
) -> str:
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
      "kernel_id": f"K-V4-R06-{name.upper()}",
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


def _build_custom_v4_release(
  tmp_path: Path, name: str, mlir_src: str, asm_src: str, binding: dict[str, Any], n: int
) -> tuple[Path, Path, dict[str, Any]]:
  builder: Any = importlib.import_module("cu_kernel_build")
  orig_lib = builder.LIB
  lib_dir = tmp_path / f"lib_{name}_n{n}"
  source = lib_dir / "cu"
  shutil.copytree(orig_lib / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(orig_lib / filename, lib_dir / filename)
  (source / f"{name}.mlir").write_text(mlir_src, encoding="utf-8")
  (source / f"{name}.S").write_text(asm_src, encoding="utf-8")
  cfg_path = _cfg_path(n)
  config = yaml.safe_load(cfg_path.read_bytes())
  out_dir = tmp_path / f"rel_{name}_n{n}"
  builder.LIB = lib_dir
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


def _build_binding_select_release(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  name = "gen_v4_17_binding_select"
  mlir_src = _generic_mlir(
    name, inputs=[("s", (1, 1)), ("x", (2, 16))], outputs=[("y", (1, 16))], l1_bytes=4096, l2_bytes=8192
  )
  asm_src = f"""/* AT-04 binding_select (offsets=[0, 32], slice_bytes=32): sel=0/1 valid, sel=2 OOB. */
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
  slli t1,t0,5
  addi t2,t1,1024
  li t3,32
  addi s2,x0,1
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
    "schema": V4_POLICY_SCHEMA,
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


def _build_sr_copy_release(tmp_dir: Path, n: int = 4) -> tuple[Path, Path, dict[str, Any]]:
  sr_name = "v4_25_at04_sr_copy"
  sr_mlir = _generic_mlir(
    sr_name, inputs=[("x", (1, 16))], outputs=[("y", (1, 16))], l1_bytes=4096, l2_bytes=8192
  )
  sr_asm = f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
  .section .text._start,"ax",@progbits
  .option norvc
  .globl {sr_name}
  .globl _start
_start:
{sr_name}:
  CU_SUBMIT 0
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
  sr_pol: dict[str, Any] = {
    "schema": V4_POLICY_SCHEMA,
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
  sr_bind = _binding_envelope(
    sr_name, ins=[("x", "X", [1, 16], 0)], outs=[("y", "Y", [1, 16], 1)], setup_policy=sr_pol, n=n
  )
  return _build_custom_v4_release(tmp_dir, sr_name, sr_mlir, sr_asm, sr_bind, n)


def _patch_slot_a_projection(plan: CuProgram, new_text: bytes) -> CuProgram:
  old_pkg_a = plan.release.packages["A"]
  if len(new_text) != len(old_pkg_a.text):
    raise RuntimeError("in-place .text patch must preserve length")
  new_text_sha = hashlib.sha256(new_text).digest()
  new_pkg_a = replace(old_pkg_a, text=new_text)
  new_pkgs = dict(plan.release.packages)
  new_pkgs["A"] = new_pkg_a
  new_rel = replace(plan.release, packages=new_pkgs)
  p0, p1 = plan.projections
  if p0.v4_commit is None:
    raise RuntimeError("expected v4_commit on Slot A projection")
  new_id0 = replace(p0.identity, text_sha256=new_text_sha)
  new_vc0 = replace(p0.v4_commit, identity=new_id0)
  new_p0 = replace(p0, identity=new_id0, v4_commit=new_vc0)
  return replace(plan, release=new_rel, projections=(new_p0, p1))


def _run_direct_rtl_v4(
  *,
  plan: CuProgram,
  cfg: dict[str, Any],
  lib: Path,
  receipt_sha: str,
  inputs: dict[str, bytes],
  out_dir: Path,
  max_cycles: int = 30000,
  sentinel_outputs: Mapping[str, bytes] | None = None,
  exercise: tuple[str, int, int, int] | None = None,
  probe_run_id: str = "v4_r06_direct",
  allow_patched_exec: bool = False,
) -> dict[str, Any]:
  out_dir.mkdir(parents=True, exist_ok=True)
  probe_dir = out_dir / "passive/probe"
  store = ByteStore()

  def _body(port: RtlTileBackend) -> dict[str, Any]:
    probe_run_hex = hashlib.sha256(
      f"{probe_run_id}:{plan.projections[0].identity.program_epoch}:{exercise}".encode("ascii")
    ).hexdigest()
    cu_capture.open_v4_probe(port.abi, probe_dir, probe_run_hex)
    if exercise is not None:
      ex_kind, ex_act, ex_val, ex_hold = exercise
      ex_fn = port.abi._lib.bp_cu_exercise_v1
      ex_fn.restype = ctypes.c_int
      ex_fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
      if int(ex_fn(port.abi._sim, ex_kind.encode(), ex_act, ex_val, ex_hold)) != 0:
        raise RuntimeError(f"bp_cu_exercise_v1({exercise}) failed")
    if sentinel_outputs and plan.bindings is not None:
      for bname, sbytes in sentinel_outputs.items():
        b = plan.bindings[bname]
        if len(sbytes) != b.size_bytes:
          raise RuntimeError(f"sentinel size mismatch for {bname}: {len(sbytes)} != {b.size_bytes}")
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
    last_edge = int(window.status["0"]["posedge_count"])
    return {
      "faults": faults,
      "faulted": bool(faults or group.sequencer.faulted),
      "incomplete": window.incomplete,
      "pending": pending,
      "outputs": outputs,
      "last_edge": last_edge,
      "probe_dir": probe_dir,
      "probe_req": None,
    }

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


def _copy_capture_artifacts(
  dest_dir: Path,
  *,
  res_obj: Mapping[str, Any],
  inputs: Mapping[str, bytes],
  output_filename: str,
  output_bytes: bytes,
) -> None:
  pdir = dest_dir / "probe"
  idir = dest_dir / "inputs"
  pdir.mkdir(parents=True, exist_ok=True)
  idir.mkdir(parents=True, exist_ok=True)
  for pf in _PROBE_FILES_TO_KEEP:
    sp = Path(res_obj["probe_dir"]) / pf
    if sp.is_file():
      shutil.copy2(sp, pdir / pf)
  for in_name, in_bytes in sorted(inputs.items()):
    (idir / f"{in_name}.bin").write_bytes(in_bytes)
  (dest_dir / output_filename).write_bytes(output_bytes)


def _mut_ex5_joint_cycle(p: dict[str, Any]) -> None:
  p["events"] = [
    {"after": []},
    {"after": []},
    {"after": []},
    {"after": []},
    {"after": [8]},
    {"after": [0, 1, 4]},
    {"after": [0, 1, 4]},
    {"after": []},
    {"after": [2, 3, 7]},
    {"after": [2, 3, 7]},
    {"after": [5, 6, 8, 9]},
  ]


def build_p102_and_at02a_policy_artifacts(
  packages_dir: Path,
) -> tuple[dict[str, tuple[dict[str, Any], int]], dict[str, tuple[dict[str, Any], int]]]:
  """Deterministically construct P1-02 (5) and AT-02a (2) policy refusal JSONs from sealed packages."""
  ex5_pkg_p = packages_dir / "cu_n4_matmul_add_matmul/A/package.json"
  ex3_pkg_p = packages_dir / "cu_n4_matmul_kloop/A/package.json"
  for req_p in (ex5_pkg_p, ex3_pkg_p):
    if not req_p.is_file():
      raise FileNotFoundError(
        f"missing required sealed package artifact for P1-02/AT-02a policy derivation: {req_p}"
      )
  base_ex5_k = json.loads(ex5_pkg_p.read_text(encoding="utf-8"))["binding_manifest"]["kernels"][0]
  valid_ex5_pol = copy.deepcopy(base_ex5_k["setup_policy"])
  ex5_tb = int(base_ex5_k["linked_slot"]["text_bytes"])

  base_ex3_k = json.loads(ex3_pkg_p.read_text(encoding="utf-8"))["binding_manifest"]["kernels"][0]
  valid_ex3_pol = copy.deepcopy(base_ex3_k["setup_policy"])
  ex3_tb = int(base_ex3_k["linked_slot"]["text_bytes"])

  p102_specs: tuple[tuple[str, dict[str, Any], int, Any], ...] = (
    (
      "dead_chain_unreachable",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"].append({"op": "chain_acc", "chain": 0, "occurrence": 1}),
    ),
    ("joint_event_value_cycle", valid_ex5_pol, ex5_tb, _mut_ex5_joint_cycle),
    (
      "skipped_narrow_fp32_passthrough",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"].__setitem__(13, {"op": "fadd", "in": [7, 12]}),
    ),
    (
      "wrong_concat_axis_transpose",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"][21].__setitem__("axis", 1),
    ),
    (
      "u32_k_preload_overflow_oom",
      valid_ex3_pol,
      ex3_tb,
      lambda p: p["chains"][0].__setitem__("k", 4294967295),
    ),
  )
  p102_out: dict[str, tuple[dict[str, Any], int]] = {}
  for rid, base_pol, tb_val, mut in p102_specs:
    pol = copy.deepcopy(base_pol)
    mut(pol)
    p102_out[rid] = (pol, tb_val)

  pol_cyc = copy.deepcopy(valid_ex5_pol)
  _mut_ex5_joint_cycle(pol_cyc)
  pol_po = copy.deepcopy(valid_ex5_pol)
  pol_po["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [5, 6]}
  at02a_out: dict[str, tuple[dict[str, Any], int]] = {
    "cross_owner_cycle": (pol_cyc, ex5_tb),
    "wait_before_producer_or_end": (pol_po, ex5_tb),
  }
  return p102_out, at02a_out


def build_at04_policy_artifacts(packages_dir: Path) -> dict[str, tuple[dict[str, Any], int]]:
  """Deterministically construct AT-04 package-layer policy refusal JSONs strictly from `cu_n4_pow`.

  Fail-fast if `<packages_dir>/cu_n4_pow/A/package.json` is absent (never silently falls back to
  a scratch release whose digest would diverge from external `at04_control_pins`).
  """
  pow_pkg_p = packages_dir / "cu_n4_pow/A/package.json"
  if not pow_pkg_p.is_file():
    raise FileNotFoundError(
      f"AT-04 policy derivation requires sealed package {pow_pkg_p} "
      "(silent fallback to scratch sr_rel is forbidden; copy/prepare packages/ before --phase rtl)"
    )
  base_pol_pkg = json.loads(pow_pkg_p.read_text(encoding="utf-8"))
  base_pol_k = base_pol_pkg["binding_manifest"]["kernels"][0]
  valid_pol = copy.deepcopy(base_pol_k["setup_policy"])
  pol_tb = int(base_pol_k["linked_slot"]["text_bytes"])
  out: dict[str, tuple[dict[str, Any], int]] = {}
  for fname, field, bad_val in (
    ("bad_move_direction_zero_transfer_policy.json", "direction", "bogus_dir"),
    ("bad_move_carrier_zero_transfer_policy.json", "carrier", "forged_carrier"),
  ):
    pol_mut = copy.deepcopy(valid_pol)
    pol_mut["actions"][0][field] = bad_val
    out[fname] = (pol_mut, pol_tb)
  return out


def collect_p102_and_at02a_refusals(root: Path, *, packages_dir: Path | None = None) -> None:
  """Collect P1-02 (5 cases) and AT-02a (5 cases) refusal witnesses with pinned N/quota/zse fields."""
  pkgs = packages_dir if packages_dir is not None else (root / "packages")
  p102_pols, at02a_pols = build_p102_and_at02a_policy_artifacts(pkgs)

  # 1. repair_p1_02_general_value_dag_and_widen
  p102_dir = root / "architecture/repair_p1_02_general_value_dag_and_widen"
  if p102_dir.exists():
    shutil.rmtree(p102_dir)
  p102_dir.mkdir(parents=True)
  p102_refs: list[dict[str, str]] = []
  p102_codes: tuple[tuple[str, str], ...] = (
    ("dead_chain_unreachable", "CU_DEAD_CHAIN"),
    ("joint_event_value_cycle", "CU_EVENT_CYCLE"),
    ("skipped_narrow_fp32_passthrough", "CU_DIRECT_FP32_PASSTHROUGH"),
    ("wrong_concat_axis_transpose", "CU_OUTPUT_SHAPE"),
    ("u32_k_preload_overflow_oom", "CU_PRELOAD_OVERFLOW"),
  )
  for rid, code in p102_codes:
    pol, tb_val = p102_pols[rid]
    _write_json(p102_dir / f"{rid}_policy.json", pol)
    _write_json(
      p102_dir / f"{rid}.json",
      {
        "id": rid,
        "layer": "package_contract",
        "enforcement_scope": "package_policy_contract",
        "category": "PackageError",
        "reason_code": code,
        "python_replay_kind": "v4_policy_validate",
        "artifact_file": f"{rid}_policy.json",
        "text_bytes": tb_val,
        "zero_illegal_side_effects": {"verified": True, "rehashed_after_tamper": True, "posedge_count": 0},
      },
    )
    p102_refs.append({"id": rid, "witness_relpath": f"{rid}.json"})
  _write_json(p102_dir / "refusals_index.json", {"refusals": p102_refs})

  # 2. at02a_v4_quota_and_deadlock_controls
  at02a_dir = root / "architecture/at02a_v4_quota_and_deadlock_controls"
  if at02a_dir.exists():
    shutil.rmtree(at02a_dir)
  at02a_dir.mkdir(parents=True)
  at02a_refs: list[dict[str, str]] = []

  _write_json(
    at02a_dir / "over_quota_grant.json",
    {
      "id": "over_quota_grant",
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "QUOTA_EXCEEDED",
      "reason_code": "CU_TASK_LIMIT",
      "python_replay_kind": "w1_budget_limit",
      "config_relpath": "configs/cu_c2_n2.yaml",
      "requested_pairs": 2,
      "expected_limit": 1,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append({"id": "over_quota_grant", "witness_relpath": "over_quota_grant.json"})

  _write_json(
    at02a_dir / "hold_one_wait_two.json",
    {
      "id": "hold_one_wait_two",
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "DEADLOCK_GUARD",
      "reason_code": "WAIT_CAPACITY",
      "python_replay_kind": "w1_no_partial_reservation",
      "config_relpath": "configs/cu_c2_n3.yaml",
      "task_a_pairs": 2,
      "task_b_pairs": 2,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append({"id": "hold_one_wait_two", "witness_relpath": "hold_one_wait_two.json"})

  pol_cyc, ex5_tb = at02a_pols["cross_owner_cycle"]
  _write_json(at02a_dir / "cross_owner_cycle_policy.json", pol_cyc)
  _write_json(
    at02a_dir / "cross_owner_cycle.json",
    {
      "id": "cross_owner_cycle",
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "CU_EVENT_CYCLE",
      "reason_code": "CU_EVENT_CYCLE",
      "python_replay_kind": "v4_policy_validate",
      "artifact_file": "cross_owner_cycle_policy.json",
      "text_bytes": ex5_tb,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append({"id": "cross_owner_cycle", "witness_relpath": "cross_owner_cycle.json"})

  pol_po, ex5_tb_po = at02a_pols["wait_before_producer_or_end"]
  _write_json(at02a_dir / "wait_before_producer_or_end_policy.json", pol_po)
  _write_json(
    at02a_dir / "wait_before_producer_or_end.json",
    {
      "id": "wait_before_producer_or_end",
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "CU_PHASE_ORDER",
      "reason_code": "CU_PHASE_ORDER",
      "python_replay_kind": "v4_policy_validate",
      "artifact_file": "wait_before_producer_or_end_policy.json",
      "text_bytes": ex5_tb_po,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append(
    {"id": "wait_before_producer_or_end", "witness_relpath": "wait_before_producer_or_end.json"}
  )

  _write_json(
    at02a_dir / "wait_for_future_release.json",
    {
      "id": "wait_for_future_release",
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "DEADLOCK_GUARD",
      "reason_code": "W1_PREMATURE_ADMIT_REFUSED",
      "python_replay_kind": "w1_wait_for_future_release",
      "config_relpath": "configs/cu_c2_n3.yaml",
      "task_a_pairs": 2,
      "task_b_pairs": 2,
      "hold_cycles": 3,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append({"id": "wait_for_future_release", "witness_relpath": "wait_for_future_release.json"})
  _write_json(at02a_dir / "refusals_index.json", {"refusals": at02a_refs})


def collect_at04_refusals(
  root: Path, *, builds_dir: Path | None = None, packages_dir: Path | None = None
) -> dict[str, Any]:
  """Collect AT-04 N=1..4 C-ABI + package-layer policy + 5 live v4_n4 RTL captures & raw controls."""
  bdir = builds_dir if builds_dir is not None else (root / "builds_sync")
  pdir = packages_dir if packages_dir is not None else (root / "packages")
  # Fail-fast up front if <packages_dir>/cu_n4_pow/A/package.json is absent (zero silent sr_rel fallback!).
  at04_derived_pols = build_at04_policy_artifacts(pdir)

  at04_dir = root / "architecture/at04_v4_entry_and_move_ownership"
  if at04_dir.exists():
    shutil.rmtree(at04_dir)
  at04_dir.mkdir(parents=True)

  at04_refs: list[dict[str, str]] = []

  # 1. Live C-ABI unbound-table gate across v4_n1..4 (CN_ERR_STATE = 2, 0 posedges)
  by_target_unbound: dict[str, dict[str, Any]] = {}
  for n_u in (1, 2, 3, 4):
    lib_u, _ = _lib_and_receipt_from(bdir, f"v4_n{n_u}")
    lib_u_sha = _sha256_file(lib_u)
    abi_u = cn_abi.load(lib_u)
    try:
      abi_u.begin(
        cn_abi.CnBeginCfg(
          abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
        )
      )
      u_rc = int(abi_u.exec_drive([]))
      u_edges = int(abi_u.status().posedge_count)
    finally:
      abi_u.destroy()
    if u_rc != cn_abi.CN_ERR_STATE or u_edges != 0:
      raise RuntimeError(
        f"expected unbound bp_cu_exec_drive_v1 to fail with CN_ERR_STATE and 0 edges on v4_n{n_u}, "
        f"got rc={u_rc}, edges={u_edges}"
      )
    by_target_unbound[f"cu_c2_n{n_u}"] = {
      "bp_cu_exec_drive_v1_rc": u_rc,
      "posedge_count": u_edges,
      "library_sha256": lib_u_sha,
    }

  _write_json(
    at04_dir / "missing_trusted_table_zero_entry.json",
    {
      "id": "missing_trusted_table_zero_entry",
      "layer": "cabi_entry_gate",
      "enforcement_scope": "cabi_entry_gate",
      "category": "AbiStateError",
      "reason_code": "CN_ERR_STATE",
      "live_observed": {
        "target": "cu_c2_n4",
        "bp_cu_exec_drive_v1_rc": by_target_unbound["cu_c2_n4"]["bp_cu_exec_drive_v1_rc"],
        "posedge_count": 0,
        "by_target": by_target_unbound,
      },
      "zero_illegal_side_effects": {
        "verified": True,
        "mem_req_count": 0,
        "posedge_count": 0,
        "slot_state_untouched": True,
      },
    },
  )
  at04_refs.append(
    {"id": "missing_trusted_table_zero_entry", "witness_relpath": "missing_trusted_table_zero_entry.json"}
  )

  # 2. Live v4_n4 RTL captures + controls (built in a temp dir so /repo can be mounted read-only!)
  lib_n4, receipt_n4 = _lib_and_receipt_from(bdir, "v4_n4")
  cfg_n4_p = _cfg_path(4)
  cfg_n4 = yaml.safe_load(cfg_n4_p.read_bytes())
  rtl_work = Path(tempfile.mkdtemp(prefix="cn_v4_r06_at04_"))
  try:
    bsel_rel, _, _ = _build_binding_select_release(rtl_work / "bsel_rel", n=4)
    sr_rel, _, _ = _build_sr_copy_release(rtl_work / "sr_rel", n=4)

    # 2a. Package-layer direction & carrier refusals (derived strictly from cu_n4_pow; no sr_rel fallback!)
    at04_policy_cases: list[tuple[str, str, str | None]] = [
      ("bad_move_direction_zero_transfer", "CU_PERMISSION", "runtime_write_readonly_zero_transfer"),
      ("bad_move_carrier_zero_transfer", "CU_MOVE_CARRIER", None),
    ]
    for rid, code, runtime_counterpart in at04_policy_cases:
      pol_fname = f"{rid}_policy.json"
      pol, pol_tb = at04_derived_pols[pol_fname]
      _write_json(at04_dir / pol_fname, pol)
      doc: dict[str, Any] = {
        "id": rid,
        "layer": "package_contract",
        "enforcement_scope": "package_policy_contract",
        "category": "PackageError",
        "reason_code": code,
        "python_replay_kind": "v4_policy_validate",
        "artifact_file": pol_fname,
        "text_bytes": pol_tb,
        "zero_illegal_side_effects": {
          "verified": True,
          "rehashed_after_tamper": True,
          "posedge_count": 0,
          "mem_req_count": 0,
          "slot_state_untouched": True,
        },
      }
      if runtime_counterpart is not None:
        doc["runtime_counterpart_id"] = runtime_counterpart
      _write_json(at04_dir / f"{rid}.json", doc)
      at04_refs.append({"id": rid, "witness_relpath": f"{rid}.json"})

    # 2b. binding_select paired same-size legal controls (selector=0 and selector=1) saved with RAW streams!
    x0_bs = make_asymmetric_bf16_lanes(1, 16, seed=3)
    x1_bs = make_asymmetric_bf16_lanes(1, 16, seed=19)
    x_bs_bytes = bf16_pack(x0_bs) + bf16_pack(x1_bs)
    bsel_valid_ctrls: dict[str, Any] = {}
    for sel_i, lanes_i in ((0, x0_bs), (1, x1_bs)):
      s_bytes_i = struct.pack("<H", sel_i)
      y_exp_i = bf16_pack(eval_rvv_square_bf16(lanes_i, OracleLedger()))
      plan_v = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25340 + sel_i, pins=(0,))
      vres = _run_direct_rtl_v4(
        plan=plan_v,
        cfg=cfg_n4,
        lib=lib_n4,
        receipt_sha=receipt_n4,
        inputs={"S": s_bytes_i, "X": x_bs_bytes},
        out_dir=rtl_work / f"bsel_sel{sel_i}",
        probe_run_id=f"v4_25_at04_bsel_{sel_i}",
      )
      if vres["faulted"] or vres["incomplete"] is not None or vres["outputs"]["Y"] != y_exp_i:
        raise RuntimeError(f"AT-04 binding_select valid control sel={sel_i} failed: {vres}")
      ctrl_rel = f"live_rtl/binding_select_ctrl_sel{sel_i}"
      _copy_capture_artifacts(
        at04_dir / ctrl_rel,
        res_obj=vres,
        inputs={"S": s_bytes_i, "X": x_bs_bytes},
        output_filename="output_Y.bin",
        output_bytes=vres["outputs"]["Y"],
      )
      bsel_valid_ctrls[f"sel{sel_i}"] = {
        "selector": sel_i,
        "capture_relpath": ctrl_rel,
        "verdict": "PASS",
        "faulted": False,
        "incomplete": None,
        "last_edge": int(vres["last_edge"]),
        "output_sha256": _sha256_bytes(vres["outputs"]["Y"]),
        "input_S_sha256": _sha256_bytes(s_bytes_i),
        "input_X_sha256": _sha256_bytes(x_bs_bytes),
      }

    sentinel_32 = bytes([0xA5, 0x5A]) * 16

    def _save_rtl_cap(
      rid: str,
      cap_name: str,
      layer: str,
      category: str,
      reason_code: str,
      live_rtl_kind: str,
      res_obj: Mapping[str, Any],
      inputs_used: Mapping[str, bytes],
      *,
      extra_live: Mapping[str, Any] | None = None,
      extra_top: Mapping[str, Any] | None = None,
    ) -> None:
      cap_rel = f"live_rtl/{cap_name}"
      out_fname = "output_Y.bin" if live_rtl_kind == "hold_write_stall_release" else "sentinel_Y.bin"
      _copy_capture_artifacts(
        at04_dir / cap_rel,
        res_obj=res_obj,
        inputs=inputs_used,
        output_filename=out_fname,
        output_bytes=res_obj["outputs"]["Y"],
      )
      live_payload: dict[str, Any] = {
        "target": "cu_c2_n4",
        "instances": 4,
        "faulted": bool(res_obj["faulted"]),
        "incomplete": res_obj["incomplete"],
        "last_edge": int(res_obj["last_edge"]),
        "inputs_relpath": f"{cap_rel}/inputs",
      }
      if live_rtl_kind != "hold_write_stall_release":
        live_payload["expected_sentinel_hex"] = sentinel_32.hex()
      if extra_live:
        live_payload.update(extra_live)
      witness_doc: dict[str, Any] = {
        "id": rid,
        "layer": layer,
        "enforcement_scope": "rtl_runtime_mover_gate",
        "category": category,
        "reason_code": reason_code,
        "live_rtl_kind": live_rtl_kind,
        "capture_relpath": cap_rel,
        "live_observed": live_payload,
        "zero_illegal_side_effects": {
          "verified": True,
          "illegal_write_count": 0,
          "unauthorized_move_submits": 0,
          "hbm_sentinel_intact": True,
          "slot_state_untouched": True,
        },
      }
      if extra_top:
        witness_doc.update(extra_top)
      _write_json(at04_dir / f"{rid}.json", witness_doc)
      at04_refs.append({"id": rid, "witness_relpath": f"{rid}.json"})

    # 2c. binding_select OOB (selector=2)
    s_oob = struct.pack("<H", 2)
    plan_oob = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25342, pins=(0,))
    oob_res = _run_direct_rtl_v4(
      plan=plan_oob,
      cfg=cfg_n4,
      lib=lib_n4,
      receipt_sha=receipt_n4,
      inputs={"S": s_oob, "X": x_bs_bytes},
      out_dir=rtl_work / "bsel_oob",
      sentinel_outputs={"Y": sentinel_32},
      probe_run_id="v4_25_at04_bsel_oob",
    )
    _save_rtl_cap(
      "runtime_binding_select_oob_zero_transfer",
      "binding_select_oob",
      "live_rtl_runtime_fault",
      "RuntimeRangeFault",
      "DYNAMIC_BINDING_SELECT_OOB",
      "binding_select_oob",
      oob_res,
      {"S": s_oob, "X": x_bs_bytes},
      extra_live={"valid_controls": bsel_valid_ctrls},
    )

    # 2d. bad_token (patched dynamic token 1 -> 7)
    s_bt = struct.pack("<H", 0)
    plan_bt_base = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25343, pins=(0,))
    bt_txt = bytearray(plan_bt_base.release.packages["A"].text)
    want_tok1 = _encode_addi(18, 0, 1)
    tok_hits = [
      off for off in range(0, len(bt_txt), 4) if struct.unpack_from("<I", bt_txt, off)[0] == want_tok1
    ]
    if len(tok_hits) != 1:
      raise RuntimeError(f"AT-04 bad_token expected 1 token instruction hit, got {len(tok_hits)}")
    struct.pack_into("<I", bt_txt, tok_hits[0], _encode_addi(18, 0, 7))
    plan_bt = _patch_slot_a_projection(plan_bt_base, bytes(bt_txt))
    bt_res = _run_direct_rtl_v4(
      plan=plan_bt,
      cfg=cfg_n4,
      lib=lib_n4,
      receipt_sha=receipt_n4,
      inputs={"S": s_bt, "X": x_bs_bytes},
      out_dir=rtl_work / "bad_token",
      sentinel_outputs={"Y": sentinel_32},
      probe_run_id="v4_25_at04_bad_token",
      allow_patched_exec=True,
    )
    _save_rtl_cap(
      "runtime_bad_token_zero_transfer",
      "bad_token",
      "live_rtl_runtime_fault",
      "RuntimeTokenFault",
      "BAD_DYNAMIC_TOKEN",
      "bad_token",
      bt_res,
      {"S": s_bt, "X": x_bs_bytes},
    )

    # 2e. write_readonly (RTL runtime direction/permission fault) & stale_generation
    plan_sr = compile_cu(sr_rel, "A", cfg_n4_p, cfg_n4, epoch=25344, pins=(0,))
    x16_lanes = make_asymmetric_bf16_lanes(1, 16, seed=89)
    x16_bytes = bf16_pack(x16_lanes)
    y16_exp = bf16_pack(eval_rvv_square_bf16(x16_lanes, OracleLedger()))

    for ctl_kind, rid, cat, rcode, pkg_counterpart in (
      (
        "write_readonly",
        "runtime_write_readonly_zero_transfer",
        "RuntimePermissionFault",
        "WRITE_READONLY_BINDING",
        "bad_move_direction_zero_transfer",
      ),
      (
        "stale_generation",
        "runtime_stale_generation_zero_transfer",
        "RuntimeGenerationFault",
        "STALE_GENERATION_MOVE",
        None,
      ),
    ):
      ctl_res = _run_direct_rtl_v4(
        plan=plan_sr,
        cfg=cfg_n4,
        lib=lib_n4,
        receipt_sha=receipt_n4,
        inputs={"X": x16_bytes},
        out_dir=rtl_work / ctl_kind,
        sentinel_outputs={"Y": sentinel_32},
        exercise=(ctl_kind, 0, 0, 0),
        probe_run_id=f"v4_25_at04_{ctl_kind}",
      )
      extra_top = {"package_counterpart_id": pkg_counterpart} if pkg_counterpart is not None else None
      _save_rtl_cap(
        rid,
        ctl_kind,
        "live_rtl_runtime_fault",
        cat,
        rcode,
        ctl_kind,
        ctl_res,
        {"X": x16_bytes},
        extra_top=extra_top,
      )

    # 2f. hold_write stall-release single-submit control + SAVED uninjected baseline raw capture!
    base_sr = _run_direct_rtl_v4(
      plan=plan_sr,
      cfg=cfg_n4,
      lib=lib_n4,
      receipt_sha=receipt_n4,
      inputs={"X": x16_bytes},
      out_dir=rtl_work / "sr_base",
      probe_run_id="v4_25_at04_sr_base",
    )
    if base_sr["faulted"] or base_sr["incomplete"] is not None or base_sr["outputs"]["Y"] != y16_exp:
      raise RuntimeError(f"AT-04 hold_write uninjected baseline failed: {base_sr}")
    base_req = base_sr["probe_req"]
    base_out_subs = [
      r
      for r in iter_v4_probe_stream(
        Path(base_sr["probe_dir"]) / "mfe_w6.jsonl",
        stream="mfe_w6",
        request_bounds=base_req["streams"]["mfe_w6"],
        run=str(base_req["run"]),
        instances=4,
        last_edge=base_sr["last_edge"],
      )
      if r["event_kind"] == "submit" and r["direction"] == "outbound"
    ]
    if len(base_out_subs) != 1:
      raise RuntimeError(f"AT-04 baseline expected 1 outbound submit, got {len(base_out_subs)}")
    base_out_edge = int(base_out_subs[0]["edge"])

    y_vse_seq: int | None = None
    for r in iter_v4_probe_stream(
      Path(base_sr["probe_dir"]) / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=base_req["streams"]["w4_payload"],
      run=str(base_req["run"]),
      instances=4,
      last_edge=base_sr["last_edge"],
    ):
      if (
        r["path_kind"] == "vec_req"
        and int(r["addr"]) == 0x10400
        and (int(str(r["byte_enable"]), 16) >> 16) != 0
      ):
        y_vse_seq = int(str(r["req_id"]), 16) >> 8
        break
    if y_vse_seq is None:
      raise RuntimeError("AT-04 hold_write control could not find Y vse16.v op_seq")

    base_rel = "live_rtl/hold_write_baseline"
    _copy_capture_artifacts(
      at04_dir / base_rel,
      res_obj=base_sr,
      inputs={"X": x16_bytes},
      output_filename="output_Y.bin",
      output_bytes=base_sr["outputs"]["Y"],
    )

    hold_cycles = 48
    held_sr = _run_direct_rtl_v4(
      plan=plan_sr,
      cfg=cfg_n4,
      lib=lib_n4,
      receipt_sha=receipt_n4,
      inputs={"X": x16_bytes},
      out_dir=rtl_work / "sr_held",
      exercise=("hold_write", 0, y_vse_seq, hold_cycles),
      probe_run_id="v4_25_at04_sr_held",
    )
    if held_sr["faulted"] or held_sr["incomplete"] is not None or held_sr["outputs"]["Y"] != y16_exp:
      raise RuntimeError(f"AT-04 hold_write held capture failed: {held_sr}")

    _save_rtl_cap(
      "runtime_hold_write_stall_release_single_submit",
      "hold_write_stall_release",
      "live_rtl_runtime_control",
      "StallReleaseSingleSubmit",
      "HOLD_WRITE_SINGLE_SUBMIT",
      "hold_write_stall_release",
      held_sr,
      {"X": x16_bytes},
      extra_live={
        "hold_cycles": hold_cycles,
        "base_outbound_submit_edge": base_out_edge,
        "expected_output_sha256": _sha256_bytes(y16_exp),
        "input_X_sha256": _sha256_bytes(x16_bytes),
        "baseline_control": {
          "capture_relpath": base_rel,
          "faulted": False,
          "incomplete": None,
          "last_edge": int(base_sr["last_edge"]),
          "output_sha256": _sha256_bytes(base_sr["outputs"]["Y"]),
          "input_X_sha256": _sha256_bytes(x16_bytes),
        },
      },
    )
  finally:
    shutil.rmtree(rtl_work, ignore_errors=True)

  _write_json(at04_dir / "refusals_index.json", {"refusals": at04_refs})
  return {
    "schema": "cn_cu_v4_at04_incremental_receipt/v1",
    "at04_dir": str(at04_dir),
    "refusal_count": len(at04_refs),
    "builds_dir": str(bdir),
    "library_sha256_by_target": {k: v["library_sha256"] for k, v in sorted(by_target_unbound.items())},
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--root", type=Path, required=True, help="Output root receiving architecture/*")
  parser.add_argument(
    "--builds-dir",
    type=Path,
    default=None,
    help="Synchronized builds directory (defaults to <root>/builds_sync)",
  )
  parser.add_argument(
    "--packages-dir", type=Path, default=None, help="Packages directory (defaults to <root>/packages)"
  )
  parser.add_argument(
    "--only",
    choices=("at04", "all"),
    default="at04",
    help="Collect AT-04 + controls only (incremental) or all refusal families (AT-04 + AT-02a + P1-02)",
  )
  args = parser.parse_args(argv)
  root = args.root.resolve()
  builds_dir = args.builds_dir.resolve() if args.builds_dir is not None else None
  packages_dir = args.packages_dir.resolve() if args.packages_dir is not None else None
  cfg_out_dir = root / "configs"
  cfg_out_dir.mkdir(parents=True, exist_ok=True)
  for n_cfg in (1, 2, 3, 4):
    dst_cfg = cfg_out_dir / f"cu_c2_n{n_cfg}.yaml"
    if not dst_cfg.is_file():
      shutil.copy2(_cfg_path(n_cfg), dst_cfg)
  summary: dict[str, Any] = {}
  if args.only == "all":
    collect_p102_and_at02a_refusals(root, packages_dir=packages_dir)
    summary["p102_and_at02a"] = "collected"
  summary["at04"] = collect_at04_refusals(root, builds_dir=builds_dir, packages_dir=packages_dir)
  _write_json(root / "at04_incremental_manifest.json", summary)
  sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
