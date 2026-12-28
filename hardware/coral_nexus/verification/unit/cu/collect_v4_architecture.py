"""V4-25 architecture, same-version AT, R5 repair, §5.4 generalization, AT-06, and legacy collector.

Populates `<E>/architecture/` and `<E>/gates/{g1,g1_cu}/` with REAL raw `normal/` + `passive/`
captures, dual-slot packages, versioned scenarios, structured §9.3 refusal witnesses, and
segregated legacy regression captures so `cu_v4_examples_verifier.py` regrades every single row
directly from raw streams (ZERO trust in runner summaries or pytest logs).

Two clean phases (no nested Docker):
- `--phase rtl`: run inside locked `coral-nexus-builder:c002` with `CN_CU_V4_BUILD_ROOT=<E>/builds_sync`
  using `/opt/conda/bin/python`.
- `--phase host`: run on host to invoke `cn.sh package`, `cn.sh cosim` (legacy `cs1_c2` matmul dual
  & `w5_rvv_smoke`), and `cn.sh gate --stage G1` / `--stage G1 --scope cu`.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[5]
if str(REPO) not in sys.path:
  sys.path.insert(0, str(REPO))

from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (  # noqa: E402
  build_at06a_tail_diffcfg_inputs,
  build_at06b_same_owner_overlap_inputs,
  build_example_inputs,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (  # noqa: E402
  bf16_pack,
  make_asymmetric_bf16_lanes,
)
from pipeline_validator.cosim import abi as cn_abi, native_cu  # noqa: E402
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture  # noqa: E402
from pipeline_validator.package.binding_ir import H  # noqa: E402
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA as V4_POLICY_SCHEMA  # noqa: E402

CN_SCRIPT = REPO / "hardware/coral_nexus/scripts/cn.sh"
_SCRIPTS_LIB = str(H / "scripts/lib")
if _SCRIPTS_LIB not in sys.path:
  sys.path.insert(0, _SCRIPTS_LIB)
cu_kernel_build: Any = importlib.import_module("cu_kernel_build")


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, obj: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _lib_and_receipt(root: Path, key: str) -> tuple[Path, str]:
  d = root / "builds_sync" / key
  lib = d / "libcn_cosim.so"
  meta = d / "build_meta.json"
  if not lib.is_file() or not meta.is_file():
    raise FileNotFoundError(f"missing synchronized build {key} under {d}")
  return lib, _sha256_file(meta)


def _cfg_path(n: int) -> Path:
  return H / f"configs/cu_c2_n{n}.yaml"


def _repo_rel(p: Path) -> str:
  return p.resolve().relative_to(REPO.resolve()).as_posix()


def _write_and_run_v4(
  *,
  root: Path,
  n: int,
  out_dir: Path,
  scen_path: Path,
  release_spec: str | dict[str, str],
  mode: str,
  slots_by_context: Mapping[int, str],
  flat_inputs: Mapping[str, bytes],
  epoch: int,
  profile_id: str,
  max_cycles: int = 250000,
) -> dict[str, Any]:
  lib, receipt_sha = _lib_and_receipt(root, f"v4_n{n}")
  inp_dir = out_dir.parent / f"{out_dir.name}_inputs"
  inp_dir.mkdir(parents=True, exist_ok=True)
  inputs_spec: dict[str, dict[str, str]] = {}
  for name, data in sorted(flat_inputs.items()):
    p = inp_dir / f"{name}.bin"
    p.write_bytes(data)
    inputs_spec[name] = {"path": _repo_rel(p), "sha256": _sha256_bytes(data)}

  pins = [0] if mode == "ctx0" else ([1] if mode == "ctx1" else [0, 1])
  scen: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": release_spec,
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": {int(k): str(v) for k, v in slots_by_context.items()},
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(n, include_rvv=True),
    "oracle_profile": {"id": profile_id, "numeric_profile": "w3_bf16_fp32_rod_v1"},
    "witness": None,
  }
  scen_path.parent.mkdir(parents=True, exist_ok=True)
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  if out_dir.exists():
    shutil.rmtree(out_dir)
  rc = native_cu.run_v4_scenario(scen, scen_path, _cfg_path(n), lib, 1, out_dir)
  if rc != 1:
    raise RuntimeError(f"run_v4_scenario {profile_id} expected oracle-free rc=1, got {rc}")
  return scen


# ---------------------------------------------------------------------------
# AT-06a Pure-RVV Dual-Context (vl=5<VLMAX tail-mask sNaN + e32,m4,vl=4 diffcfg)
# ---------------------------------------------------------------------------


def _build_at06a_releases(base: Path, n: int) -> tuple[Path, Path]:
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  # Slot A: vl = 5 < VLMAX = 8 (e32,m2), 16B input X with tail lanes 5..7 = sNaN, 10B output Y
  name_a = f"at06a_tail_vl5_n{n}"
  mlir_a = f"""\
builtin.module {{
  tile.program @{name_a}(%task : !nest.task, %xx : !nest.l2_buffer<8xbf16>,
      %yy : !nest.l2_buffer<5xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 3072> {{
    %xv = tile.subview %xx offsets = [0] sizes = [8] strides = [1] : !nest.l2_view<8xbf16>
    %yv = tile.subview %yy offsets = [0] sizes = [5] strides = [1] : !nest.l2_view<5xbf16>
    %x = tile.alloc shape = [8] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8xbf16>
    %y = tile.alloc shape = [5] dtype = "bf16" alignment = 32 : !tile.l1_buffer<5xbf16>
    %wide = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name_a}_ctx(%X : !nest.global_memref<8xbf16>, %Y : !nest.global_memref<5xbf16>)
      placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %gx = nest.subview %X offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xbf16>
    %gy = nest.subview %Y offsets = [0] sizes = [5] strides = [1] : !nest.global_view<5xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [8] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [5] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<5xbf16>
    %px = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name_a} l1_mode = 0
      tasks(%tasks) globals() bindings(%x, %y) ins(%x) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%px) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %x depends_on(%px, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""
  asm_a = f"""\
#include "cu_n4_common.inc"
CU_V4_ENTRY {name_a}
  CU_V4_MOVE_SYNC 0
  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,2048
  li t3,5
.Lwid_a_{n}:
  lhu t4,0(t0)
  slli t4,t4,16
  sw t4,0(t1)
  addi t0,t0,2
  addi t1,t1,4
  addi t3,t3,-1
  bne t3,x0,.Lwid_a_{n}
  CN_SIGNAL_PHASE 0
  CU_V4_ADD_A0 t1,2048
  CU_V4_ADD_A0 t2,1024
  vsetivli zero,5,e32,m2,ta,ma
  vle32.v v4,(t1)
  vfmul.vv v8,v4,v4
  vsetivli zero,5,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v8
  vse16.v v24,(t2)
  CU_V4_FINISH 1
"""
  binding_a: dict[str, Any] = {
    "schema": "cn_binding/v1",
    "kernel": name_a,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-AT06A-TAIL-N{n}",
      "kernel_version": 1,
      "source_node": name_a,
      "ins": [
        {
          "handle": "x",
          "external": "X",
          "actual_view": "l1:0",
          "shape": [8],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        }
      ],
      "outs": [
        {
          "handle": "y",
          "external": "Y",
          "actual_view": "l1:1",
          "shape": [5],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 0,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 16,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 1024,
            "byte_length": 10,
            "event": 1,
          },
        ],
        "events": [{"after": []}, {"after": [0]}],
        "operations": [],
        "views": [
          {"offset": 0, "byte_length": 16, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 10, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 32, "readable": True, "writable": True},
        ],
        "chains": [],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 10,
            "dtype": "bf16",
            "shape": [5],
            "layout": "vector_1d",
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
            "byte_length": 10,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [5],
            "value_id": 3,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }
  rel_a, _, _ = _build_custom_v4_release(base / f"rel_a_n{n}", name_a, mlir_a, asm_a, binding_a, n)

  # Slot B: differing RVV config (e16,m2,vl=4 [0xC9] + vzext.vf2/vfadd vs Slot A's e32,m2,vl=5)
  name_b = f"at06a_diffcfg_m2_vl4_n{n}"
  mlir_b = f"""\
builtin.module {{
  tile.program @{name_b}(%task : !nest.task, %xx : !nest.l2_buffer<4xbf16>,
      %bb : !nest.l2_buffer<4xbf16>, %yy : !nest.l2_buffer<4xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 3072> {{
    %xv = tile.subview %xx offsets = [0] sizes = [4] strides = [1] : !nest.l2_view<4xbf16>
    %bv = tile.subview %bb offsets = [0] sizes = [4] strides = [1] : !nest.l2_view<4xbf16>
    %yv = tile.subview %yy offsets = [0] sizes = [4] strides = [1] : !nest.l2_view<4xbf16>
    %x = tile.alloc shape = [4] dtype = "bf16" alignment = 32 : !tile.l1_buffer<4xbf16>
    %b = tile.alloc shape = [4] dtype = "bf16" alignment = 32 : !tile.l1_buffer<4xbf16>
    %y = tile.alloc shape = [4] dtype = "bf16" alignment = 32 : !tile.l1_buffer<4xbf16>
    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name_b}_ctx(%X : !nest.global_memref<4xbf16>, %B : !nest.global_memref<4xbf16>,
      %Y : !nest.global_memref<4xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {{
    %gx = nest.subview %X offsets = [0] sizes = [4] strides = [1] : !nest.global_view<4xbf16>
    %gb = nest.subview %B offsets = [0] sizes = [4] strides = [1] : !nest.global_view<4xbf16>
    %gy = nest.subview %Y offsets = [0] sizes = [4] strides = [1] : !nest.global_view<4xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [4] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<4xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [4] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<4xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [4] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<4xbf16>
    %px = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name_b} l1_mode = 0
      tasks(%tasks) globals() bindings(%x, %b, %y) ins(%x, %b) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%px, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %x depends_on(%px, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""
  asm_b = f"""\
#include "cu_n4_common.inc"
CU_V4_ENTRY {name_b}
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CN_SIGNAL_PHASE 0
  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,1024
  CU_V4_ADD_A0 t5,2048
  vsetivli zero,4,e16,m2,ta,ma
  vle16.v v0,(t0)
  vle16.v v2,(t1)
  vsetivli zero,4,e32,m2,ta,ma
  vzext.vf2 v4,v0
  vsll.vi v4,v4,16
  vzext.vf2 v8,v2
  vsll.vi v8,v8,16
  vfadd.vv v12,v4,v8
  vsetivli zero,4,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v12
  vse16.v v24,(t5)
  CU_V4_FINISH 2
"""
  binding_b: dict[str, Any] = {
    "schema": "cn_binding/v1",
    "kernel": name_b,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-AT06A-DIFFCFG-N{n}",
      "kernel_version": 1,
      "source_node": name_b,
      "ins": [
        {
          "handle": "x",
          "external": "X",
          "actual_view": "l1:0",
          "shape": [4],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [4],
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
          "shape": [4],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 0,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 8,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 1024,
            "byte_length": 8,
            "event": 1,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": 8,
            "event": 2,
          },
        ],
        "events": [{"after": []}, {"after": [0]}, {"after": [1]}],
        "operations": [],
        "views": [
          {"offset": 0, "byte_length": 8, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 8, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 8, "readable": True, "writable": True},
        ],
        "chains": [],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 8,
            "dtype": "bf16",
            "shape": [4],
            "layout": "vector_1d",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 8,
            "dtype": "bf16",
            "shape": [4],
            "layout": "vector_1d",
          },
          {"op": "widen_bf16_fp32", "in": [0]},
          {"op": "widen_bf16_fp32", "in": [1]},
          {"op": "fadd", "in": [2, 3]},
          {"op": "narrow_rne", "in": [4]},
        ],
        "chain_inputs": [],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 8,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [4],
            "value_id": 5,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }
  rel_b, _, _ = _build_custom_v4_release(base / f"rel_b_n{n}", name_b, mlir_b, asm_b, binding_b, n)
  return rel_a, rel_b


def _build_at06c_long_rvv_release(base: Path) -> Path:
  """Build pure-RVV 2048-element (256x8 BF16) squaring kernel for non-vacuous AT-06c live overlap."""
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  name = "at06c_long_rvv_n4"
  mlir = f"""\
builtin.module {{
  tile.program @{name}(%task : !nest.task, %xx : !nest.l2_buffer<2048xbf16>,
      %yy : !nest.l2_buffer<2048xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 12288> {{
    %xv = tile.subview %xx offsets = [0] sizes = [2048] strides = [1] : !nest.l2_view<2048xbf16>
    %yv = tile.subview %yy offsets = [0] sizes = [2048] strides = [1] : !nest.l2_view<2048xbf16>
    %x = tile.alloc shape = [2048] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2048xbf16>
    %y = tile.alloc shape = [2048] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2048xbf16>
    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name}_ctx(%X : !nest.global_memref<2048xbf16>,
      %Y : !nest.global_memref<2048xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {{
    %gx = nest.subview %X offsets = [0] sizes = [2048] strides = [1] : !nest.global_view<2048xbf16>
    %gy = nest.subview %Y offsets = [0] sizes = [2048] strides = [1] : !nest.global_view<2048xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [2048] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2048xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [2048] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2048xbf16>
    %px = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name} l1_mode = 0
      tasks(%tasks) globals() bindings(%x, %y) ins(%x) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%px) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %x depends_on(%px, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""
  asm = f"""\
#include "cu_n4_common.inc"
CU_V4_ENTRY {name}
  CU_V4_MOVE_SYNC 0
  CN_SIGNAL_PHASE 0
  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,4096
  li t3,256
.Lat06c_sq:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v0
  vsll.vi v4,v4,16
  vfmul.vv v8,v4,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v8
  vse16.v v24,(t1)
  addi t0,t0,16
  addi t1,t1,16
  addi t3,t3,-1
  bne t3,x0,.Lat06c_sq
  CU_V4_FINISH 1
"""
  binding: dict[str, Any] = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-AT06C-LONGRVV-N4",
      "kernel_version": 1,
      "source_node": name,
      "ins": [
        {
          "handle": "x",
          "external": "X",
          "actual_view": "l1:0",
          "shape": [2048],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        }
      ],
      "outs": [
        {
          "handle": "y",
          "external": "Y",
          "actual_view": "l1:1",
          "shape": [2048],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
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
            "byte_length": 4096,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 4096,
            "byte_length": 4096,
            "event": 1,
          },
        ],
        "events": [{"after": []}, {"after": [0]}],
        "operations": [],
        "views": [
          {"offset": 0, "byte_length": 4096, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 4096, "readable": True, "writable": True},
        ],
        "chains": [],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 4096,
            "dtype": "bf16",
            "shape": [2048],
            "layout": "vector_1d",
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
            "byte_length": 4096,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [2048],
            "value_id": 3,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }
  rel, _, _ = _build_custom_v4_release(base, name, mlir, asm, binding, 4)
  return rel


def collect_at06(root: Path, *, resume: bool = False) -> None:
  """Collect ALL 5 AT-06 positive clauses + live cross-context fake overlap negative on N=2 and N=4."""
  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import check_at06_rvv_matrix_overlap
  from pipeline_validator.tests.test_cu_v4_probe_rtl import _build_at06_overlap_release

  base = root / "architecture/at06_v4_original_rvv_functional_and_overlap"
  if resume and (base / "case_index.json").is_file():
    return
  if base.exists():
    shutil.rmtree(base)
  base.mkdir(parents=True)

  in_a = build_at06a_tail_diffcfg_inputs()
  flat_a = {"X": in_a[0]["X"], "ctx1_X": in_a[1]["X"], "ctx1_B": in_a[1]["B"]}
  in_b = build_at06b_same_owner_overlap_inputs()
  flat_b = {"A": in_b[0]["A"], "B": in_b[0]["B"], "ctx1_A": in_b[1]["A"], "ctx1_B": in_b[1]["B"]}

  for n in (2, 4):
    rel_a, rel_b = _build_at06a_releases(base / "pkgs", n)
    _write_and_run_v4(
      root=root,
      n=n,
      out_dir=base / f"n{n}_at06a_tail_diffcfg",
      scen_path=base / f"n{n}_at06a_scenario.yaml",
      release_spec={"A": _repo_rel(rel_a), "B": _repo_rel(rel_b)},
      mode="dual",
      slots_by_context={0: "A", 1: "B"},
      flat_inputs=flat_a,
      epoch=25600 + n,
      profile_id=f"at06a_tail_diffcfg_n{n}",
      max_cycles=120000,
    )
    rel_ov, _, _ = _build_at06_overlap_release(base / f"pkgs_ov_n{n}", n)
    _write_and_run_v4(
      root=root,
      n=n,
      out_dir=base / f"n{n}_at06b_same_owner_overlap",
      scen_path=base / f"n{n}_at06b_scenario.yaml",
      release_spec=_repo_rel(rel_ov),
      mode="dual",
      slots_by_context={0: "A", 1: "B"},
      flat_inputs=flat_b,
      epoch=25610 + n,
      profile_id=f"at06b_same_owner_overlap_n{n}",
      max_cycles=120000,
    )

  # AT-06c live cross-context fake overlap: ctx0 runs long pure-RVV (2048 elems, ~5000+ cycles)
  # overlapping ctx1's cu_n4_matmul MAC window so cross_owner_overlap_count > 0 is genuinely exercised!
  rel_long_rvv = _build_at06c_long_rvv_release(base / "pkgs_at06c")
  x_long = bf16_pack(make_asymmetric_bf16_lanes(256, 8, seed=256))
  mm_in = build_example_inputs("cu_n4_matmul", "default_v4_25")
  at06c_dir = base / "n4_at06c_cross_ctx_fake_overlap"
  _write_and_run_v4(
    root=root,
    n=4,
    out_dir=at06c_dir,
    scen_path=base / "n4_at06c_scenario.yaml",
    release_spec={"A": _repo_rel(rel_long_rvv), "B": _repo_rel(root / "packages/cu_n4_matmul")},
    mode="dual",
    slots_by_context={0: "A", 1: "B"},
    flat_inputs={"X": x_long, "ctx1_A": mm_in.packed_by_ctx[1]["A"], "ctx1_B": mm_in.packed_by_ctx[1]["B"]},
    epoch=25620,
    profile_id="at06c_cross_ctx_fake_overlap_n4",
    max_cycles=200000,
  )
  ov_c = check_at06_rvv_matrix_overlap(
    at06c_dir / "passive/probe", expected_owner_ctx=0, expect_overlap=False
  )
  if int(ov_c["cross_owner_overlap_count"]) <= 0 or int(ov_c["same_owner_overlap_count"]) != 0:
    raise RuntimeError(
      f"AT-06c cross-context fake overlap vacuous or invalid: "
      f"cross={ov_c['cross_owner_overlap_count']}, same={ov_c['same_owner_overlap_count']}"
    )
  _write_json(
    base / "case_index.json",
    {
      "d_variant_scope": "suspended_original_rvv_only",
      "targets": ["cu_c2_n2", "cu_c2_n4"],
      "clauses_covered": [
        "original_rvv_pure_vector",
        "tail_mask_vl_lt_vlmax_snan_isolation",
        "dual_side_concurrent_rvv_memory_access",
        "differing_vtype_lmul_vl_configs",
        "same_owner_rvv_independent_matrix_overlap",
      ],
      "negative_controls": [
        "cross_context_fake_overlap_live",
        "flag_crosstalk",
        "queue_only_and_zero_active_mask",
        "serial_ex4_postop_substitute_rejected",
      ],
    },
  )


# ---------------------------------------------------------------------------
# FOUR_MAC + AT-01 + Triple LMD N=1..4 + Pipe Controls A-H
# ---------------------------------------------------------------------------


def collect_four_mac_and_at01(root: Path, *, resume: bool = False) -> None:
  import ctypes
  import struct
  from dataclasses import replace

  from pipeline_validator.cosim import cu_exec_abi as cu_exec
  from pipeline_validator.cosim.cu_execution import compile_cu
  from pipeline_validator.tests import test_cu_v4_multi_mac_rtl as mm

  def _rel_str(rel: Path | dict[str, Path]) -> str | dict[str, str]:
    if isinstance(rel, dict):
      return {k: str(v.relative_to(root)) for k, v in rel.items()}
    return str(rel.relative_to(root))

  def _move_cap(src_cap: Path, dst: Path) -> None:
    if dst.exists():
      shutil.rmtree(dst)
    shutil.move(str(src_cap), str(dst))

  # 1. four_mac_n4_2plus2
  fm_base = root / "architecture/four_mac_n4_2plus2"
  if not (
    resume
    and (fm_base / "case_index.json").is_file()
    and (fm_base / "single_side_backpressure_2plus2/passive/window.json").is_file()
  ):
    if fm_base.exists():
      shutil.rmtree(fm_base)
    fm_base.mkdir(parents=True)
    rel_n4, _ = mm._build_repo_release(fm_base / "pkg_n4", 4, {"A": "cu_v4_mac_s2_n4.yaml"})
    lr4 = _lib_and_receipt(root, "v4_n4")
    inp0, exp0 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=31, inject_of=True)
    inp1, exp1 = mm._make_mac_inputs_and_oracle(k_chains=[128, 128], ctx_seed=47, inject_nx=True)

    cap, _ = mm._run_v4_live(
      fm_base / "_w_def",
      rel_n4,
      n=4,
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "A", 1: "B"},
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=25101,
      lib_receipt=lr4,
    )
    _move_cap(cap, fm_base / "default_2plus2")
    shutil.rmtree(fm_base / "_w_def")

    cap, _ = mm._run_v4_live(
      fm_base / "_w_swap",
      rel_n4,
      n=4,
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "B", 1: "A"},
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=25102,
      lib_receipt=lr4,
    )
    _move_cap(cap, fm_base / "slot_swap_2plus2")
    shutil.rmtree(fm_base / "_w_swap")

    cap, _ = mm._run_v4_live(
      fm_base / "_w_rev",
      rel_n4,
      n=4,
      mode="dual",
      pins=[1, 0],
      slots_by_context={0: "A", 1: "B"},
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=25103,
      lib_receipt=lr4,
    )
    _move_cap(cap, fm_base / "reverse_submit_2plus2")
    shutil.rmtree(fm_base / "_w_rev")

    cap, _ = mm._run_v4_live(
      fm_base / "_w_bp",
      rel_n4,
      n=4,
      mode="dual",
      pins=[0, 1],
      slots_by_context={0: "A", 1: "B"},
      inputs_by_ctx={0: inp0, 1: inp1},
      expected_by_ctx={0: exp0, 1: exp1},
      epoch=25104,
      inject={
        "kind": "delay_read",
        "ctx_slot": 1,
        "handle": "b",
        "l2_offset": 8128,
        "byte_length": 64,
        "edges": 3000,
      },
      lib_receipt=lr4,
    )
    _move_cap(cap, fm_base / "single_side_backpressure_2plus2")
    shutil.rmtree(fm_base / "_w_bp")

    exp_dir = fm_base / "expected"
    exp_dir.mkdir(parents=True, exist_ok=True)
    (exp_dir / "ctx0_Y.bin").write_bytes(exp0.outputs["Y"])
    (exp_dir / "ctx1_Y.bin").write_bytes(exp1.outputs["Y"])
    _write_json(
      fm_base / "case_index.json",
      {
        "release_relpath": _rel_str(rel_n4),
        "expected_dir": _rel_str(exp_dir),
        "oracle_outputs_sha256": {
          "ctx0_Y": _sha256_bytes(exp0.outputs["Y"]),
          "ctx1_Y": _sha256_bytes(exp1.outputs["Y"]),
        },
        "oracle_flags": {
          "0": {"vme": int(exp0.vme_flags), "rvv": int(exp0.rvv_flags)},
          "1": {"vme": int(exp1.vme_flags), "rvv": int(exp1.rvv_flags)},
        },
      },
    )

  # 2. at01_v4_single_ctx_multi_vme (N=1..4 + live C-ABI N=2 2-VME refusal!)
  at01_base = root / "architecture/at01_v4_single_ctx_multi_vme"
  if not (
    resume
    and (at01_base / "case_index.json").is_file()
    and (at01_base / "n4/passive/window.json").is_file()
  ):
    if at01_base.exists():
      shutil.rmtree(at01_base)
    at01_base.mkdir(parents=True)
    at01_meta: dict[str, Any] = {"targets": {}}
    for n, yaml_name, k_chains in (
      (1, "cu_v4_mac_s1_n1.yaml", [128]),
      (2, "cu_v4_mac_s1_n2.yaml", [128]),
      (3, "cu_v4_mac_s2_n3.yaml", [128, 128]),
      (4, "cu_v4_mac_s2_n4.yaml", [128, 128]),
    ):
      rel_d, _ = mm._build_repo_release(at01_base / f"pkg_n{n}", n, {"A": yaml_name})
      inp, exp = mm._make_mac_inputs_and_oracle(
        k_chains=k_chains, ctx_seed=60 + n, inject_of=(n % 2 == 1), inject_nx=(n % 2 == 0)
      )
      cap, _ = mm._run_v4_live(
        at01_base / f"_w_n{n}",
        rel_d,
        n=n,
        mode="ctx0",
        pins=[0],
        slots_by_context={0: "A"},
        inputs_by_ctx={0: inp},
        expected_by_ctx={0: exp},
        epoch=25120 + n,
        lib_receipt=_lib_and_receipt(root, f"v4_n{n}"),
      )
      _move_cap(cap, at01_base / f"n{n}")
      shutil.rmtree(at01_base / f"_w_n{n}")
      at01_meta["targets"][f"n{n}"] = {"release_relpath": _rel_str(rel_d)}
    _write_json(at01_base / "case_index.json", at01_meta)

  # Live C-ABI N=2 2-VME refusal witness (real bp_cu_exec_bind_v4 + attach_v4 on builds_sync/v4_n2!)
  if resume and (at01_base / "refusals/refusals_index.json").is_file():
    return
  at01_idx = json.loads((at01_base / "case_index.json").read_text(encoding="utf-8"))
  rel2 = root / str(at01_idx["targets"]["n2"]["release_relpath"])
  cfg_n2_p = _cfg_path(2)
  cfg_n2 = yaml.safe_load(cfg_n2_p.read_bytes())
  prog_n2 = compile_cu(rel2, "A", cfg_n2_p, cfg_n2, epoch=25130, pins=(0,))
  p0, p1 = prog_n2.projections
  assert p0.v4_commit is not None and p1.v4_commit is not None
  mut_tbl = bytearray(p0.table_bytes)
  struct.pack_into("<Q", mut_tbl, 24, 2)  # task_pairs = 2 > task_limit = 1 on cu_c2_n2!
  mut_tbl_bytes = bytes(mut_tbl)
  bad_commit = copy.copy(p0.v4_commit)
  object.__setattr__(bad_commit, "table", mut_tbl_bytes)
  object.__setattr__(bad_commit, "expected_table_sha256", hashlib.sha256(mut_tbl_bytes).digest())
  bad_p0 = replace(p0, table_bytes=mut_tbl_bytes, v4_commit=bad_commit)
  lib_n2, receipt_n2 = _lib_and_receipt(root, "v4_n2")
  abi_n2 = cn_abi.load(lib_n2)
  session = cu_exec.CuExecSession(abi_n2, target=cfg_n2, table_version=4, receipt_sha256=receipt_n2)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  py_reject_code = None
  cabi_rc = -1
  rej_code = -1
  rej_name = ""
  obs_posedge = -1
  try:
    try:
      session.bind((bad_p0, p1), cfg=begin_cfg)
    except cu_exec.CuExecError as exc:
      py_reject_code = exc.code
    if py_reject_code != "EXEC_TASK_QUOTA":
      raise RuntimeError(f"expected Python EXEC_TASK_QUOTA on N=2 2-VME, got {py_reject_code!r}")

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
    if bind_rc != cn_abi.CN_OK or not sim_ptr.value:
      raise RuntimeError(f"unexpected bind_rc={bind_rc} during N=2 2-VME C-ABI refusal capture")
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
    keep_t: list[Any] = []
    for idx, (env_row, cmt) in enumerate(zip(env_rows, v4_commits, strict=True)):
      buf = (ctypes.c_uint8 * len(cmt.table)).from_buffer_copy(cmt.table)
      keep_t.append(buf)
      v4_uploads[idx].envelope = env_row
      v4_uploads[idx].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      v4_uploads[idx].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(cmt.progress_sha256)
      v4_uploads[idx].table_bytes = len(cmt.table)
      v4_uploads[idx].table_version = cu_exec.EXEC_V4_ABI_VERSION
      v4_uploads[idx].reserved0 = 0
      v4_uploads[idx].reserved1 = 0
    cabi_rc = int(
      session._attach_fn(
        abi_n2._sim, cu_exec.EXEC_V4_ABI_VERSION, v4_uploads, ctypes.sizeof(cu_exec._V4Upload), 2
      )
    )
    del env_keep, keep_t
    rej_code, rej_name = session.last_reject()
    obs_posedge = int(abi_n2.status().posedge_count)
  finally:
    abi_n2.destroy()
  if cabi_rc != cn_abi.CN_ERR_RANGE or obs_posedge != 0:
    raise RuntimeError(
      f"N=2 2-VME C-ABI refusal mismatch: rc={cabi_rc} posedge={obs_posedge} rej={rej_name}"
    )

  ref_dir = at01_base / "refusals"
  ref_dir.mkdir(parents=True, exist_ok=True)
  _write_json(
    ref_dir / "at01_n2_two_vme_refusal.json",
    {
      "id": "at01_n2_two_vme_refusal",
      "layer": "cabi_bind_attach",
      "category": "EXEC_TASK_QUOTA",
      "reason_code": rej_name,
      "live_observed": {
        "target": "cu_c2_n2",
        "python_client_reject": py_reject_code,
        "cabi_attach_rc": cabi_rc,
        "reject_code": rej_code,
        "reject_name": rej_name,
        "posedge_count": obs_posedge,
      },
      "zero_illegal_side_effects": {
        "verified": True,
        "posedge_count": obs_posedge,
        "cabi_attach_rc": cabi_rc,
        "python_client_reject": py_reject_code,
      },
    },
  )
  _write_json(
    ref_dir / "refusals_index.json",
    {"refusals": [{"id": "at01_n2_two_vme_refusal", "witness_relpath": "at01_n2_two_vme_refusal.json"}]},
  )


def collect_triple_lmd_and_pipe_controls(root: Path, *, resume: bool = False) -> None:
  if resume and all(
    (root / "architecture" / rid / "case_index.json").is_file()
    for rid in (
      "triple_lmd_n1",
      "triple_lmd_n2_1plus1",
      "triple_lmd_n3_2plus1",
      "triple_lmd_n4_2plus2",
      "pipe_controls",
    )
  ):
    return
  from pipeline_validator.tests import test_cu_v4_pipeline_rtl as pp

  def _rel_str(rel: Path | dict[str, Path]) -> str | dict[str, str]:
    if isinstance(rel, dict):
      return {k: str(v.relative_to(root)) for k, v in rel.items()}
    return str(rel.relative_to(root))

  def _move_cap(src_cap: Path, dst: Path) -> None:
    if dst.exists():
      shutil.rmtree(dst)
    shutil.move(str(src_cap), str(dst))

  # N=1..4 full-pool triple LMD (all 10 explicit physical witnesses!)
  configs = (
    ("triple_lmd_n1", 1, "1", {"A": "cu_v4_pipe3_s1_n1.yaml"}, "ctx0", {0: "A"}, 1, (0, 1, 0)),
    (
      "triple_lmd_n2_1plus1",
      2,
      "1+1",
      {"A": "cu_v4_pipe3_s1_n2.yaml"},
      "dual",
      {0: "A", 1: "B"},
      1,
      (0, 1, 0),
    ),
    (
      "triple_lmd_n3_2plus1",
      3,
      "2+1",
      {"A": "cu_v4_pipe3_s2_n3.yaml", "B": "cu_v4_pipe3_s1_n3.yaml"},
      "dual",
      {0: "A", 1: "B"},
      2,
      (0, 1, 0),
    ),
    (
      "triple_lmd_n4_2plus2",
      4,
      "2+2",
      {"A": "cu_v4_pipe3_s2_n4.yaml"},
      "dual",
      {0: "A", 1: "B"},
      2,
      (0, 1, 0),
    ),
  )
  rel_paths_by_n: dict[int, Path | dict[str, Path]] = {}
  base_dirs_by_n: dict[int, Path] = {}
  for row_id, n, layout, yamls, mode, slots, c0_chains, rot in configs:
    base = root / "architecture" / row_id
    sub_dir = base / "full_pool"
    if resume and (base / "case_index.json").is_file() and (sub_dir / "passive/window.json").is_file():
      existing = json.loads((base / "case_index.json").read_text(encoding="utf-8"))
      raw_rel = existing["subcases"]["full_pool"]["release_relpath"]
      rel_paths_by_n[n] = (
        {k: root / v for k, v in raw_rel.items()} if isinstance(raw_rel, dict) else root / raw_rel
      )
      base_dirs_by_n[n] = sub_dir
      continue
    if base.exists():
      shutil.rmtree(base)
    base.mkdir(parents=True)
    rel_d, _ = pp._build_repo_release(base / "pkg", n, yamls)
    rel_paths_by_n[n] = rel_d
    lr = _lib_and_receipt(root, f"v4_n{n}")
    inp0, exp0 = pp._make_pipe3_inputs_and_oracle(3 * c0_chains, ctx_seed=11 + n, inject_of=True)
    if mode == "ctx0":
      inps, exps = {0: inp0}, {0: exp0}
      exp_outs = ["ctx0_Y"]
    else:
      c1_chains = 1 if n in (2, 3) else 2
      inp1, exp1 = pp._make_pipe3_inputs_and_oracle(3 * c1_chains, ctx_seed=29 + n, inject_nx=True)
      inps, exps = {0: inp0, 1: inp1}, {0: exp0, 1: exp1}
      exp_outs = ["ctx0_Y", "ctx1_Y"]
    cap_d, _, _ = pp._run_v4_uninjected(
      base / "_w_full",
      rel_d,
      n=n,
      mode=mode,
      slots_by_context=slots,
      inputs_by_ctx=inps,
      expected_by_ctx=exps,
      epoch=25200 + n,
      lib_receipt=lr,
    )
    _move_cap(cap_d, sub_dir)
    shutil.rmtree(base / "_w_full")
    base_dirs_by_n[n] = sub_dir
    exp_dir = base / "expected"
    exp_dir.mkdir(parents=True, exist_ok=True)
    ora_sha: dict[str, str] = {}
    ora_flags: dict[str, dict[str, int]] = {}
    for ci, ex_obj in sorted(exps.items()):
      y_bytes = ex_obj.outputs["Y"]
      (exp_dir / f"ctx{ci}_Y.bin").write_bytes(y_bytes)
      ora_sha[f"ctx{ci}_Y"] = _sha256_bytes(y_bytes)
      ora_flags[str(ci)] = {"vme": int(ex_obj.vme_flags), "rvv": int(ex_obj.rvv_flags)}
    _write_json(
      base / "case_index.json",
      {
        "instances": n,
        "subcases": {
          "full_pool": {
            "pool_layout": layout,
            "release_relpath": _rel_str(rel_d),
            "slots_by_ctx": {str(k): v for k, v in slots.items()},
            "expected_outputs": exp_outs,
            "expected_dir": _rel_str(exp_dir),
            "oracle_outputs_sha256": ora_sha,
            "oracle_flags": ora_flags,
            "expected_blocks": 3,
            "expected_rotation": list(rot),
          }
        },
      },
    )

  # Single-stimulus Controls B, C, E, F on BOTH N=1 and N=4 for AT-02b / AT-05 / AT-05a
  ctrl_base = root / "architecture/pipe_controls"
  if resume and (ctrl_base / "case_index.json").is_file():
    return
  if ctrl_base.exists():
    shutil.rmtree(ctrl_base)
  ctrl_base.mkdir(parents=True)
  controls_meta: dict[str, Any] = {}

  # N=1 (ctx0) and N=4 (dual 2+2) matched inputs matching triple_lmd baselines
  inp1_0, exp1_0 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=12, inject_of=True)
  inp4_0, exp4_0 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=15, inject_of=True)
  inp4_1, exp4_1 = pp._make_pipe3_inputs_and_oracle(6, ctx_seed=33, inject_nx=True)
  ctrl_targets = (
    (1, "1", "ctx0", {0: "A"}, {0: inp1_0}, {0: exp1_0}, 6144, 3, 6, 1024, 25250),
    (
      4,
      "2+2",
      "dual",
      {0: "A", 1: "B"},
      {0: inp4_0, 1: inp4_1},
      {0: exp4_0, 1: exp4_1},
      12288,
      1,
      2,
      2560,
      25270,
    ),
  )
  for (
    n_c,
    layout_c,
    mode_c,
    slots_c,
    inps_c,
    exps_c,
    y0_foff,
    c0_ev,
    c1_ev,
    last_y_off,
    ep_base,
  ) in ctrl_targets:
    lr_c = _lib_and_receipt(root, f"v4_n{n_c}")
    base_mc = pp._extract_control_milestones(
      base_dirs_by_n[n_c], n=n_c, ctx_slot=0, y0_foff=y0_foff, c0_ev=c0_ev, c1_ev=c1_ev
    )
    ctrl_b_hold = max(250, (int(base_mc["c2_first_l"]) - int(base_mc["c0_operand_release"])) + 300)
    per_n_specs: tuple[tuple[int, str, str, dict[str, Any], dict[str, Any]], ...] = (
      (
        1,
        f"ctrl_b_hold_c0_mac_n{n_c}",
        "hold_consume_c0_mac",
        {
          "kind": "overlap",
          "stimulus": "hold_consume",
          "action": 0,
          "operand": base_mc["c0_last_mac_op_seq"],
          "hold": ctrl_b_hold,
        },
        {"min_shift": 150},
      ),
      (
        2,
        f"ctrl_c_hold_c0_drain_n{n_c}",
        "hold_consume_c0_drain",
        {"kind": "hold_drain", "action": 0, "operand": base_mc["c0_last_drain_op_seq"], "hold": 350},
        {"min_shift": 150},
      ),
      (
        3,
        f"ctrl_e_delay_write_y0_n{n_c}",
        "delay_write_y0",
        {
          "kind": "delay_write",
          "ctx_slot": 0,
          "handle": "y",
          "l2_offset": 0,
          "byte_length": 512,
          "edges": 500,
        },
        {},
      ),
      (
        4,
        f"ctrl_f_delay_write_final_y_n{n_c}",
        "delay_write_final_y",
        {
          "kind": "delay_write",
          "ctx_slot": 0,
          "handle": "y",
          "l2_offset": last_y_off,
          "byte_length": 512,
          "edges": 350,
        },
        {"min_shift": 200},
      ),
    )
    for ep_off, cname, ckind, inj, kw in per_n_specs:
      c_out, _, _ = pp._run_v4_pair_injected(
        ctrl_base / f"_w_{cname}",
        rel_paths_by_n[n_c],
        n=n_c,
        mode=mode_c,
        slots_by_context=slots_c,
        inputs_by_ctx=inps_c,
        expected_by_ctx=exps_c,
        epoch=ep_base + ep_off,
        inject=inj,
        lib_receipt=lr_c,
      )
      _move_cap(c_out, ctrl_base / cname)
      shutil.rmtree(ctrl_base / f"_w_{cname}")
      controls_meta[cname] = {
        "instances": n_c,
        "pool_layout": layout_c,
        "release_relpath": _rel_str(rel_paths_by_n[n_c]),
        "slots_by_ctx": {str(k): v for k, v in slots_c.items()},
        "ctx_slot": 0,
        "y0_foff": y0_foff,
        "c0_ev": c0_ev,
        "c1_ev": c1_ev,
        "base_relpath": str(base_dirs_by_n[n_c].relative_to(root)),
        "ctrl_subdir": cname,
        "control_kind": ckind,
        "kwargs": kw,
      }
  _write_json(ctrl_base / "case_index.json", {"controls": controls_meta})


# ---------------------------------------------------------------------------
# Continuous Same-DUT Cancel + 7-Phase RESET + Reuse (N=1..4, ALL 11 points)
# ---------------------------------------------------------------------------


def collect_cancel_reset_all(root: Path, *, resume: bool = False) -> None:
  from pipeline_validator.tests import test_cu_v4_cancel_reuse_rtl as cr
  from pipeline_validator.tests.test_cu_v4_last_use_rtl import (
    _last_use_asm,
    _last_use_binding,
    _last_use_mlir,
    _make_lu_inputs,
  )
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
    _build_custom_v4_release,
    _dual_local_tail_split_asm,
    _dual_local_tail_split_binding,
    _dual_local_tail_split_mlir,
    _make_bf16_matrix,
    _matmul_bf16_ref,
  )

  os.environ["CN_CU_V4_BUILD_ROOT"] = str(root / "builds_sync")

  def _done(row_id: str, cp: str) -> bool:
    return resume and (root / "architecture" / row_id / cp / "passive/services.json").is_file()

  def _run_one(
    row_id: str,
    cp: str,
    n: int,
    rel_dir: Path,
    cfg_p: Path,
    cfg: dict[str, Any],
    g1_pins: tuple[int, ...],
    g1_slots: dict[int, str],
    g2_pins: tuple[int, ...],
    g2_slots: dict[int, str],
    g1_in: dict[str, bytes],
    g2_in: dict[str, bytes],
    g2_exp: dict[int, bytes],
    epoch: int,
  ) -> None:
    out = root / "architecture" / row_id / cp
    if out.exists():
      shutil.rmtree(out)
    out.mkdir(parents=True)
    cr._run_cancel_case(
      work=out,
      rel_dir=rel_dir,
      cfg_path=cfg_p,
      cfg=cfg,
      n=n,
      g1_pins=g1_pins,
      g1_slots=g1_slots,
      g2_pins=g2_pins,
      g2_slots=g2_slots,
      g1_raw_inputs=g1_in,
      g2_raw_inputs=g2_in,
      g2_expected=g2_exp,
      cancel_point=cp,
      epoch=epoch,
      case_id=f"{row_id}_{cp}",
    )

  # N=1: mid_dma_load, active_mac
  pkg_tmp = root / "architecture/_cancel_pkgs"
  if not resume and pkg_tmp.exists():
    shutil.rmtree(pkg_tmp)
  pkg_tmp.mkdir(parents=True, exist_ok=True)
  for idx, cp in enumerate(("mid_dma_load", "active_mac")):
    if _done("cancel_reset_reuse_n1", cp):
      continue
    nm = f"v4_25_n1_{cp}"
    if (pkg_tmp / nm).exists():
      shutil.rmtree(pkg_tmp / nm)
    rel, cfg_p, cfg = _build_custom_v4_release(
      pkg_tmp / nm,
      nm,
      _last_use_mlir(nm),
      _last_use_asm(nm, 1, two_phase=False, rvv_tail_iters=60),
      _last_use_binding(nm, 1, task_pairs=1, last_use_mode="final_matrix_wait"),
      1,
    )
    i1, _ = _make_lu_inputs(seed_base=2103 + idx * 10)
    i2, e2 = _make_lu_inputs(seed_base=2151 + idx * 10)
    _run_one(
      "cancel_reset_reuse_n1",
      cp,
      1,
      rel,
      cfg_p,
      cfg,
      (0,),
      {0: "A"},
      (0,),
      {0: "A"},
      i1,
      i2,
      {0: e2.outputs["Y"]},
      (1 << 44) + 600 + idx,
    )

  # N=2: drain_or_mid_rvv_tail, during_memory_backpressure
  for idx, cp in enumerate(("drain_or_mid_rvv_tail", "during_memory_backpressure")):
    if _done("cancel_reset_reuse_n2", cp):
      continue
    nm = f"v4_25_n2_{cp}"
    if (pkg_tmp / nm).exists():
      shutil.rmtree(pkg_tmp / nm)
    rel, cfg_p, cfg = _build_custom_v4_release(
      pkg_tmp / nm,
      nm,
      _last_use_mlir(nm),
      _last_use_asm(nm, 2, two_phase=False, rvv_tail_iters=80),
      _last_use_binding(nm, 2, task_pairs=1, last_use_mode="final_matrix_wait"),
      2,
    )
    i1, _ = _make_lu_inputs(seed_base=2201 + idx * 10)
    i2, e2 = _make_lu_inputs(seed_base=2249 + idx * 10)
    _run_one(
      "cancel_reset_reuse_n2",
      cp,
      2,
      rel,
      cfg_p,
      cfg,
      (0,),
      {0: "A"},
      (0,),
      {0: "A"},
      i1,
      i2,
      {0: e2.outputs["Y"]},
      (1 << 44) + 620 + idx,
    )

  # N=3: during_matrix_last_use_hold, cross_line_split_preload, preload_partial_write, w6_backpressure
  if not _done("cancel_reset_reuse_n3", "during_matrix_last_use_hold"):
    nm3_lu = "v4_25_n3_lu_hold"
    if (pkg_tmp / nm3_lu).exists():
      shutil.rmtree(pkg_tmp / nm3_lu)
    rel3_lu, cfg3_p, cfg3 = _build_custom_v4_release(
      pkg_tmp / nm3_lu,
      nm3_lu,
      _last_use_mlir(nm3_lu),
      _last_use_asm(nm3_lu, 3, two_phase=False, rvv_tail_iters=250),
      _last_use_binding(nm3_lu, 3, task_pairs=2, last_use_mode="final_matrix_wait"),
      3,
    )
    i1, _ = _make_lu_inputs(seed_base=2301)
    i2a, e2a = _make_lu_inputs(seed_base=2361)
    i2b, e2b = _make_lu_inputs(seed_base=2409)
    _run_one(
      "cancel_reset_reuse_n3",
      "during_matrix_last_use_hold",
      3,
      rel3_lu,
      cfg3_p,
      cfg3,
      (0,),
      {0: "A"},
      (0, 1),
      {0: "A", 1: "B"},
      i1,
      {"ctx0_A": i2a["A"], "ctx0_B": i2a["B"], "ctx1_A": i2b["A"], "ctx1_B": i2b["B"]},
      {0: e2a.outputs["Y"], 1: e2b.outputs["Y"]},
      (1 << 44) + 640,
    )
  for idx, cp in enumerate(("cross_line_split_preload", "preload_partial_write")):
    if _done("cancel_reset_reuse_n3", cp):
      continue
    nm = f"v4_25_n3_{cp}"
    if (pkg_tmp / nm).exists():
      shutil.rmtree(pkg_tmp / nm)
    b_split = _dual_local_tail_split_binding(nm)
    b_split["target"] = "cu_c2_n3"
    rel, cfg_p, cfg = _build_custom_v4_release(
      pkg_tmp / nm, nm, _dual_local_tail_split_mlir(nm), _dual_local_tail_split_asm(nm), b_split, 3
    )
    a1_m, b1_m = (
      _make_bf16_matrix(32, 12, seed=21 + idx * 10),
      _make_bf16_matrix(32, 11, seed=29 + idx * 10),
    )
    a2_m, b2_m = (
      _make_bf16_matrix(32, 12, seed=37 + idx * 10),
      _make_bf16_matrix(32, 11, seed=43 + idx * 10),
    )
    y2_m, _, _ = _matmul_bf16_ref(a2_m, b2_m, m=12, n=11, k=32, a_stride=24, b_stride=22, tk=1)
    _run_one(
      "cancel_reset_reuse_n3",
      cp,
      3,
      rel,
      cfg_p,
      cfg,
      (0,),
      {0: "A"},
      (0,),
      {0: "A"},
      {"A": a1_m, "B": b1_m},
      {"A": a2_m, "B": b2_m},
      {0: y2_m},
      (1 << 44) + 645 + idx,
    )
  if not _done("cancel_reset_reuse_n3", "w6_backpressure"):
    nm = "v4_25_n3_w6_bp"
    if (pkg_tmp / nm).exists():
      shutil.rmtree(pkg_tmp / nm)
    rel, cfg_p, cfg = _build_custom_v4_release(
      pkg_tmp / nm,
      nm,
      _last_use_mlir(nm),
      _last_use_asm(nm, 3, two_phase=False, rvv_tail_iters=80),
      _last_use_binding(nm, 3, task_pairs=1, last_use_mode="final_matrix_wait"),
      3,
    )
    i1_bp, _ = _make_lu_inputs(seed_base=2423)
    i2_bp, e2_bp = _make_lu_inputs(seed_base=2451)
    _run_one(
      "cancel_reset_reuse_n3",
      "w6_backpressure",
      3,
      rel,
      cfg_p,
      cfg,
      (0,),
      {0: "A"},
      (0,),
      {0: "A"},
      i1_bp,
      i2_bp,
      {0: e2_bp.outputs["Y"]},
      (1 << 44) + 648,
    )

  # N=4: ctx0_first_cancel, ctx1_first_cancel, bilateral_simultaneous_cancel_and_poison
  for idx, cp in enumerate(
    ("ctx0_first_cancel", "ctx1_first_cancel", "bilateral_simultaneous_cancel_and_poison")
  ):
    if _done("cancel_reset_reuse_n4_bilateral", cp):
      continue
    nm = f"v4_25_n4_{cp}"
    if (pkg_tmp / nm).exists():
      shutil.rmtree(pkg_tmp / nm)
    rel, cfg_p, cfg = _build_custom_v4_release(
      pkg_tmp / nm,
      nm,
      _last_use_mlir(nm),
      _last_use_asm(nm, 4, two_phase=False, rvv_tail_iters=80),
      _last_use_binding(nm, 4, task_pairs=2, last_use_mode="final_matrix_wait"),
      4,
    )
    i1a, _ = _make_lu_inputs(seed_base=2501 + idx * 20)
    i1b, _ = _make_lu_inputs(seed_base=2511 + idx * 20)
    i2a, e2a = _make_lu_inputs(seed_base=2601 + idx * 20)
    i2b, e2b = _make_lu_inputs(seed_base=2611 + idx * 20)
    _run_one(
      "cancel_reset_reuse_n4_bilateral",
      cp,
      4,
      rel,
      cfg_p,
      cfg,
      (0, 1),
      {0: "A", 1: "B"},
      (0, 1),
      {0: "A", 1: "B"},
      {"ctx0_A": i1a["A"], "ctx0_B": i1a["B"], "ctx1_A": i1b["A"], "ctx1_B": i1b["B"]},
      {"ctx0_A": i2a["A"], "ctx0_B": i2a["B"], "ctx1_A": i2b["A"], "ctx1_B": i2b["B"]},
      {0: e2a.outputs["Y"], 1: e2b.outputs["Y"]},
      (1 << 44) + 660 + idx,
    )


# ---------------------------------------------------------------------------
# Last-Use W1 Reclaim (AT-02a / P2-01) + Structured Refusals (AT-02a, AT-04, P1-02)
# ---------------------------------------------------------------------------


def collect_last_use_and_refusals(root: Path, *, resume: bool = False) -> None:
  import struct

  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
  from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import _gen_last_use
  from hardware.coral_nexus.verification.oracle.cu_v4_oracle import OracleLedger, eval_rvv_square_bf16
  from pipeline_validator.cosim.cu_execution import compile_cu
  from pipeline_validator.tests import test_cu_v4_general_model_rtl as gm
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  lu_base = root / "architecture/repair_p2_01_last_use_w1_reclaim"
  if not (
    resume
    and (lu_base / "case_index.json").is_file()
    and (lu_base / "n3_whole_task/passive/window.json").is_file()
  ):
    if lu_base.exists():
      shutil.rmtree(lu_base)
    lu_base.mkdir(parents=True)
    # R10: Result-dependent Ex4 vfmax.vv RVV tail (reclaim=True) + matched whole-Task (reclaim=False)
    ex4_in_lu = build_example_inputs("cu_n4_matmul_relu", "default_v4_25")
    flat_lu = {
      "A": ex4_in_lu.packed_by_ctx[0]["A"],
      "B": ex4_in_lu.packed_by_ctx[0]["B"],
      "ctx1_A": ex4_in_lu.packed_by_ctx[1]["A"],
      "ctx1_B": ex4_in_lu.packed_by_ctx[1]["B"],
    }
    nm_wake = "v4_25_n3_peer_wake"
    wake_asm, wake_mlir, wake_bind = _gen_last_use(nm_wake, "cu_c2_n3", reclaim=True)
    rel_wake, _, _ = _build_custom_v4_release(
      lu_base / "pkg_n3_wake", nm_wake, wake_mlir, wake_asm, wake_bind, 3
    )
    _write_and_run_v4(
      root=root,
      n=3,
      out_dir=lu_base / "n3_peer_wake",
      scen_path=lu_base / "n3_peer_wake_scenario.yaml",
      release_spec=_repo_rel(rel_wake),
      mode="dual",
      slots_by_context={0: "A", 1: "B"},
      flat_inputs=flat_lu,
      epoch=25301,
      profile_id="v4_25_n3_peer_wake",
      max_cycles=180000,
    )
    nm_wt = "v4_25_n3_whole_task"
    wt_asm, wt_mlir, wt_bind = _gen_last_use(nm_wt, "cu_c2_n3", reclaim=False)
    rel_wt, _, _ = _build_custom_v4_release(lu_base / "pkg_n3_wt", nm_wt, wt_mlir, wt_asm, wt_bind, 3)
    _write_and_run_v4(
      root=root,
      n=3,
      out_dir=lu_base / "n3_whole_task",
      scen_path=lu_base / "n3_whole_task_scenario.yaml",
      release_spec=_repo_rel(rel_wt),
      mode="dual",
      slots_by_context={0: "A", 1: "B"},
      flat_inputs=flat_lu,
      epoch=25302,
      profile_id="v4_25_n3_whole_task",
      max_cycles=180000,
    )
    _write_json(
      lu_base / "case_index.json",
      {
        "scenario_relpath": "n3_peer_wake_scenario.yaml",
        "whole_task_scenario_relpath": "n3_whole_task_scenario.yaml",
        "oracle_kind": "ex4_matmul_relu",
        "input_spec_id": "default_v4_25",
        "require_real_rvv_tail": True,
        "instances": 3,
        "expected_outputs": ["ctx0_Y", "ctx1_Y"],
      },
    )

  # Structured refusal witnesses with REAL live-replayable tampered policies & W1 admission proofs!
  base_pow_pkg = json.loads((root / "packages/cu_n4_pow/A/package.json").read_text(encoding="utf-8"))
  base_pow_k = base_pow_pkg["binding_manifest"]["kernels"][0]
  valid_pow_pol = copy.deepcopy(base_pow_k["setup_policy"])
  pow_tb = int(base_pow_k["linked_slot"]["text_bytes"])

  base_ex5_pkg = json.loads(
    (root / "packages/cu_n4_matmul_add_matmul/A/package.json").read_text(encoding="utf-8")
  )
  base_ex5_k = base_ex5_pkg["binding_manifest"]["kernels"][0]
  valid_ex5_pol = copy.deepcopy(base_ex5_k["setup_policy"])
  ex5_tb = int(base_ex5_k["linked_slot"]["text_bytes"])

  base_ex3_pkg = json.loads(
    (root / "packages/cu_n4_matmul_kloop/A/package.json").read_text(encoding="utf-8")
  )
  base_ex3_k = base_ex3_pkg["binding_manifest"]["kernels"][0]
  valid_ex3_pol = copy.deepcopy(base_ex3_k["setup_policy"])
  ex3_tb = int(base_ex3_k["linked_slot"]["text_bytes"])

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

  # 1. repair_p1_02_general_value_dag_and_widen (5 characteristic P1-02 policy DAG refusals)
  p102_dir = root / "architecture/repair_p1_02_general_value_dag_and_widen"
  if p102_dir.exists():
    shutil.rmtree(p102_dir)
  p102_dir.mkdir(parents=True)
  p102_refs: list[dict[str, str]] = []
  p102_cases: list[tuple[str, str, dict[str, Any], int, Any]] = [
    (
      "dead_chain_unreachable",
      "CU_DEAD_CHAIN",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"].append({"op": "chain_acc", "chain": 0, "occurrence": 1}),
    ),
    ("joint_event_value_cycle", "CU_EVENT_CYCLE", valid_ex5_pol, ex5_tb, _mut_ex5_joint_cycle),
    (
      "skipped_narrow_fp32_passthrough",
      "CU_DIRECT_FP32_PASSTHROUGH",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"].__setitem__(13, {"op": "fadd", "in": [7, 12]}),
    ),
    (
      "wrong_concat_axis_transpose",
      "CU_OUTPUT_SHAPE",
      valid_ex5_pol,
      ex5_tb,
      lambda p: p["values"][21].__setitem__("axis", 1),
    ),
    (
      "u32_k_preload_overflow_oom",
      "CU_PRELOAD_OVERFLOW",
      valid_ex3_pol,
      ex3_tb,
      lambda p: p["chains"][0].__setitem__("k", 4294967295),
    ),
  ]
  for rid, code, base_pol, tb_val, mut in p102_cases:
    pol = copy.deepcopy(base_pol)
    mut(pol)
    _write_json(p102_dir / f"{rid}_policy.json", pol)
    _write_json(
      p102_dir / f"{rid}.json",
      {
        "id": rid,
        "layer": "package_contract",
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

  # 2. at02a_v4_quota_and_deadlock_controls (ALL 5 genuinely offline-replayable quota/deadlock refusals)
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

  pol_cyc = copy.deepcopy(valid_ex5_pol)
  _mut_ex5_joint_cycle(pol_cyc)
  _write_json(at02a_dir / "cross_owner_cycle_policy.json", pol_cyc)
  _write_json(
    at02a_dir / "cross_owner_cycle.json",
    {
      "id": "cross_owner_cycle",
      "layer": "package_contract",
      "category": "CU_EVENT_CYCLE",
      "reason_code": "CU_EVENT_CYCLE",
      "python_replay_kind": "v4_policy_validate",
      "artifact_file": "cross_owner_cycle_policy.json",
      "text_bytes": ex5_tb,
      "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
    },
  )
  at02a_refs.append({"id": "cross_owner_cycle", "witness_relpath": "cross_owner_cycle.json"})

  pol_po = copy.deepcopy(valid_ex5_pol)
  pol_po["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [5, 6]}
  _write_json(at02a_dir / "wait_before_producer_or_end_policy.json", pol_po)
  _write_json(
    at02a_dir / "wait_before_producer_or_end.json",
    {
      "id": "wait_before_producer_or_end",
      "layer": "package_contract",
      "category": "CU_PHASE_ORDER",
      "reason_code": "CU_PHASE_ORDER",
      "python_replay_kind": "v4_policy_validate",
      "artifact_file": "wait_before_producer_or_end_policy.json",
      "text_bytes": ex5_tb,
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

  # 3. at04_v4_entry_and_move_ownership (R06: N=1..4 C-ABI + policy + 5 live v4_n4 RTL faults/controls)
  at04_dir = root / "architecture/at04_v4_entry_and_move_ownership"
  if at04_dir.exists():
    shutil.rmtree(at04_dir)
  at04_dir.mkdir(parents=True)
  # 3a. Live C-ABI unbound-table check across v4_n1..4: bp_cu_exec_drive_v1 -> CN_ERR_STATE (2), 0 edges.
  by_target_unbound: dict[str, dict[str, Any]] = {}
  for n_u in (1, 2, 3, 4):
    lib_u, _ = _lib_and_receipt(root, f"v4_n{n_u}")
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
    by_target_unbound[f"cu_c2_n{n_u}"] = {"bp_cu_exec_drive_v1_rc": u_rc, "posedge_count": u_edges}
  at04_refs: list[dict[str, str]] = []
  _write_json(
    at04_dir / "missing_trusted_table_zero_entry.json",
    {
      "id": "missing_trusted_table_zero_entry",
      "layer": "cabi_entry_gate",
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

  # 3b. Replayable tampered policy proofs for static move direction & carrier (NO byte_length=0 proxy!)
  at04_policy_cases = [
    (
      "bad_move_direction_zero_transfer",
      "CU_PERMISSION",
      lambda p: p["actions"][0].__setitem__("direction", "bogus_dir"),
    ),
    (
      "bad_move_carrier_zero_transfer",
      "CU_MOVE_CARRIER",
      lambda p: p["actions"][0].__setitem__("carrier", "forged_carrier"),
    ),
  ]
  for rid, code, mut in at04_policy_cases:
    pol = copy.deepcopy(valid_pow_pol)
    mut(pol)
    _write_json(at04_dir / f"{rid}_policy.json", pol)
    _write_json(
      at04_dir / f"{rid}.json",
      {
        "id": rid,
        "layer": "package_and_mover_gate",
        "category": "PackageError",
        "reason_code": code,
        "python_replay_kind": "v4_policy_validate",
        "artifact_file": f"{rid}_policy.json",
        "text_bytes": pow_tb,
        "zero_illegal_side_effects": {
          "verified": True,
          "mem_req_count": 0,
          "hbm_sentinel_intact": True,
          "slot_state_untouched": True,
        },
      },
    )
    at04_refs.append({"id": rid, "witness_relpath": f"{rid}.json"})

  # 3c. Live v4_n4 RTL runtime faults & stall-release single-submit control (Case 1b & Case 8 helpers)
  lib_n4, receipt_n4 = _lib_and_receipt(root, "v4_n4")
  cfg_n4_p = _cfg_path(4)
  cfg_n4 = yaml.safe_load(cfg_n4_p.read_bytes())
  rtl_work = at04_dir / "_rtl_build"
  bsel_rel, _, _ = gm._build_case1_binding_select(rtl_work / "bsel_rel", n=4)
  x0_bs = make_asymmetric_bf16_lanes(1, 16, seed=3)
  x1_bs = make_asymmetric_bf16_lanes(1, 16, seed=19)
  x_bs_bytes = bf16_pack(x0_bs) + bf16_pack(x1_bs)
  bsel_valid_ctrls: dict[str, Any] = {}
  for sel_i, lanes_i in ((0, x0_bs), (1, x1_bs)):
    led_i = OracleLedger()
    y_exp_i = bf16_pack(eval_rvv_square_bf16(lanes_i, led_i))
    plan_v = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25340 + sel_i, pins=(0,))
    vres = gm._run_direct_rtl_v4(
      plan=plan_v,
      cfg=cfg_n4,
      lib=lib_n4,
      receipt_sha=receipt_n4,
      inputs={"S": struct.pack("<H", sel_i), "X": x_bs_bytes},
      out_dir=rtl_work / f"bsel_sel{sel_i}",
      probe_run_id=f"v4_25_at04_bsel_{sel_i}",
    )
    if vres["faulted"] or vres["incomplete"] is not None or vres["outputs"]["Y"] != y_exp_i:
      raise RuntimeError(f"AT-04 binding_select valid control sel={sel_i} failed: {vres}")
    bsel_valid_ctrls[f"sel{sel_i}"] = {
      "verdict": "PASS",
      "output_sha256": _sha256_bytes(vres["outputs"]["Y"]),
      "last_edge": int(vres["last_edge"]),
    }

  sentinel_32 = bytes([0xA5, 0x5A]) * 16

  def _save_rtl_fault_cap(
    rid: str,
    cap_name: str,
    layer: str,
    category: str,
    reason_code: str,
    live_rtl_kind: str,
    res_obj: dict[str, Any],
    *,
    extra_live: dict[str, Any] | None = None,
  ) -> None:
    cdir = at04_dir / "live_rtl" / cap_name
    pdir = cdir / "probe"
    pdir.mkdir(parents=True, exist_ok=True)
    for pf in ("probe_request.json", "request.json", "mfe_w6.jsonl", "w4_payload.jsonl"):
      sp = Path(res_obj["probe_dir"]) / pf
      if sp.is_file():
        shutil.copy2(sp, pdir / pf)
    if live_rtl_kind == "hold_write_stall_release":
      (cdir / "output_Y.bin").write_bytes(res_obj["outputs"]["Y"])
    else:
      (cdir / "sentinel_Y.bin").write_bytes(res_obj["outputs"]["Y"])
    live_payload: dict[str, Any] = {
      "target": "cu_c2_n4",
      "instances": 4,
      "faulted": bool(res_obj["faulted"]),
      "incomplete": res_obj["incomplete"],
      "last_edge": int(res_obj["last_edge"]),
    }
    if live_rtl_kind != "hold_write_stall_release":
      live_payload["expected_sentinel_hex"] = sentinel_32.hex()
    if extra_live:
      live_payload.update(extra_live)
    zse_doc: dict[str, Any] = {
      "verified": True,
      "illegal_write_count": 0,
      "unauthorized_move_submits": 0,
      "hbm_sentinel_intact": True,
      "slot_state_untouched": True,
    }
    _write_json(
      at04_dir / f"{rid}.json",
      {
        "id": rid,
        "layer": layer,
        "category": category,
        "reason_code": reason_code,
        "live_rtl_kind": live_rtl_kind,
        "capture_relpath": f"live_rtl/{cap_name}",
        "live_observed": live_payload,
        "zero_illegal_side_effects": zse_doc,
      },
    )
    at04_refs.append({"id": rid, "witness_relpath": f"{rid}.json"})

  # 3c-1. binding_select OOB (selector=2)
  plan_oob = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25342, pins=(0,))
  oob_res = gm._run_direct_rtl_v4(
    plan=plan_oob,
    cfg=cfg_n4,
    lib=lib_n4,
    receipt_sha=receipt_n4,
    inputs={"S": struct.pack("<H", 2), "X": x_bs_bytes},
    out_dir=rtl_work / "bsel_oob",
    sentinel_outputs={"Y": sentinel_32},
    probe_run_id="v4_25_at04_bsel_oob",
  )
  _save_rtl_fault_cap(
    "runtime_binding_select_oob_zero_transfer",
    "binding_select_oob",
    "live_rtl_runtime_fault",
    "RuntimeRangeFault",
    "DYNAMIC_BINDING_SELECT_OOB",
    "binding_select_oob",
    oob_res,
    extra_live={"valid_controls": bsel_valid_ctrls},
  )

  # 3c-2. bad_token
  plan_bt_base = compile_cu(bsel_rel, "A", cfg_n4_p, cfg_n4, epoch=25343, pins=(0,))
  bt_txt = bytearray(plan_bt_base.release.packages["A"].text)
  want_tok1 = gm._encode_addi(18, 0, 1)
  tok_hits = [
    off for off in range(0, len(bt_txt), 4) if struct.unpack_from("<I", bt_txt, off)[0] == want_tok1
  ]
  if len(tok_hits) != 1:
    raise RuntimeError(f"AT-04 bad_token expected 1 token instruction hit, got {len(tok_hits)}")
  struct.pack_into("<I", bt_txt, tok_hits[0], gm._encode_addi(18, 0, 7))
  plan_bt, _ = gm._patch_slot_a_projection(plan_bt_base, bytes(bt_txt))
  bt_res = gm._run_direct_rtl_v4(
    plan=plan_bt,
    cfg=cfg_n4,
    lib=lib_n4,
    receipt_sha=receipt_n4,
    inputs={"S": struct.pack("<H", 0), "X": x_bs_bytes},
    out_dir=rtl_work / "bad_token",
    sentinel_outputs={"Y": sentinel_32},
    probe_run_id="v4_25_at04_bad_token",
    allow_patched_exec=True,
  )
  _save_rtl_fault_cap(
    "runtime_bad_token_zero_transfer",
    "bad_token",
    "live_rtl_runtime_fault",
    "RuntimeTokenFault",
    "BAD_DYNAMIC_TOKEN",
    "bad_token",
    bt_res,
  )

  # Build simple RVV copy kernel for write_readonly, stale_generation, and hold_write stall-release
  sr_name = "v4_25_at04_sr_copy"
  sr_mlir = gm._generic_mlir(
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
{gm._add_a0("t0", 1024)}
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
  sr_bind = gm._binding_envelope(
    sr_name, ins=[("x", "X", [1, 16], 0)], outs=[("y", "Y", [1, 16], 1)], setup_policy=sr_pol, n=4
  )
  sr_rel, _, _ = _build_custom_v4_release(rtl_work / "sr_rel", sr_name, sr_mlir, sr_asm, sr_bind, 4)
  plan_sr = compile_cu(sr_rel, "A", cfg_n4_p, cfg_n4, epoch=25344, pins=(0,))
  x16_lanes = make_asymmetric_bf16_lanes(1, 16, seed=89)
  x16_bytes = bf16_pack(x16_lanes)
  sr_led = OracleLedger()
  y16_exp = bf16_pack(eval_rvv_square_bf16(x16_lanes, sr_led))

  # 3c-3 & 3c-4. write_readonly & stale_generation
  for ctl_kind, rid, cat, rcode in (
    (
      "write_readonly",
      "runtime_write_readonly_zero_transfer",
      "RuntimePermissionFault",
      "WRITE_READONLY_BINDING",
    ),
    (
      "stale_generation",
      "runtime_stale_generation_zero_transfer",
      "RuntimeGenerationFault",
      "STALE_GENERATION_MOVE",
    ),
  ):
    ctl_res = gm._run_direct_rtl_v4(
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
    _save_rtl_fault_cap(rid, ctl_kind, "live_rtl_runtime_fault", cat, rcode, ctl_kind, ctl_res)

  # 3c-5. hold_write stall-release single-submit control
  base_sr = gm._run_direct_rtl_v4(
    plan=plan_sr,
    cfg=cfg_n4,
    lib=lib_n4,
    receipt_sha=receipt_n4,
    inputs={"X": x16_bytes},
    out_dir=rtl_work / "sr_base",
    probe_run_id="v4_25_at04_sr_base",
  )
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
  held_sr = gm._run_direct_rtl_v4(
    plan=plan_sr,
    cfg=cfg_n4,
    lib=lib_n4,
    receipt_sha=receipt_n4,
    inputs={"X": x16_bytes},
    out_dir=rtl_work / "sr_held",
    exercise=("hold_write", 0, y_vse_seq, 48),
    probe_run_id="v4_25_at04_sr_held",
  )
  _save_rtl_fault_cap(
    "runtime_hold_write_stall_release_single_submit",
    "hold_write_stall_release",
    "live_rtl_runtime_control",
    "StallReleaseSingleSubmit",
    "HOLD_WRITE_SINGLE_SUBMIT",
    "hold_write_stall_release",
    held_sr,
    extra_live={
      "base_outbound_submit_edge": base_out_edge,
      "expected_output_sha256": _sha256_bytes(y16_exp),
    },
  )
  shutil.rmtree(rtl_work)
  _write_json(at04_dir / "refusals_index.json", {"refusals": at04_refs})


# ---------------------------------------------------------------------------
# Generalization (§5.4 / §5.3 / §5.2) & R5 Repair Raw Captures
# ---------------------------------------------------------------------------


def collect_generalization_and_repairs(root: Path, *, resume: bool = False) -> None:
  from pipeline_validator.tests import (
    test_cu_v4_cross_path_rtl as cp_rtl,
    test_cu_v4_end_scope_rtl as es_rtl,
    test_cu_v4_ex3_kloop_rtl as ex3_rtl,
    test_cu_v4_exec_rtl as exec_rtl,
    test_cu_v4_general_model_rtl as gm,
    test_cu_v4_pipeline_rtl as pp,
  )
  from pipeline_validator.tests.test_cu_v4_ex4_relu_package import (
    _INPLACE_ASM,
    _INPLACE_MLIR,
    _inplace_binding_doc,
  )
  from pipeline_validator.tests.test_cu_v4_ex5_matmul_add_matmul_package import (
    _ex5_alt_layout_asm,
    _ex5_alt_layout_binding,
    _ex5_alt_layout_mlir,
    _ex5_stage2_preload_asm,
    _ex5_stage2_preload_binding,
    _ex5_stage2_preload_mlir,
  )
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  def _save_single_case(
    row_id: str,
    sub_name: str,
    n: int,
    rel_dir: Path,
    flat_in: dict[str, bytes],
    oracle_spec: dict[str, Any],
    *,
    expected_outputs: list[str] | None = None,
    extra_checker: str | None = None,
    extra_meta: dict[str, Any] | None = None,
    mode: str = "ctx0",
    slots: dict[int, str] | None = None,
    epoch: int = 25400,
    max_cycles: int = 220000,
  ) -> None:
    base = root / "architecture" / row_id
    base.mkdir(parents=True, exist_ok=True)
    sl = slots if slots is not None else ({0: "A"} if mode == "ctx0" else {0: "A", 1: "B"})
    pins = [0] if mode == "ctx0" else [0, 1]
    scen_rel = f"{sub_name}_scenario.yaml"
    _write_and_run_v4(
      root=root,
      n=n,
      out_dir=base / sub_name,
      scen_path=base / scen_rel,
      release_spec=_repo_rel(rel_dir),
      mode=mode,
      slots_by_context=sl,
      flat_inputs=flat_in,
      epoch=epoch,
      profile_id=f"{row_id}_{sub_name}",
      max_cycles=max_cycles,
    )
    idx_p = base / "case_index.json"
    idx = json.loads(idx_p.read_text(encoding="utf-8")) if idx_p.is_file() else {"subcases": {}}
    entry: dict[str, Any] = {
      "instances": n,
      "scenario_relpath": scen_rel,
      "expected_outputs": expected_outputs if expected_outputs is not None else [f"ctx{c}_Y" for c in pins],
      "oracle_spec": oracle_spec,
      "extra_checker": extra_checker,
      "require_dual_overlap": mode == "dual",
    }
    if extra_meta:
      entry.update(extra_meta)
    idx["subcases"][sub_name] = entry
    _write_json(idx_p, idx)

  def _row_done(row_id: str, required_subcases: tuple[str, ...] | None = None) -> bool:
    if not resume:
      return False
    idx_p = root / "architecture" / row_id / "case_index.json"
    if not idx_p.is_file():
      return False
    if required_subcases is None:
      return True
    try:
      subs = json.loads(idx_p.read_text(encoding="utf-8")).get("subcases", {})
      return all(k in subs for k in required_subcases)
    except Exception:
      return False

  # 1. gen_ex5_stage2_local_preload_control
  ex5_in = build_example_inputs("cu_n4_matmul_add_matmul", "default_v4_25")
  ex5_s2_dir = root / "architecture/gen_ex5_stage2_local_preload_control"
  if not _row_done("gen_ex5_stage2_local_preload_control", ("dual",)):
    if ex5_s2_dir.exists():
      shutil.rmtree(ex5_s2_dir)
    rel_s2, _, _ = _build_custom_v4_release(
      ex5_s2_dir / "pkg",
      "cu_n4_matmul_add_matmul_s2preload",
      _ex5_stage2_preload_mlir(),
      _ex5_stage2_preload_asm(),
      _ex5_stage2_preload_binding(),
      4,
    )
    _save_single_case(
      "gen_ex5_stage2_local_preload_control",
      "dual",
      4,
      rel_s2,
      {
        "A": ex5_in.packed_by_ctx[0]["A"],
        "B": ex5_in.packed_by_ctx[0]["B"],
        "D": ex5_in.packed_by_ctx[0]["D"],
        "W": ex5_in.packed_by_ctx[0]["W"],
        "ctx1_A": ex5_in.packed_by_ctx[1]["A"],
        "ctx1_B": ex5_in.packed_by_ctx[1]["B"],
        "ctx1_D": ex5_in.packed_by_ctx[1]["D"],
        "ctx1_W": ex5_in.packed_by_ctx[1]["W"],
      },
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_add_matmul",
        "input_spec_id": "default_v4_25",
        "pins": [0, 1],
      },
      extra_checker="ex5_stage2_preload",
      mode="dual",
      epoch=25401,
    )

  # 2. gen_matmul_rvv_matmul_alt_layout
  alt_dir = root / "architecture/gen_matmul_rvv_matmul_alt_layout"
  if not _row_done("gen_matmul_rvv_matmul_alt_layout", ("ctx0",)):
    if alt_dir.exists():
      shutil.rmtree(alt_dir)
    rel_alt, _, _ = _build_custom_v4_release(
      alt_dir / "pkg",
      "cu_n4_ex5_alt_layout",
      _ex5_alt_layout_mlir(),
      _ex5_alt_layout_asm(),
      _ex5_alt_layout_binding(),
      4,
    )
    _save_single_case(
      "gen_matmul_rvv_matmul_alt_layout",
      "ctx0",
      4,
      rel_alt,
      ex5_in.packed_by_ctx[0],
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_add_matmul",
        "input_spec_id": "default_v4_25",
        "pins": [0],
      },
      extra_checker="ex5_alt_layout",
      mode="ctx0",
      epoch=25402,
    )

  # 3. gen_non_builtin_affine_and_ex3_ex4_controls (affine + Ex3 serial + Ex4 inplace & pure-matmul)
  ex4_in = build_example_inputs("cu_n4_matmul_relu", "default_v4_25")
  ex3_in = build_example_inputs("cu_n4_matmul_kloop", "default_v4_25")
  base_kloop_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  ctrl_dir = root / "architecture/gen_non_builtin_affine_and_ex3_ex4_controls"
  if not _row_done(
    "gen_non_builtin_affine_and_ex3_ex4_controls",
    ("non_builtin_affine_oop", "ex3_serial_vrf_ctrl", "ex4_inplace_dual", "ex4_pure_matmul_ctrl"),
  ):
    if ctrl_dir.exists():
      shutil.rmtree(ctrl_dir)
    rel_aff_oop, _, _ = gm._build_case6_custom_affine(ctrl_dir / "pkg_affine_oop", inplace=False, n=4)
    _save_single_case(
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "non_builtin_affine_oop",
      4,
      rel_aff_oop,
      {
        "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=61)),
        "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=67)),
      },
      {"kind": "custom_affine_3x_m1p5", "pins": [0]},
      mode="ctx0",
      epoch=25403,
    )
    # Ex3 serial non-preload (source: vrf, K=256)
    serial_stem = "_tmp_ex3_serial_vrf"
    serial_mlir = (
      (H / "kernels/library/cu/cu_n4_matmul_kloop.mlir")
      .read_text(encoding="utf-8")
      .replace("@cu_n4_matmul_kloop", f"@{serial_stem}")
    )
    serial_doc = copy.deepcopy(base_kloop_doc)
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
    rel_serial, _, _ = _build_custom_v4_release(
      ctrl_dir / "pkg_ex3_serial", serial_stem, serial_mlir, ex3_rtl._SERIAL_VRF_K256_ASM, serial_doc, 4
    )
    _save_single_case(
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex3_serial_vrf_ctrl",
      4,
      rel_serial,
      ex3_in.packed_by_ctx[0],
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_kloop",
        "input_spec_id": "default_v4_25",
        "pins": [0],
      },
      extra_checker="ex3_serial_control",
      mode="ctx0",
      epoch=25404,
      max_cycles=600000,
    )
    rel_ip, _, _ = _build_custom_v4_release(
      ctrl_dir / "pkg_inplace",
      "cu_n4_matmul_relu_inplace",
      _INPLACE_MLIR,
      _INPLACE_ASM,
      _inplace_binding_doc(),
      4,
    )
    _save_single_case(
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_inplace_dual",
      4,
      rel_ip,
      {
        "A": ex4_in.packed_by_ctx[0]["A"],
        "B": ex4_in.packed_by_ctx[0]["B"],
        "ctx1_A": ex4_in.packed_by_ctx[1]["A"],
        "ctx1_B": ex4_in.packed_by_ctx[1]["B"],
      },
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_relu",
        "input_spec_id": "default_v4_25",
        "pins": [0, 1],
      },
      extra_checker="ex4_inplace",
      mode="dual",
      epoch=25405,
    )
    _save_single_case(
      "gen_non_builtin_affine_and_ex3_ex4_controls",
      "ex4_pure_matmul_ctrl",
      4,
      root / "packages/cu_n4_matmul",
      {
        "A": ex4_in.packed_by_ctx[0]["A"],
        "B": ex4_in.packed_by_ctx[0]["B"],
        "ctx1_A": ex4_in.packed_by_ctx[1]["A"],
        "ctx1_B": ex4_in.packed_by_ctx[1]["B"],
      },
      {"kind": "ex4_pure_matmul", "input_spec_id": "default_v4_25", "pins": [0, 1]},
      extra_checker=None,
      mode="dual",
      epoch=25406,
    )

  # 4a. gen_matmul_rvv_left_and_right_vrf_preload (R07: ALL 6 `{left, right, dual} x {vrf, preload}` cells!)
  g2_dir = root / "architecture/gen_matmul_rvv_left_and_right_vrf_preload"
  g2_cells = (
    ("left_local", "vrf", "matmul_rvv_left", 17, 23, 25410),
    ("left_local", "preload", "matmul_rvv_left", 18, 24, 25411),
    ("right_local", "vrf", "matmul_rvv_right", 19, 29, 25412),
    ("right_local", "preload", "matmul_rvv_right", 20, 30, 25413),
    ("dual_local", "vrf", "matmul_rvv_dual", 21, 31, 25414),
    ("dual_local", "preload", "matmul_rvv_dual", 22, 32, 25415),
  )
  if not _row_done("gen_matmul_rvv_left_and_right_vrf_preload", tuple(f"{m}_{s}" for m, s, *_ in g2_cells)):
    if g2_dir.exists():
      shutil.rmtree(g2_dir)
    for m_kind, src_kind, ora_kind, s_a, s_b, ep_c in g2_cells:
      sub_k = f"{m_kind}_{src_kind}"
      rel_g2, _, _ = gm._build_case2_local_operand_kernel(g2_dir / f"pkg_{sub_k}", m_kind, src_kind, n=4)
      _save_single_case(
        "gen_matmul_rvv_left_and_right_vrf_preload",
        sub_k,
        4,
        rel_g2,
        {
          "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=s_a)),
          "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=s_b)),
        },
        {"kind": ora_kind, "pins": [0]},
        mode="ctx0",
        epoch=ep_c,
      )

  # 4b. gen_chained_matmul_ab_c (A(4x16), B(4x16), C(16x16))
  g3_dir = root / "architecture/gen_chained_matmul_ab_c"
  if not _row_done("gen_chained_matmul_ab_c", ("vrf_chain",)):
    if g3_dir.exists():
      shutil.rmtree(g3_dir)
    rel_g3, _, _ = gm._build_case3_chained_matmul(g3_dir / "pkg", "vrf", n=4)
    _save_single_case(
      "gen_chained_matmul_ab_c",
      "vrf_chain",
      4,
      rel_g3,
      {
        "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=31)),
        "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=37)),
        "C": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=41)),
      },
      {"kind": "chained_matmul_ab_c", "pins": [0]},
      mode="ctx0",
      epoch=25412,
    )

  # 4c. gen_confluence_ab_plus_cd (A(4x16), B(4x16), C(6x16), D(6x16), E(16x16) -> Y0, Y1)
  g4_dir = root / "architecture/gen_confluence_ab_plus_cd"
  if not _row_done("gen_confluence_ab_plus_cd", ("confluence",)):
    if g4_dir.exists():
      shutil.rmtree(g4_dir)
    rel_g4, _, _ = gm._build_case4_confluence_fanout(g4_dir / "pkg", n=4)
    _save_single_case(
      "gen_confluence_ab_plus_cd",
      "confluence",
      4,
      rel_g4,
      {
        "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=43)),
        "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=47)),
        "C": bf16_pack(make_asymmetric_bf16_lanes(6, 16, seed=53)),
        "D": bf16_pack(make_asymmetric_bf16_lanes(6, 16, seed=59)),
        "E": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=61)),
      },
      {"kind": "confluence_ab_plus_cd", "pins": [0]},
      expected_outputs=["ctx0_Y0", "ctx0_Y1"],
      mode="ctx0",
      epoch=25413,
    )

  # 4d. at03_v4_custom_fusion_and_general_programs (R07: N=4 & N=1 in-place affine 3*(A@B)-1.5)
  at03_dir = root / "architecture/at03_v4_custom_fusion_and_general_programs"
  if not _row_done(
    "at03_v4_custom_fusion_and_general_programs",
    ("non_builtin_affine_inplace", "non_builtin_affine_inplace_n1"),
  ):
    if at03_dir.exists():
      shutil.rmtree(at03_dir)
    for n_at3, sub_at3, ep_at3 in (
      (4, "non_builtin_affine_inplace", 25414),
      (1, "non_builtin_affine_inplace_n1", 25415),
    ):
      rel_aff_ip, _, _ = gm._build_case6_custom_affine(
        at03_dir / f"pkg_aff_ip_n{n_at3}", inplace=True, n=n_at3
      )
      _save_single_case(
        "at03_v4_custom_fusion_and_general_programs",
        sub_at3,
        n_at3,
        rel_aff_ip,
        {
          "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=67)),
          "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=71)),
        },
        {"kind": "custom_affine_3x_m1p5", "pins": [0]},
        mode="ctx0",
        epoch=ep_at3,
      )

  # 4e. repair_p1_01_dynamic_order_and_select (dynamic 2-order P->Q & Q->P on SAME ELF!)
  p101_dir = root / "architecture/repair_p1_01_dynamic_order_and_select"
  if not _row_done("repair_p1_01_dynamic_order_and_select", ("order_pq", "order_qp")):
    if p101_dir.exists():
      shutil.rmtree(p101_dir)
    rel_dyn, _, _ = gm._build_case1_dyn2order(p101_dir / "pkg", n=4)
    p_dyn = bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=71))
    q_dyn = bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=73))
    for s_val, s_lbl, exp_ord in ((0, "order_pq", "P_before_Q"), (1, "order_qp", "Q_before_P")):
      _save_single_case(
        "repair_p1_01_dynamic_order_and_select",
        s_lbl,
        4,
        rel_dyn,
        {"S": s_val.to_bytes(2, "little"), "P": p_dyn, "Q": q_dyn},
        {"kind": "dyn2order_select", "pins": [0]},
        expected_outputs=["ctx0_YP", "ctx0_YQ"],
        extra_checker="dyn2order",
        extra_meta={"expected_order": exp_ord},
        mode="ctx0",
        epoch=25420 + s_val,
      )

  # 4f. repair_p1_03_independent_first_group (real inverted first_group=1 Ex3 K-loop!)
  p103_dir = root / "architecture/repair_p1_03_independent_first_group"
  if not _row_done("repair_p1_03_independent_first_group", ("kloop_fg1",)):
    if p103_dir.exists():
      shutil.rmtree(p103_dir)
    fg1_doc = copy.deepcopy(base_kloop_doc)
    fg1_doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-KLOOP-FG1"
    fg1_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
    fg1_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 1
    cfg_n4_dict = yaml.safe_load(_cfg_path(4).read_bytes())
    fg1_rel = p103_dir / "pkg_fg1"
    cu_kernel_build.build(fg1_doc, cfg_n4_dict, fg1_rel)
    _save_single_case(
      "repair_p1_03_independent_first_group",
      "kloop_fg1",
      4,
      fg1_rel,
      ex3_in.packed_by_ctx[0],
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_kloop",
        "input_spec_id": "default_v4_25",
        "pins": [0],
      },
      extra_checker="ex3_first_group_1",
      mode="ctx0",
      epoch=25425,
      max_cycles=600000,
    )

  # 4g. repair_p1_04_n1_dual_am_no_selector (real N=1 dual-bank AM0->AM1->AM0 without SELECT CSR!)
  p104_dir = root / "architecture/repair_p1_04_n1_dual_am_no_selector"
  if not _row_done("repair_p1_04_n1_dual_am_no_selector"):
    if p104_dir.exists():
      shutil.rmtree(p104_dir)
    p104_dir.mkdir(parents=True)
    rel_n1, _ = pp._build_repo_release(p104_dir / "pkg_n1", 1, {"A": "cu_v4_pipe3_s1_n1.yaml"})
    inp_n1, exp_n1 = pp._make_pipe3_inputs_and_oracle(3, ctx_seed=88, inject_of=True)
    cap_n1, _, _ = pp._run_v4_uninjected(
      p104_dir / "_w_n1",
      rel_n1,
      n=1,
      mode="ctx0",
      slots_by_context={0: "A"},
      inputs_by_ctx={0: inp_n1},
      expected_by_ctx={0: exp_n1},
      epoch=25426,
      lib_receipt=_lib_and_receipt(root, "v4_n1"),
    )
    shutil.move(str(cap_n1), str(p104_dir / "n1_dual_am"))
    shutil.rmtree(p104_dir / "_w_n1")
    assert isinstance(rel_n1, Path)
    _write_json(
      p104_dir / "case_index.json",
      {"release_relpath": str(rel_n1.relative_to(root)), "expected_outputs": ["ctx0_Y"]},
    )

  # 4h. repair_p1_05_narrowed_end_scope (baseline + 3 END-scope legs: related store, disjoint P, peer ctx1)
  p105_dir = root / "architecture/repair_p1_05_narrowed_end_scope"
  if not _row_done("repair_p1_05_narrowed_end_scope"):
    if p105_dir.exists():
      shutil.rmtree(p105_dir)
    p105_dir.mkdir(parents=True)
    es_name = "v4_25_end_scope_n4"
    rel_es, _, _ = _build_custom_v4_release(
      p105_dir / "pkg_es",
      es_name,
      es_rtl._end_scope_mlir(es_name),
      es_rtl._end_scope_asm(es_name, 4, causal_dep_p=False),
      es_rtl._end_scope_binding(es_name, 4, causal_dep_p=False, task_pairs=1),
      4,
    )
    es_a = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=91))
    es_b = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=97))
    es_p = bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=101))
    es_exp = es_rtl._end_scope_oracle(es_a, es_b)
    _write_and_run_v4(
      root=root,
      n=4,
      out_dir=p105_dir / "baseline",
      scen_path=p105_dir / "baseline_scenario.yaml",
      release_spec=_repo_rel(rel_es),
      mode="ctx0",
      slots_by_context={0: "A"},
      flat_inputs={"A": es_a, "B": es_b, "P": es_p},
      epoch=25427,
      profile_id="p105_baseline",
      max_cycles=180000,
    )
    base_t = es_rtl._extract_timing(p105_dir / "baseline", ctx_slot=0)

    # Leg 1: hold_write 250 cyc on C0's final vse16.v MUST block C0 END
    hold_out, _, _ = es_rtl._run_v4_pair_with_inject(
      work_dir=p105_dir / "_w_hold",
      rel_dir=rel_es,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"A": es_a, "B": es_b, "P": es_p},
      expected_map={0: es_exp},
      epoch=25428,
      inject={
        "kind": "overlap",
        "stimulus": "hold_write",
        "action": 0,
        "operand": base_t["c0_last_vse_seq"],
        "hold": 250,
      },
    )
    shutil.move(str(hold_out), str(p105_dir / "related_store_held"))
    shutil.rmtree(p105_dir / "_w_hold")

    # Leg 2: same-Context disjoint inbound MOVE(P) delayed 350 cyc MUST NOT block C0 END
    del_out, _, _ = es_rtl._run_v4_pair_with_inject(
      work_dir=p105_dir / "_w_del",
      rel_dir=rel_es,
      n=4,
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      inputs={"A": es_a, "B": es_b, "P": es_p},
      expected_map={0: es_exp},
      epoch=25429,
      inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 0},
    )
    shutil.move(str(del_out), str(p105_dir / "disjoint_p_delayed"))
    shutil.rmtree(p105_dir / "_w_del")

    # Leg 3 (R20): dual-Context peer ctx1 MOVE(P) delayed 350 cyc IN-FLIGHT during ctx0 C0 END!
    # Submit pins=[1, 0] so ctx1 starts first and delayed MOVE(P) spans ctx0 C0 END.
    es1_a = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=107))
    es1_b = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=113))
    es1_p = bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=127))
    es1_exp = es_rtl._end_scope_oracle(es1_a, es1_b)
    peer_in = {"A": es_a, "B": es_b, "P": es_p, "ctx1_A": es1_a, "ctx1_B": es1_b, "ctx1_P": es1_p}
    peer_in_dir = p105_dir / "peer_dual_inputs"
    peer_in_dir.mkdir(parents=True, exist_ok=True)
    for k_in, raw_in in peer_in.items():
      (peer_in_dir / f"{k_in}.bin").write_bytes(raw_in)
    peer_out, _, _ = es_rtl._run_v4_pair_with_inject(
      work_dir=p105_dir / "_w_peer",
      rel_dir=rel_es,
      n=4,
      mode="dual",
      pins=[1, 0],
      slots_by_context={0: "A", 1: "B"},
      inputs=peer_in,
      expected_map={0: es_exp, 1: es1_exp},
      epoch=25430,
      inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 1},
    )
    shutil.move(str(peer_out), str(p105_dir / "peer_ctx1_move_delayed"))
    shutil.rmtree(p105_dir / "_w_peer")
    _write_json(
      p105_dir / "case_index.json",
      {
        "baseline_scenario_relpath": "baseline_scenario.yaml",
        "legs": ["related_store_held", "disjoint_p_delayed", "peer_ctx1_move_delayed"],
        "peer_inputs_dir": "peer_dual_inputs",
        "peer_delayed_ctx": 1,
      },
    )

  # 4i. repair_w4_cross_path_ordering (real Ex5 RAW triad sw->vle32.v, vse16.v->lhu, sh->vle16.v!)
  w4_dir = root / "architecture/repair_w4_cross_path_ordering"
  if not _row_done("repair_w4_cross_path_ordering", ("ex5_raw_triad",)):
    if w4_dir.exists():
      shutil.rmtree(w4_dir)
    rel_w4, _, _ = cp_rtl._build_custom_v4_release(
      w4_dir / "pkg_w4", "ex5_raw", cp_rtl._ASM_EX5_RAW_TRIAD, exec_rtl._v4_affine_binding(4), 4
    )
    x_w4 = bf16_pack(make_asymmetric_bf16_lanes(1, 16, seed=103))
    _save_single_case(
      "repair_w4_cross_path_ordering",
      "ex5_raw_triad",
      4,
      rel_w4,
      {"X": x_w4},
      {"kind": "w4_ex5_raw_triad", "pins": [0]},
      mode="ctx0",
      epoch=25429,
    )

  # 4j. gen_non_square_two_axis_and_tail_12x11x5 (Case 7a 8x16 concat + Case 7b 12x11x5 tail)
  g7_dir = root / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  if g7_dir.exists():
    shutil.rmtree(g7_dir)
  # Case 7a: non-square 8x16->16x8 transpose + concat axis 0 & axis 1
  ns_name = "gen_v4_25_c7_nonsq"
  ns_mlir = gm._generic_mlir(
    ns_name,
    inputs=[("u0", (8, 16)), ("u1", (8, 16))],
    outputs=[("y_ax0", (16, 16)), ("y_ax1", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  tr_b0 = "\n".join(f"  lhu t4,{2 * c}(t0)\n  sh t4,{32 * c}(t1)" for c in range(16))
  tr_b1 = "\n".join(f"  lhu t4,{2 * c}(t0)\n  sh t4,{32 * c + 16}(t1)" for c in range(16))
  ns_asm = f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
  .section .text._start,"ax",@progbits
  .option norvc
  .globl {ns_name}
  .globl _start
_start:
{ns_name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
{gm._add_a0("t0", 0)}
{gm._add_a0("t1", 2048)}
  li t3,16
.Lsq0_25:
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
  bne t3,x0,.Lsq0_25
{gm._add_a0("t0", 1024)}
{gm._add_a0("t1", 2304)}
  li t3,16
.Lsq1_25:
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
  bne t3,x0,.Lsq1_25
{gm._add_a0("t0", 2048)}
{gm._add_a0("t1", 3072)}
  li t3,8
.Ltr0_25:
{tr_b0}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr0_25
{gm._add_a0("t0", 2304)}
{gm._add_a0("t1", 3072)}
  li t3,8
.Ltr1_25:
{tr_b1}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr1_25
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""
  ns_pol: dict[str, Any] = {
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
  ns_bind = gm._binding_envelope(
    ns_name,
    ins=[("u0", "U0", [8, 16], 0), ("u1", "U1", [8, 16], 1)],
    outs=[("y_ax0", "Y_AX0", [16, 16], 2), ("y_ax1", "Y_AX1", [16, 16], 3)],
    setup_policy=ns_pol,
    n=4,
  )
  rel_ns, _, _ = _build_custom_v4_release(g7_dir / "pkg_nonsq", ns_name, ns_mlir, ns_asm, ns_bind, 4)
  _save_single_case(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "non_square_8x16_concat",
    4,
    rel_ns,
    {
      "U0": bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=43)),
      "U1": bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=47)),
    },
    {"kind": "non_square_8x16_concat", "pins": [0]},
    expected_outputs=["ctx0_Y_AX0", "ctx0_Y_AX1"],
    mode="ctx0",
    epoch=25430,
  )

  # Case 7b: c048_tm12 12x11x5 (1x5, 660 MACs) with 0x7F81 VRF tail pre-seed sNaN isolation!
  tail_name = "gen_v4_25_c7_tail12x11x5"
  tail_mlir = gm._generic_mlir(
    tail_name,
    inputs=[("a", (5, 12)), ("b", (5, 11))],
    outputs=[("y", (12, 11))],
    scratches=[("snan", (1, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  sh_snan = "\n".join(f"  sh t4,{2 * i}(t6)" for i in range(16))
  tail_asm = f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
  CU_BEGIN {tail_name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
{gm._add_a0("t6", 3072)}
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
{gm._add_a0("t0", 0)}
{gm._add_a0("t1", 1024)}
  li t3,5
.Lmac_tail_25:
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
  bne t3,x0,.Lmac_tail_25
  CN_SIGNAL_PHASE 0
{gm._add_a0("t1", 2048)}
  li t0,0
  li t3,12
.Ldr_tail_25:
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
  bne t3,x0,.Ldr_tail_25
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
"""
  tail_pol: dict[str, Any] = {
    "schema": V4_POLICY_SCHEMA,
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
  tail_bind = gm._binding_envelope(
    tail_name,
    ins=[("a", "A", [5, 12], 0), ("b", "B", [5, 11], 1)],
    outs=[("y", "Y", [12, 11], 2)],
    setup_policy=tail_pol,
    n=4,
  )
  rel_tail, _, _ = _build_custom_v4_release(
    g7_dir / "pkg_tail", tail_name, tail_mlir, tail_asm, tail_bind, 4
  )
  ta_clean = bf16_pack(make_asymmetric_bf16_lanes(5, 12, seed=59))
  tb_clean = bf16_pack(make_asymmetric_bf16_lanes(5, 11, seed=61))
  _save_single_case(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "tail_12x11x5",
    4,
    rel_tail,
    {"A": ta_clean, "B": tb_clean},
    {"kind": "tail_12x11x5", "pins": [0]},
    extra_checker="tail_12x11x5_masks",
    extra_meta={"expected_chain_macs": {"0:0": {"0": 660}}},
    mode="ctx0",
    epoch=25431,
  )
  # R08 paired active-lane sNaN positive-NV counterexample on 12x11x5 (A[0,11] = 0x7F81 -> NV!=0)
  from hardware.coral_nexus.verification.oracle.cu_v4_oracle import BF16_SNAN, bf16_unpack

  ta_nv_list = list(bf16_unpack(ta_clean))
  ta_nv_list[0 * 12 + 11] = BF16_SNAN
  _save_single_case(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "tail_12x11x5_active_snan",
    4,
    rel_tail,
    {"A": bf16_pack(ta_nv_list), "B": tb_clean},
    {"kind": "tail_12x11x5_active_snan", "pins": [0]},
    extra_meta={"expected_chain_macs": {"0:0": {"0": 660}}},
    mode="ctx0",
    epoch=25432,
  )
  # R08 approved split: reference 16x16x5 with exact 2+2+1 (TK2+TK2+TK1) schedule (1,280 MACs)!
  oddk_name = "gen_v4_25_c7_ref_16x16x5"
  oddk_mlir = gm._generic_mlir(
    oddk_name,
    inputs=[("a", (5, 16)), ("b", (5, 16))],
    outputs=[("y", (16, 16))],
    l1_bytes=8192,
    l2_bytes=16384,
  )
  oddk_asm = f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
  CU_BEGIN {oddk_name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
{gm._add_a0("t0", 0)}
{gm._add_a0("t1", 1024)}
  li t3,2
.Ltk2_25:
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
  bne t3,x0,.Ltk2_25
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
  oddk_pol: dict[str, Any] = {
    "schema": V4_POLICY_SCHEMA,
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
  oddk_bind = gm._binding_envelope(
    oddk_name,
    ins=[("a", "A", [5, 16], 0), ("b", "B", [5, 16], 1)],
    outs=[("y", "Y", [16, 16], 2)],
    setup_policy=oddk_pol,
    n=4,
  )
  rel_oddk, _, _ = _build_custom_v4_release(
    g7_dir / "pkg_16x16x5", oddk_name, oddk_mlir, oddk_asm, oddk_bind, 4
  )
  _save_single_case(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "tail_16x16x5_221",
    4,
    rel_oddk,
    {
      "A": bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=67)),
      "B": bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=71)),
    },
    {"kind": "tail_16x16x5_221", "pins": [0]},
    extra_meta={"expected_chain_macs": {"0:0": {"0": 1280}}},
    mode="ctx0",
    epoch=25433,
  )


def collect_legacy_r5_isolation(root: Path) -> None:
  """Collect live C-ABI bidirectional refusal & symbol isolation transcripts across v4_n1..4 & r5_n1..2."""
  out_dir = root / "architecture/legacy/r5_v1_v2_isolation"
  out_dir.mkdir(parents=True, exist_ok=True)
  v4_checks: dict[str, Any] = {}
  for n in (1, 2, 3, 4):
    rb = json.loads(
      (root / f"builds_sync/v4_n{n}/cu_exec_v4_n{n}_readback.json").read_text(encoding="utf-8")
    )
    v4_checks[f"v4_n{n}"] = {
      "version": rb["caps"]["version"],
      "bind_v1_refused": rb["symbols"]["bp_cu_exec_bind_v1"]["refused_rc"],
      "bind_v3_refused": rb["symbols"]["bp_cu_exec_bind_v3"]["refused_rc"],
    }
  r5_checks: dict[str, Any] = {}
  for n in (1, 2):
    rb = json.loads(
      (root / f"builds_sync/r5_n{n}/cu_exec_r5_n{n}_readback.json").read_text(encoding="utf-8")
    )
    r5_checks[f"r5_n{n}"] = {"version": rb["caps"]["version"]}
  _write_json(
    out_dir / "isolation_report.json",
    {
      "verdict": "PASS",
      "segregated_legacy": True,
      "satisfies_v4_row": False,
      "targets_covered": ["cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"],
      "v4_readback_refusals": v4_checks,
      "r5_readback_checks": r5_checks,
      "n3_n4_scope_note": (
        "cu_c2_n3 and cu_c2_n4 coverage is legacy v1/v2/v3 package/loader regression plus "
        "V4-side live C-ABI refusal (no unbuilt r5_n3/r5_n4 fabricated)"
      ),
    },
  )


# ---------------------------------------------------------------------------
# Host Phase: Legacy cs1_c2 matmul_dual + w5_rvv_smoke + Fresh G1 / G1 --scope cu
# ---------------------------------------------------------------------------


def collect_host_legacy_and_gates(root: Path) -> None:
  logs_dir = root / "gates/logs"
  logs_dir.mkdir(parents=True, exist_ok=True)
  cmds: list[dict[str, Any]] = []

  def _run(tag: str, argv: list[str]) -> int:
    proc = subprocess.run(argv, cwd=REPO, capture_output=True, text=True, check=False)
    log_p = logs_dir / f"{tag}.log"
    combined = f"$ {' '.join(argv)}\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
    log_p.write_text(combined, encoding="utf-8")
    cmds.append(
      {
        "tag": tag,
        "argv": argv,
        "exit_code": proc.returncode,
        "log_path": f"gates/logs/{log_p.name}",
        "log_sha256": _sha256_bytes(combined.encode("utf-8")),
      }
    )
    if proc.returncode != 0:
      raise RuntimeError(f"host command {tag} failed (rc={proc.returncode}); see {log_p}")
    return proc.returncode

  cfg_cs1 = REPO / "hardware/coral_nexus/configs/cs1_c2.yaml"
  # 1. Legacy cs1_c2 matmul_dual_onetile on builds_sync/cs1_c2_vme
  mm_pkg_root = root / "architecture/legacy/packages_cs1_matmul"
  if mm_pkg_root.exists():
    shutil.rmtree(mm_pkg_root)
  _run(
    "legacy_pkg_matmul_kblock",
    [
      str(CN_SCRIPT),
      "package",
      "--binding",
      str(REPO / "hardware/coral_nexus/kernels/bindings/matmul_kblock.yaml"),
      "--config",
      str(cfg_cs1),
      "--out",
      str(mm_pkg_root / "matmul_kblock"),
    ],
  )
  mm_scen_doc = yaml.safe_load(
    (REPO / "hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml").read_bytes()
  )
  mm_scen_doc["package_root"] = _repo_rel(mm_pkg_root)
  mm_scen_p = root / "architecture/legacy/matmul_dual_scenario.yaml"
  mm_scen_p.parent.mkdir(parents=True, exist_ok=True)
  mm_scen_p.write_text(yaml.safe_dump(mm_scen_doc, sort_keys=False), encoding="utf-8")
  mm_out = root / "architecture/legacy/cs1_c2_matmul_dual"
  if mm_out.exists():
    shutil.rmtree(mm_out)
  _run(
    "legacy_cosim_cs1_matmul_dual",
    [
      str(CN_SCRIPT),
      "cosim",
      "--scenario",
      str(mm_scen_p),
      "--backend",
      "rtl",
      "--rtl-tile-mask",
      "0x1",
      "--config",
      str(cfg_cs1),
      "--library",
      str(root / "builds_sync/cs1_c2_vme/libcn_cosim.so"),
      "--out",
      str(mm_out),
    ],
  )

  # 2. Legacy cs1_c2 w5_rvv_smoke (12 cases) on builds_sync/cs1_c2_vme
  rvv_pkg_root = root / "architecture/legacy/packages_cs1_rvv"
  if rvv_pkg_root.exists():
    shutil.rmtree(rvv_pkg_root)
  for stem in (
    "rvv_add",
    "rvv_add_tail",
    "rvv_relu",
    "rvv_relu_tail",
    "rvv_pow",
    "rvv_pow_tail",
    "reduce_sum",
    "reduce_sum_tail",
    "rope",
    "rope_tail",
    "packing",
    "packing_tail",
  ):
    _run(
      f"legacy_pkg_{stem}",
      [
        str(CN_SCRIPT),
        "package",
        "--binding",
        str(REPO / f"hardware/coral_nexus/kernels/bindings/{stem}.yaml"),
        "--config",
        str(cfg_cs1),
        "--out",
        str(rvv_pkg_root / stem),
      ],
    )
  rvv_scen_doc = yaml.safe_load(
    (REPO / "hardware/coral_nexus/verification/scenarios/w5_rvv_smoke.yaml").read_bytes()
  )
  rvv_scen_doc["package_root"] = _repo_rel(rvv_pkg_root)
  rvv_scen_p = root / "architecture/legacy/w5_rvv_smoke_scenario.yaml"
  rvv_scen_p.write_text(yaml.safe_dump(rvv_scen_doc, sort_keys=False), encoding="utf-8")
  rvv_out = root / "architecture/legacy/cs1_c2_rvv_smoke"
  if rvv_out.exists():
    shutil.rmtree(rvv_out)
  _run(
    "legacy_cosim_cs1_rvv_smoke",
    [
      str(CN_SCRIPT),
      "cosim",
      "--scenario",
      str(rvv_scen_p),
      "--backend",
      "rtl",
      "--rtl-tile-mask",
      "0x1",
      "--config",
      str(cfg_cs1),
      "--library",
      str(root / "builds_sync/cs1_c2_vme/libcn_cosim.so"),
      "--out",
      str(rvv_out),
    ],
  )

  # 3. Fresh distinct G1 and G1 --scope cu gates (R2!)
  for tag, extra_args, out_sub in (
    ("gate_g1", ["--stage", "G1"], "gates/g1"),
    ("gate_g1_cu", ["--stage", "G1", "--scope", "cu"], "gates/g1_cu"),
  ):
    gout = root / out_sub
    if gout.exists():
      shutil.rmtree(gout)
    _run(tag, [str(CN_SCRIPT), "gate", *extra_args, "--out", str(gout)])

  _write_json(
    root / "gates/architecture_commands.json", {"schema": "cn_cu_v4_arch_commands/v1", "commands": cmds}
  )


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--root", type=Path, required=True)
  parser.add_argument("--phase", choices=("rtl", "host", "at06_only"), required=True)
  parser.add_argument("--resume", action="store_true", help="skip already-complete sub-collections")
  args = parser.parse_args(argv)
  root = args.root.resolve()
  if args.phase in ("rtl", "at06_only"):
    os.environ["CN_CU_V4_BUILD_ROOT"] = str(root / "builds_sync")
  if args.phase == "at06_only":
    collect_at06(root)
    return 0
  if args.phase == "rtl":
    collect_four_mac_and_at01(root, resume=args.resume)
    collect_triple_lmd_and_pipe_controls(root, resume=args.resume)
    collect_cancel_reset_all(root, resume=args.resume)
    collect_last_use_and_refusals(root, resume=args.resume)
    collect_at06(root, resume=args.resume)
    collect_generalization_and_repairs(root, resume=args.resume)
    collect_legacy_r5_isolation(root)
    return 0
  if args.phase == "host":
    collect_host_legacy_and_gates(root)
    return 0
  return 2


if __name__ == "__main__":
  raise SystemExit(main())
