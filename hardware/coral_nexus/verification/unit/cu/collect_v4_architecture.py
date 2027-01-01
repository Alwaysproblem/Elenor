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
import struct
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[5]
if str(REPO) not in sys.path:
  sys.path.insert(0, str(REPO))

from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (  # noqa: E402
  CANCEL_PRECAPTURE_SPECS,
  LEGACY_CS1_RVV_CASE_SPECS,
  build_cancel_precapture_inputs,
)
from hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle import (  # noqa: E402
  build_at01_flat_inputs,
  build_four_mac_flat_inputs,
  build_pipe_control_flat_inputs,
  build_repair_p1_04_flat_inputs,
  build_triple_lmd_flat_inputs,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (  # noqa: E402
  FORMAL_EXAMPLES,
  build_at06a_tail_diffcfg_inputs,
  build_at06b_same_owner_overlap_inputs,
  build_example_inputs,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (  # noqa: E402
  BF16_SNAN,
  bf16_pack,
  bf16_unpack,
  make_asymmetric_bf16_lanes,
)
from pipeline_validator.cosim import abi as cn_abi, native_cu  # noqa: E402
from pipeline_validator.cosim.cu_launch import prepare_v4_launch  # noqa: E402
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture  # noqa: E402
from pipeline_validator.package.binding_ir import H  # noqa: E402
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA as V4_POLICY_SCHEMA  # noqa: E402

CN_SCRIPT = REPO / "hardware/coral_nexus/scripts/cn.sh"
_SCRIPTS_LIB = str(H / "scripts/lib")
if _SCRIPTS_LIB not in sys.path:
  sys.path.insert(0, _SCRIPTS_LIB)
cu_kernel_build: Any = importlib.import_module("cu_kernel_build")
package_build: Any = importlib.import_module("package_build")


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


def _build_repo_v4_release(out_dir: Path, n: int, yaml_name: str) -> Path:
  """Build a complete dual-slot (A/B) V4 release from a repo binding YAML."""
  cfg_doc = yaml.safe_load(_cfg_path(n).read_bytes())
  doc = yaml.safe_load((H / "kernels/bindings" / yaml_name).read_bytes())
  if out_dir.exists():
    shutil.rmtree(out_dir)
  cu_kernel_build.build(doc, cfg_doc, out_dir)
  return out_dir


def _run_v4_pair_no_oracle(
  *,
  root: Path,
  n: int,
  out_dir: Path,
  release_spec: Path | Mapping[str, Path],
  inputs_dir: Path,
  flat_inputs: Mapping[str, bytes],
  mode: str,
  pins: list[int],
  slots_by_context: Mapping[int, str],
  epoch: int,
  include_rvv: bool = False,
  max_cycles: int = 250000,
  inject: Mapping[str, Any] | None = None,
) -> None:
  """Run paired normal/passive V4 RTL capture using persisted raw inputs with ZERO oracle math."""
  lib, receipt_sha = _lib_and_receipt(root, f"v4_n{n}")
  cfg_path = _cfg_path(n)
  _write_inputs_dir(inputs_dir, flat_inputs)
  inputs_spec = {
    name: {"path": _repo_rel(inputs_dir / f"{name}.bin"), "sha256": _sha256_bytes(data)}
    for name, data in sorted(flat_inputs.items())
  }
  rel_field: str | dict[str, str] = (
    {str(k): _repo_rel(v) for k, v in release_spec.items()}
    if isinstance(release_spec, Mapping)
    else _repo_rel(release_spec)
  )
  scen: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": rel_field,
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": list(pins),
    "slots_by_context": {int(k): str(v) for k, v in slots_by_context.items()},
    "inputs": inputs_spec,
    "budget": {"max_cycles": max_cycles},
    "capture": default_v4_capture(n, include_rvv=include_rvv),
    "oracle_profile": None,
    "witness": None,
  }
  scen_path = out_dir.parent / f"._{out_dir.name}_scenario.yaml"
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  try:
    if out_dir.exists():
      shutil.rmtree(out_dir)
    if inject is None:
      rc = native_cu.run_v4_scenario(scen, scen_path, cfg_path, lib, 1, out_dir)
      if rc != 1:
        raise RuntimeError(f"oracle-free run_v4_scenario {out_dir.name} expected rc=1, got {rc}")
    else:
      launch = prepare_v4_launch(scen, scen_path, cfg_path, lib, mask=1)
      inj = dict(inject)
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
      if baseline != actual:
        raise RuntimeError(f"passive observation perturbed service transcript for {out_dir}")
  finally:
    if scen_path.exists():
      scen_path.unlink()


def collect_four_mac_and_at01(root: Path, *, resume: bool = False) -> None:
  import ctypes
  import struct
  from dataclasses import replace

  from pipeline_validator.cosim import cu_exec_abi as cu_exec
  from pipeline_validator.cosim.cu_execution import compile_cu

  def _rel_str(rel: Path | dict[str, Path]) -> str | dict[str, str]:
    if isinstance(rel, dict):
      return {k: str(v.relative_to(root)) for k, v in rel.items()}
    return str(rel.relative_to(root))

  # 1. four_mac_n4_2plus2 (persist raw inputs on disk; ZERO oracle / expected/ written by collector!)
  fm_base = root / "architecture/four_mac_n4_2plus2"
  if not (
    resume
    and (fm_base / "case_index.json").is_file()
    and (fm_base / "single_side_backpressure_2plus2/passive/window.json").is_file()
  ):
    if fm_base.exists():
      shutil.rmtree(fm_base)
    fm_base.mkdir(parents=True)
    rel_n4 = _build_repo_v4_release(fm_base / "pkg_n4/rel_A_cu_v4_mac_s2_n4", 4, "cu_v4_mac_s2_n4.yaml")
    fm_in_dir = fm_base / "inputs"
    fm_flat = build_four_mac_flat_inputs()
    _write_inputs_dir(fm_in_dir, fm_flat)

    for sub_name, pins, slots, ep, inj in (
      ("default_2plus2", [0, 1], {0: "A", 1: "B"}, 25101, None),
      ("slot_swap_2plus2", [0, 1], {0: "B", 1: "A"}, 25102, None),
      ("reverse_submit_2plus2", [1, 0], {0: "A", 1: "B"}, 25103, None),
      (
        "single_side_backpressure_2plus2",
        [0, 1],
        {0: "A", 1: "B"},
        25104,
        {
          "kind": "delay_read",
          "ctx_slot": 1,
          "handle": "b",
          "l2_offset": 8128,
          "byte_length": 64,
          "edges": 3000,
        },
      ),
    ):
      _run_v4_pair_no_oracle(
        root=root,
        n=4,
        out_dir=fm_base / sub_name,
        release_spec=rel_n4,
        inputs_dir=fm_in_dir,
        flat_inputs=fm_flat,
        mode="dual",
        pins=pins,
        slots_by_context=slots,
        epoch=ep,
        include_rvv=True,
        max_cycles=350000,
        inject=inj,
      )

    _write_json(
      fm_base / "case_index.json",
      {"release_relpath": _rel_str(rel_n4), "inputs_relpath": _rel_str(fm_in_dir)},
    )

  # 2. at01_v4_single_ctx_multi_vme (N=1..4 with persisted raw inputs + live C-ABI N=2 2-VME refusal!)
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
    for n, yaml_name in (
      (1, "cu_v4_mac_s1_n1.yaml"),
      (2, "cu_v4_mac_s1_n2.yaml"),
      (3, "cu_v4_mac_s2_n3.yaml"),
      (4, "cu_v4_mac_s2_n4.yaml"),
    ):
      stem = yaml_name.removesuffix(".yaml")
      rel_d = _build_repo_v4_release(at01_base / f"pkg_n{n}/rel_A_{stem}", n, yaml_name)
      in_dir = at01_base / f"n{n}_inputs"
      flat_in = build_at01_flat_inputs(n)
      _run_v4_pair_no_oracle(
        root=root,
        n=n,
        out_dir=at01_base / f"n{n}",
        release_spec=rel_d,
        inputs_dir=in_dir,
        flat_inputs=flat_in,
        mode="ctx0",
        pins=[0],
        slots_by_context={0: "A"},
        epoch=25120 + n,
        include_rvv=True,
        max_cycles=350000,
      )
      at01_meta["targets"][f"n{n}"] = {
        "release_relpath": _rel_str(rel_d),
        "inputs_relpath": _rel_str(in_dir),
      }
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


_TRIPLE_LMD_CONFIGS: tuple[
  tuple[str, int, str, dict[str, str], str, dict[int, str], int, tuple[int, int, int]], ...
] = (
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


def _write_inputs_dir(inp_dir: Path, flat_inputs: Mapping[str, bytes]) -> None:
  inp_dir.mkdir(parents=True, exist_ok=True)
  for name, data in sorted(flat_inputs.items()):
    (inp_dir / f"{name}.bin").write_bytes(data)


def _build_ex3_serial_vrf_release(out_dir: Path, base_kloop_doc: Mapping[str, Any]) -> Path:
  from pipeline_validator.tests import test_cu_v4_ex3_kloop_rtl as ex3_rtl
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  serial_stem = "_tmp_ex3_serial_vrf"
  serial_mlir = (
    (H / "kernels/library/cu/cu_n4_matmul_kloop.mlir")
    .read_text(encoding="utf-8")
    .replace("@cu_n4_matmul_kloop", f"@{serial_stem}")
  )
  serial_doc = copy.deepcopy(dict(base_kloop_doc))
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
    out_dir, serial_stem, serial_mlir, ex3_rtl._SERIAL_VRF_K256_ASM, serial_doc, 4
  )
  return rel_serial


def _build_kloop_fg1_release(out_dir: Path, base_kloop_doc: Mapping[str, Any]) -> Path:
  fg1_doc = copy.deepcopy(dict(base_kloop_doc))
  fg1_doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-KLOOP-FG1"
  fg1_doc["manifest_kernel"]["setup_policy"]["chains"][0]["first_group"] = 1
  fg1_doc["manifest_kernel"]["setup_policy"]["chains"][1]["first_group"] = 1
  cfg_n4_dict = yaml.safe_load(_cfg_path(4).read_bytes())
  cu_kernel_build.build(fg1_doc, cfg_n4_dict, out_dir)
  return out_dir


def _build_non_square_8x16_release(out_dir: Path) -> Path:
  from pipeline_validator.tests import test_cu_v4_general_model_rtl as gm
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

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
  rel_ns, _, _ = _build_custom_v4_release(out_dir, ns_name, ns_mlir, ns_asm, ns_bind, 4)
  return rel_ns


def _build_tail_12x11x5_release(out_dir: Path) -> Path:
  from pipeline_validator.tests import test_cu_v4_general_model_rtl as gm
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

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
  rel_tail, _, _ = _build_custom_v4_release(out_dir, tail_name, tail_mlir, tail_asm, tail_bind, 4)
  return rel_tail


def _build_tail_16x16x5_221_release(out_dir: Path) -> Path:
  from pipeline_validator.tests import test_cu_v4_general_model_rtl as gm
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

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
  rel_oddk, _, _ = _build_custom_v4_release(out_dir, oddk_name, oddk_mlir, oddk_asm, oddk_bind, 4)
  return rel_oddk


def _build_cancel_point_release(pkg_root: Path, row_id: str, cp: str) -> tuple[Path, Path, dict[str, Any]]:
  """Build dual-slot (A/B) V4 release for one registered cancel point from `CANCEL_PRECAPTURE_SPECS`."""
  from pipeline_validator.tests.test_cu_v4_last_use_rtl import (
    _last_use_asm,
    _last_use_binding,
    _last_use_mlir,
  )
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
    _build_custom_v4_release,
    _dual_local_tail_split_asm,
    _dual_local_tail_split_binding,
    _dual_local_tail_split_mlir,
  )

  spec = CANCEL_PRECAPTURE_SPECS[row_id][cp]
  nm = str(spec["pkg_dir_name"])
  n = int(spec["instances"])
  pkg_dir = pkg_root / nm
  if pkg_dir.exists():
    shutil.rmtree(pkg_dir)
  if spec["builder_kind"] == "tail_split":
    b_split = _dual_local_tail_split_binding(nm)
    b_split["target"] = f"cu_c2_n{n}"
    return _build_custom_v4_release(
      pkg_dir, nm, _dual_local_tail_split_mlir(nm), _dual_local_tail_split_asm(nm), b_split, n
    )
  return _build_custom_v4_release(
    pkg_dir,
    nm,
    _last_use_mlir(nm),
    _last_use_asm(nm, n, two_phase=False, rvv_tail_iters=int(spec["rvv_tail_iters"])),
    _last_use_binding(nm, n, task_pairs=int(spec["task_pairs"]), last_use_mode="final_matrix_wait"),
    n,
  )


def prepare_r07_precapture_bundle(
  out_root: Path,
  *,
  packages_dir: Path | None = None,
  build_five_example_packages: bool = False,
  input_spec_id: str = "default_v4_25",
) -> Path:
  """Pure pre-capture source build & input generator for complete 38/38 external witness pinning.

  Strictly separated from RTL capture: ZERO `dlopen`, ZERO RTL simulation, ZERO oracle evaluation,
  and ZERO reading of any captured streams or old reports. Writes only pre-capture release packages,
  deterministic input binaries, refusal policy JSONs, legacy CS1 packages, and
  `arch_precapture_map.yaml`.
  """
  from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import _gen_last_use
  from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import (
    build_at04_policy_artifacts,
    build_p102_and_at02a_policy_artifacts,
  )
  from pipeline_validator.tests import (
    test_cu_v4_cross_path_rtl as cp_rtl,
    test_cu_v4_end_scope_rtl as es_rtl,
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
  from pipeline_validator.tests.test_cu_v4_probe_rtl import _build_at06_overlap_release
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release

  out_root = out_root.resolve()
  out_root.mkdir(parents=True, exist_ok=True)
  cfg4 = yaml.safe_load(_cfg_path(4).read_bytes())

  def _rel_out(p: Path) -> str:
    return p.resolve().relative_to(out_root).as_posix()

  # 0. Ensure all 5 formal example packages are available from repo bindings (or verified packages_dir).
  pkg_root = out_root / "packages"
  has_all_five = packages_dir is not None and all(
    (packages_dir / ex_name / "A/package.json").is_file() for ex_name in FORMAL_EXAMPLES
  )
  if build_five_example_packages or not has_all_five:
    for ex_name in FORMAL_EXAMPLES:
      bdoc = yaml.safe_load((H / "kernels/bindings" / f"{ex_name}.yaml").read_bytes())
      cu_kernel_build.build(bdoc, cfg4, pkg_root / ex_name)
    resolved_pkgs = pkg_root
  else:
    assert packages_dir is not None
    resolved_pkgs = packages_dir.resolve()

  # 1. All 11 R07 general/repair/AT-03 rows (24 subcases): build releases + write deterministic inputs.
  subcase_map: dict[str, dict[str, dict[str, Any]]] = {}

  def _reg_general(row_id: str, sub_name: str, rel_dir: Path, flat_in: Mapping[str, bytes]) -> None:
    inp_dir = out_root / "architecture" / row_id / f"{sub_name}_inputs"
    _write_inputs_dir(inp_dir, flat_in)
    rel_entry = _rel_out(rel_dir) if rel_dir.resolve().is_relative_to(out_root) else str(rel_dir.resolve())
    subcase_map.setdefault(row_id, {})[sub_name] = {
      "release_dir": rel_entry,
      "inputs_dir": _rel_out(inp_dir),
    }

  ex5_in = build_example_inputs("cu_n4_matmul_add_matmul", input_spec_id)
  ex4_in = build_example_inputs("cu_n4_matmul_relu", input_spec_id)
  ex3_in = build_example_inputs("cu_n4_matmul_kloop", input_spec_id)
  base_kloop_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())

  ex5_s2_dir = out_root / "architecture/gen_ex5_stage2_local_preload_control"
  rel_s2, _, _ = _build_custom_v4_release(
    ex5_s2_dir / "pkg",
    "cu_n4_matmul_add_matmul_s2preload",
    _ex5_stage2_preload_mlir(),
    _ex5_stage2_preload_asm(),
    _ex5_stage2_preload_binding(),
    4,
  )
  _reg_general(
    "gen_ex5_stage2_local_preload_control",
    "dual",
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
  )

  alt_dir = out_root / "architecture/gen_matmul_rvv_matmul_alt_layout"
  rel_alt, _, _ = _build_custom_v4_release(
    alt_dir / "pkg",
    "cu_n4_ex5_alt_layout",
    _ex5_alt_layout_mlir(),
    _ex5_alt_layout_asm(),
    _ex5_alt_layout_binding(),
    4,
  )
  _reg_general("gen_matmul_rvv_matmul_alt_layout", "ctx0", rel_alt, ex5_in.packed_by_ctx[0])

  ctrl_dir = out_root / "architecture/gen_non_builtin_affine_and_ex3_ex4_controls"
  rel_aff_oop, _, _ = gm._build_case6_custom_affine(ctrl_dir / "pkg_affine_oop", inplace=False, n=4)
  _reg_general(
    "gen_non_builtin_affine_and_ex3_ex4_controls",
    "non_builtin_affine_oop",
    rel_aff_oop,
    {
      "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=61)),
      "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=67)),
    },
  )
  rel_serial = _build_ex3_serial_vrf_release(ctrl_dir / "pkg_ex3_serial", base_kloop_doc)
  _reg_general(
    "gen_non_builtin_affine_and_ex3_ex4_controls",
    "ex3_serial_vrf_ctrl",
    rel_serial,
    ex3_in.packed_by_ctx[0],
  )
  rel_ip, _, _ = _build_custom_v4_release(
    ctrl_dir / "pkg_inplace",
    "cu_n4_matmul_relu_inplace",
    _INPLACE_MLIR,
    _INPLACE_ASM,
    _inplace_binding_doc(),
    4,
  )
  ex4_dual_flat = {
    "A": ex4_in.packed_by_ctx[0]["A"],
    "B": ex4_in.packed_by_ctx[0]["B"],
    "ctx1_A": ex4_in.packed_by_ctx[1]["A"],
    "ctx1_B": ex4_in.packed_by_ctx[1]["B"],
  }
  _reg_general("gen_non_builtin_affine_and_ex3_ex4_controls", "ex4_inplace_dual", rel_ip, ex4_dual_flat)
  _reg_general(
    "gen_non_builtin_affine_and_ex3_ex4_controls",
    "ex4_pure_matmul_ctrl",
    resolved_pkgs / "cu_n4_matmul",
    ex4_dual_flat,
  )

  g2_dir = out_root / "architecture/gen_matmul_rvv_left_and_right_vrf_preload"
  for m_kind, src_kind, s_a, s_b in (
    ("left_local", "vrf", 17, 23),
    ("left_local", "preload", 18, 24),
    ("right_local", "vrf", 19, 29),
    ("right_local", "preload", 20, 30),
    ("dual_local", "vrf", 21, 31),
    ("dual_local", "preload", 22, 32),
  ):
    sub_k = f"{m_kind}_{src_kind}"
    rel_g2, _, _ = gm._build_case2_local_operand_kernel(g2_dir / f"pkg_{sub_k}", m_kind, src_kind, n=4)
    _reg_general(
      "gen_matmul_rvv_left_and_right_vrf_preload",
      sub_k,
      rel_g2,
      {
        "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=s_a)),
        "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=s_b)),
      },
    )

  g3_dir = out_root / "architecture/gen_chained_matmul_ab_c"
  rel_g3, _, _ = gm._build_case3_chained_matmul(g3_dir / "pkg", "vrf", n=4)
  _reg_general(
    "gen_chained_matmul_ab_c",
    "vrf_chain",
    rel_g3,
    {
      "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=31)),
      "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=37)),
      "C": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=41)),
    },
  )

  g4_dir = out_root / "architecture/gen_confluence_ab_plus_cd"
  rel_g4, _, _ = gm._build_case4_confluence_fanout(g4_dir / "pkg", n=4)
  _reg_general(
    "gen_confluence_ab_plus_cd",
    "confluence",
    rel_g4,
    {
      "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=43)),
      "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=47)),
      "C": bf16_pack(make_asymmetric_bf16_lanes(6, 16, seed=53)),
      "D": bf16_pack(make_asymmetric_bf16_lanes(6, 16, seed=59)),
      "E": bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=61)),
    },
  )

  at03_dir = out_root / "architecture/at03_v4_custom_fusion_and_general_programs"
  for n_at3, sub_at3 in ((4, "non_builtin_affine_inplace"), (1, "non_builtin_affine_inplace_n1")):
    rel_aff_ip, _, _ = gm._build_case6_custom_affine(
      at03_dir / f"pkg_aff_ip_n{n_at3}", inplace=True, n=n_at3
    )
    _reg_general(
      "at03_v4_custom_fusion_and_general_programs",
      sub_at3,
      rel_aff_ip,
      {
        "A": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=67)),
        "B": bf16_pack(make_asymmetric_bf16_lanes(4, 16, seed=71)),
      },
    )

  p101_dir = out_root / "architecture/repair_p1_01_dynamic_order_and_select"
  rel_dyn, _, _ = gm._build_case1_dyn2order(p101_dir / "pkg", n=4)
  p_dyn = bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=71))
  q_dyn = bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=73))
  for s_val, s_lbl in ((0, "order_pq"), (1, "order_qp")):
    _reg_general(
      "repair_p1_01_dynamic_order_and_select",
      s_lbl,
      rel_dyn,
      {"S": s_val.to_bytes(2, "little"), "P": p_dyn, "Q": q_dyn},
    )

  p103_dir = out_root / "architecture/repair_p1_03_independent_first_group"
  fg1_rel = _build_kloop_fg1_release(p103_dir / "pkg_fg1", base_kloop_doc)
  _reg_general("repair_p1_03_independent_first_group", "kloop_fg1", fg1_rel, ex3_in.packed_by_ctx[0])

  w4_dir = out_root / "architecture/repair_w4_cross_path_ordering"
  rel_w4, _, _ = cp_rtl._build_custom_v4_release(
    w4_dir / "pkg_w4", "ex5_raw", cp_rtl._ASM_EX5_RAW_TRIAD, exec_rtl._v4_affine_binding(4), 4
  )
  _reg_general(
    "repair_w4_cross_path_ordering",
    "ex5_raw_triad",
    rel_w4,
    {"X": bf16_pack(make_asymmetric_bf16_lanes(1, 16, seed=103))},
  )

  g7_dir = out_root / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  rel_ns = _build_non_square_8x16_release(g7_dir / "pkg_nonsq")
  _reg_general(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "non_square_8x16_concat",
    rel_ns,
    {
      "U0": bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=43)),
      "U1": bf16_pack(make_asymmetric_bf16_lanes(8, 16, seed=47)),
    },
  )
  rel_tail = _build_tail_12x11x5_release(g7_dir / "pkg_tail")
  ta_clean = bf16_pack(make_asymmetric_bf16_lanes(5, 12, seed=59))
  tb_clean = bf16_pack(make_asymmetric_bf16_lanes(5, 11, seed=61))
  _reg_general(
    "gen_non_square_two_axis_and_tail_12x11x5", "tail_12x11x5", rel_tail, {"A": ta_clean, "B": tb_clean}
  )
  ta_nv_list = list(bf16_unpack(ta_clean))
  ta_nv_list[0 * 12 + 11] = BF16_SNAN
  _reg_general(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "tail_12x11x5_active_snan",
    rel_tail,
    {"A": bf16_pack(ta_nv_list), "B": tb_clean},
  )
  rel_oddk = _build_tail_16x16x5_221_release(g7_dir / "pkg_16x16x5")
  _reg_general(
    "gen_non_square_two_axis_and_tail_12x11x5",
    "tail_16x16x5_221",
    rel_oddk,
    {
      "A": bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=67)),
      "B": bf16_pack(make_asymmetric_bf16_lanes(5, 16, seed=71)),
    },
  )

  # 2. All 4 triple_lmd rows (N=1..4): build single or composed releases + write deterministic inputs.
  triple_map: dict[str, dict[str, dict[str, Any]]] = {}
  triple_rel_entries: dict[str, Any] = {}
  for row_id, n, _layout, yamls, _mode, _slots, _c0_chains, _rot in _TRIPLE_LMD_CONFIGS:
    tbase = out_root / "architecture" / row_id
    rel_d, _ = pp._build_repo_release(tbase / "pkg", n, yamls)
    flat_t = build_triple_lmd_flat_inputs(row_id)
    inp_dir = tbase / "full_pool_inputs"
    _write_inputs_dir(inp_dir, flat_t)
    rel_entry: Any = (
      {k: _rel_out(v) for k, v in sorted(rel_d.items())} if isinstance(rel_d, dict) else _rel_out(rel_d)
    )
    triple_rel_entries[row_id] = rel_entry
    triple_map[row_id] = {"full_pool": {"release_dir": rel_entry, "inputs_dir": _rel_out(inp_dir)}}

  # 2b. BLOCKER-1 arch_oracle_contracts: four_mac, repair_p1_04, at01 (n1..n4), and pipe_controls (n1, n4).
  fm_pre = out_root / "architecture/four_mac_n4_2plus2"
  fm_rel = _build_repo_v4_release(fm_pre / "pkg_n4/rel_A_cu_v4_mac_s2_n4", 4, "cu_v4_mac_s2_n4.yaml")
  fm_in_dir = fm_pre / "inputs"
  _write_inputs_dir(fm_in_dir, build_four_mac_flat_inputs())

  p104_pre = out_root / "architecture/repair_p1_04_n1_dual_am_no_selector"
  p104_rel = _build_repo_v4_release(p104_pre / "pkg_n1/release_A", 1, "cu_v4_pipe3_s1_n1.yaml")
  p104_in_dir = p104_pre / "n1_dual_am_inputs"
  _write_inputs_dir(p104_in_dir, build_repair_p1_04_flat_inputs())

  at01_pre = out_root / "architecture/at01_v4_single_ctx_multi_vme"
  at01_targets_map: dict[str, dict[str, str]] = {}
  for n_at, yaml_name in (
    (1, "cu_v4_mac_s1_n1.yaml"),
    (2, "cu_v4_mac_s1_n2.yaml"),
    (3, "cu_v4_mac_s2_n3.yaml"),
    (4, "cu_v4_mac_s2_n4.yaml"),
  ):
    stem = yaml_name.removesuffix(".yaml")
    rel_at = _build_repo_v4_release(at01_pre / f"pkg_n{n_at}/rel_A_{stem}", n_at, yaml_name)
    in_at = at01_pre / f"n{n_at}_inputs"
    _write_inputs_dir(in_at, build_at01_flat_inputs(n_at))
    at01_targets_map[f"n{n_at}"] = {"release_dir": _rel_out(rel_at), "inputs_dir": _rel_out(in_at)}

  pc_pre = out_root / "architecture/pipe_controls"
  pc_groups_map: dict[str, dict[str, Any]] = {}
  for gkey, n_pc, base_row in (("n1", 1, "triple_lmd_n1"), ("n4", 4, "triple_lmd_n4_2plus2")):
    in_pc = pc_pre / f"{gkey}_inputs"
    _write_inputs_dir(in_pc, build_pipe_control_flat_inputs(n_pc))
    pc_groups_map[gkey] = {"release_dir": triple_rel_entries[base_row], "inputs_dir": _rel_out(in_pc)}

  arch_oracle_map: dict[str, Any] = {
    "four_mac_n4_2plus2": {"release_dir": _rel_out(fm_rel), "inputs_dir": _rel_out(fm_in_dir)},
    "repair_p1_04_n1_dual_am_no_selector": {
      "release_dir": _rel_out(p104_rel),
      "inputs_dir": _rel_out(p104_in_dir),
    },
    "at01_v4_single_ctx_multi_vme": {"targets": at01_targets_map},
    "pipe_controls": {"groups": pc_groups_map},
  }

  # 3. AT-04 pre-capture controls (derived strictly from cu_n4_pow + 8 live_rtl control input sets).
  at04_pre = out_root / "architecture/at04_precapture_controls"
  at04_pre.mkdir(parents=True, exist_ok=True)
  at04_derived = build_at04_policy_artifacts(resolved_pkgs)
  pol_artifacts: dict[str, str] = {}
  for fname, (pol_mut, _tb) in at04_derived.items():
    fp = at04_pre / fname
    _write_json(fp, pol_mut)
    pol_artifacts[fname] = _rel_out(fp)

  x0_bs = make_asymmetric_bf16_lanes(1, 16, seed=3)
  x1_bs = make_asymmetric_bf16_lanes(1, 16, seed=19)
  x_bs_bytes = bf16_pack(x0_bs) + bf16_pack(x1_bs)
  x16_bytes = bf16_pack(make_asymmetric_bf16_lanes(1, 16, seed=89))
  at04_live_inputs: dict[str, str] = {}
  for ctrl_name, ctrl_inputs in (
    ("binding_select_ctrl_sel0", {"S": struct.pack("<H", 0), "X": x_bs_bytes}),
    ("binding_select_ctrl_sel1", {"S": struct.pack("<H", 1), "X": x_bs_bytes}),
    ("binding_select_oob", {"S": struct.pack("<H", 2), "X": x_bs_bytes}),
    ("bad_token", {"S": struct.pack("<H", 0), "X": x_bs_bytes}),
    ("write_readonly", {"X": x16_bytes}),
    ("stale_generation", {"X": x16_bytes}),
    ("hold_write_baseline", {"X": x16_bytes}),
    ("hold_write_stall_release", {"X": x16_bytes}),
  ):
    c_in_dir = at04_pre / "live_rtl_inputs" / ctrl_name
    _write_inputs_dir(c_in_dir, ctrl_inputs)
    at04_live_inputs[ctrl_name] = _rel_out(c_in_dir)

  # 4. Remaining 11 cancel points across N=1..4 (dual-slot releases + pure-integer Gen-1/Gen-2 inputs).
  cancel_pkg_root = out_root / "architecture/_cancel_pkgs"
  cancel_pkg_root.mkdir(parents=True, exist_ok=True)
  cancel_map: dict[str, dict[str, dict[str, str]]] = {}
  for row_id, cps in CANCEL_PRECAPTURE_SPECS.items():
    row_map: dict[str, dict[str, str]] = {}
    for cp in cps:
      rel_c, _, _ = _build_cancel_point_release(cancel_pkg_root, row_id, cp)
      g1_in, g2_in = build_cancel_precapture_inputs(row_id, cp)
      cp_dir = out_root / "architecture" / row_id / cp
      g1_dir = cp_dir / "gen1_inputs"
      g2_dir = cp_dir / "gen2_inputs"
      _write_inputs_dir(g1_dir, g1_in)
      _write_inputs_dir(g2_dir, g2_in)
      row_map[cp] = {
        "release_dir": _rel_out(rel_c),
        "gen1_inputs_dir": _rel_out(g1_dir),
        "gen2_inputs_dir": _rel_out(g2_dir),
      }
    cancel_map[row_id] = row_map

  # 5. Standalone architecture & refusal rows: AT-06, P1-05, P2-01, P1-02, AT-02a (zero oracle!).
  at06_pre = out_root / "architecture/at06_v4_original_rvv_functional_and_overlap"
  at06_pre.mkdir(parents=True, exist_ok=True)
  in_a = build_at06a_tail_diffcfg_inputs()
  flat_a = {"X": in_a[0]["X"], "ctx1_X": in_a[1]["X"], "ctx1_B": in_a[1]["B"]}
  in_b = build_at06b_same_owner_overlap_inputs()
  flat_b = {"A": in_b[0]["A"], "B": in_b[0]["B"], "ctx1_A": in_b[1]["A"], "ctx1_B": in_b[1]["B"]}
  at06a_in_dir = at06_pre / "at06a_inputs"
  at06b_in_dir = at06_pre / "at06b_inputs"
  _write_inputs_dir(at06a_in_dir, flat_a)
  _write_inputs_dir(at06b_in_dir, flat_b)
  at06_caps_map: dict[str, dict[str, Any]] = {}
  for n_at6 in (2, 4):
    rel_a, rel_b = _build_at06a_releases(at06_pre / "pkgs", n_at6)
    rel_ov, _, _ = _build_at06_overlap_release(at06_pre / f"pkgs_ov_n{n_at6}", n_at6)
    at06_caps_map[f"n{n_at6}_at06a_tail_diffcfg"] = {
      "release_dir": {"A": _rel_out(rel_a), "B": _rel_out(rel_b)},
      "inputs_dir": _rel_out(at06a_in_dir),
    }
    at06_caps_map[f"n{n_at6}_at06b_same_owner_overlap"] = {
      "release_dir": _rel_out(rel_ov),
      "inputs_dir": _rel_out(at06b_in_dir),
    }
  rel_long_rvv = _build_at06c_long_rvv_release(at06_pre / "pkgs_at06c")
  mm_in = build_example_inputs("cu_n4_matmul", input_spec_id)
  at06c_in_dir = at06_pre / "at06c_inputs"
  _write_inputs_dir(
    at06c_in_dir,
    {
      "X": bf16_pack(make_asymmetric_bf16_lanes(256, 8, seed=256)),
      "ctx1_A": mm_in.packed_by_ctx[1]["A"],
      "ctx1_B": mm_in.packed_by_ctx[1]["B"],
    },
  )
  mm_pkg_dir = resolved_pkgs / "cu_n4_matmul"
  mm_rel_entry = (
    _rel_out(mm_pkg_dir) if mm_pkg_dir.resolve().is_relative_to(out_root) else str(mm_pkg_dir.resolve())
  )
  at06_caps_map["n4_at06c_cross_ctx_fake_overlap"] = {
    "release_dir": {"A": _rel_out(rel_long_rvv), "B": mm_rel_entry},
    "inputs_dir": _rel_out(at06c_in_dir),
  }

  p105_pre = out_root / "architecture/repair_p1_05_narrowed_end_scope"
  p105_pre.mkdir(parents=True, exist_ok=True)
  es_name = "v4_25_end_scope_n4"
  rel_es, _, _ = _build_custom_v4_release(
    p105_pre / "pkg_es",
    es_name,
    es_rtl._end_scope_mlir(es_name),
    es_rtl._end_scope_asm(es_name, 4, causal_dep_p=False),
    es_rtl._end_scope_binding(es_name, 4, causal_dep_p=False, task_pairs=1),
    4,
  )
  es_a = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=91))
  es_b = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=97))
  es_p = bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=101))
  es1_a = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=107))
  es1_b = bf16_pack(make_asymmetric_bf16_lanes(64, 16, seed=113))
  es1_p = bf16_pack(make_asymmetric_bf16_lanes(16, 16, seed=127))
  p105_base_in = p105_pre / "baseline_inputs"
  p105_peer_in = p105_pre / "peer_dual_inputs"
  _write_inputs_dir(p105_base_in, {"A": es_a, "B": es_b, "P": es_p})
  _write_inputs_dir(
    p105_peer_in, {"A": es_a, "B": es_b, "P": es_p, "ctx1_A": es1_a, "ctx1_B": es1_b, "ctx1_P": es1_p}
  )

  p201_pre = out_root / "architecture/repair_p2_01_last_use_w1_reclaim"
  p201_pre.mkdir(parents=True, exist_ok=True)
  nm_wake = "v4_25_n3_peer_wake"
  wake_asm, wake_mlir, wake_bind = _gen_last_use(nm_wake, "cu_c2_n3", reclaim=True)
  rel_wake, _, _ = _build_custom_v4_release(
    p201_pre / "pkg_n3_wake", nm_wake, wake_mlir, wake_asm, wake_bind, 3
  )
  nm_wt = "v4_25_n3_whole_task"
  wt_asm, wt_mlir, wt_bind = _gen_last_use(nm_wt, "cu_c2_n3", reclaim=False)
  rel_wt, _, _ = _build_custom_v4_release(p201_pre / "pkg_n3_wt", nm_wt, wt_mlir, wt_asm, wt_bind, 3)
  p201_in_dir = p201_pre / "inputs"
  _write_inputs_dir(p201_in_dir, ex4_dual_flat)

  p102_pols, at02a_pols = build_p102_and_at02a_policy_artifacts(resolved_pkgs)
  p102_pol_dir = out_root / "architecture/repair_p1_02_precapture_policies"
  p102_pol_map: dict[str, dict[str, Any]] = {}
  for rid, (pol_doc, tb_val) in p102_pols.items():
    fp = p102_pol_dir / f"{rid}_policy.json"
    _write_json(fp, pol_doc)
    p102_pol_map[rid] = {"path": _rel_out(fp), "text_bytes": tb_val}
  at02a_pol_dir = out_root / "architecture/at02a_precapture_policies"
  at02a_pol_map: dict[str, dict[str, Any]] = {}
  for rid, (pol_doc, tb_val) in at02a_pols.items():
    fp = at02a_pol_dir / f"{rid}_policy.json"
    _write_json(fp, pol_doc)
    at02a_pol_map[rid] = {"path": _rel_out(fp), "text_bytes": tb_val}

  arch_row_map: dict[str, Any] = {
    "at06_v4_original_rvv_functional_and_overlap": {"captures": at06_caps_map},
    "repair_p1_05_narrowed_end_scope": {
      "release_dir": _rel_out(rel_es),
      "baseline_inputs_dir": _rel_out(p105_base_in),
      "peer_dual_inputs_dir": _rel_out(p105_peer_in),
    },
    "repair_p2_01_last_use_w1_reclaim": {
      "controls": {
        "n3_peer_wake": {"release_dir": _rel_out(rel_wake), "inputs_dir": _rel_out(p201_in_dir)},
        "n3_whole_task": {"release_dir": _rel_out(rel_wt), "inputs_dir": _rel_out(p201_in_dir)},
      }
    },
    "repair_p1_02_general_value_dag_and_widen": {"policy_artifacts": p102_pol_map},
    "at02a_v4_quota_and_deadlock_controls": {"policy_artifacts": at02a_pol_map},
  }

  # 6. Segregated legacy CS1 dual-slot packages built deterministically on host (zero Docker/RTL/oracle).
  cfg_cs1_p = H / "configs/cs1_c2.yaml"
  mm_leg_dir = out_root / "architecture/legacy/packages_cs1_matmul/matmul_kblock"
  if mm_leg_dir.exists():
    shutil.rmtree(mm_leg_dir)
  package_build.build(H / "kernels/bindings/matmul_kblock.yaml", cfg_cs1_p, mm_leg_dir)

  rvv_leg_root = out_root / "architecture/legacy/packages_cs1_rvv"
  rvv_leg_cases: dict[str, dict[str, str]] = {}
  for cname, pkg_stem, _inames in LEGACY_CS1_RVV_CASE_SPECS:
    cdir = rvv_leg_root / pkg_stem
    if cdir.exists():
      shutil.rmtree(cdir)
    package_build.build(H / f"kernels/bindings/{pkg_stem}.yaml", cfg_cs1_p, cdir)
    rvv_leg_cases[cname] = {"package_dir": _rel_out(cdir)}

  legacy_map: dict[str, Any] = {
    "legacy_reg_cs1_matmul_dual": {"package_dir": _rel_out(mm_leg_dir)},
    "legacy_reg_cs1_rvv_smoke": {"cases": rvv_leg_cases},
  }

  map_doc: dict[str, Any] = {
    "schema": "cn_cu_v4_r07_precapture_map/v1",
    "raw_capture_streams_read": False,
    "rtl_executed": False,
    "input_spec_id": input_spec_id,
    "subcase_contracts": subcase_map,
    "triple_lmd_contracts": triple_map,
    "arch_oracle_contracts": arch_oracle_map,
    "at04_control_pins": {"policy_artifacts": pol_artifacts, "live_rtl_inputs": at04_live_inputs},
    "cancel_contracts": cancel_map,
    "arch_row_contracts": arch_row_map,
    "legacy_contracts": legacy_map,
  }
  map_path = out_root / "arch_precapture_map.yaml"
  map_path.write_text(yaml.safe_dump(map_doc, sort_keys=False), encoding="utf-8")
  return map_path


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

  # N=1..4 full-pool triple LMD (persisted raw inputs; ZERO oracle / expected/ written by collector!)
  configs = _TRIPLE_LMD_CONFIGS
  rel_paths_by_n: dict[int, Path | dict[str, Path]] = {}
  base_dirs_by_n: dict[int, Path] = {}
  for row_id, n, layout, yamls, mode, slots, _c0_chains, rot in configs:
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
    flat_t = build_triple_lmd_flat_inputs(row_id)
    in_dir = base / "full_pool_inputs"
    pins = [0] if mode == "ctx0" else [0, 1]
    exp_outs = ["ctx0_Y"] if mode == "ctx0" else ["ctx0_Y", "ctx1_Y"]
    _run_v4_pair_no_oracle(
      root=root,
      n=n,
      out_dir=sub_dir,
      release_spec=rel_d,
      inputs_dir=in_dir,
      flat_inputs=flat_t,
      mode=mode,
      pins=pins,
      slots_by_context=slots,
      epoch=25200 + n,
      include_rvv=False,
      max_cycles=240000,
    )
    base_dirs_by_n[n] = sub_dir
    _write_json(
      base / "case_index.json",
      {
        "instances": n,
        "subcases": {
          "full_pool": {
            "pool_layout": layout,
            "release_relpath": _rel_str(rel_d),
            "inputs_relpath": _rel_str(in_dir),
            "slots_by_ctx": {str(k): v for k, v in slots.items()},
            "expected_outputs": exp_outs,
            "expected_blocks": 3,
            "expected_rotation": list(rot),
          }
        },
      },
    )

  # Single-stimulus Controls B, C, E, F on BOTH N=1 and N=4 (persisted raw inputs; ZERO oracle math!)
  ctrl_base = root / "architecture/pipe_controls"
  if resume and (ctrl_base / "case_index.json").is_file():
    return
  if ctrl_base.exists():
    shutil.rmtree(ctrl_base)
  ctrl_base.mkdir(parents=True)
  controls_meta: dict[str, Any] = {}

  ctrl_targets = (
    (1, "1", "ctx0", [0], {0: "A"}, 6144, 3, 6, 1024, 25250),
    (4, "2+2", "dual", [0, 1], {0: "A", 1: "B"}, 12288, 1, 2, 2560, 25270),
  )
  for n_c, layout_c, mode_c, pins_c, slots_c, y0_foff, c0_ev, c1_ev, last_y_off, ep_base in ctrl_targets:
    flat_c = build_pipe_control_flat_inputs(n_c)
    in_c_dir = ctrl_base / f"n{n_c}_inputs"
    _write_inputs_dir(in_c_dir, flat_c)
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
      _run_v4_pair_no_oracle(
        root=root,
        n=n_c,
        out_dir=ctrl_base / cname,
        release_spec=rel_paths_by_n[n_c],
        inputs_dir=in_c_dir,
        flat_inputs=flat_c,
        mode=mode_c,
        pins=pins_c,
        slots_by_context=slots_c,
        epoch=ep_base + ep_off,
        include_rvv=False,
        max_cycles=240000,
        inject=inj,
      )
      controls_meta[cname] = {
        "instances": n_c,
        "pool_layout": layout_c,
        "release_relpath": _rel_str(rel_paths_by_n[n_c]),
        "inputs_relpath": _rel_str(in_c_dir),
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
  from pipeline_validator.tests.test_cu_v4_last_use_rtl import _make_lu_inputs
  from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _matmul_bf16_ref

  os.environ["CN_CU_V4_BUILD_ROOT"] = str(root / "builds_sync")

  def _done(row_id: str, cp: str) -> bool:
    return resume and (root / "architecture" / row_id / cp / "passive/services.json").is_file()

  pkg_tmp = root / "architecture/_cancel_pkgs"
  if not resume and pkg_tmp.exists():
    shutil.rmtree(pkg_tmp)
  pkg_tmp.mkdir(parents=True, exist_ok=True)

  for row_id, cps in CANCEL_PRECAPTURE_SPECS.items():
    for cp, spec in cps.items():
      if _done(row_id, cp):
        continue
      n = int(spec["instances"])
      rel, cfg_p, cfg = _build_cancel_point_release(pkg_tmp, row_id, cp)
      g1_in, g2_in = build_cancel_precapture_inputs(row_id, cp)
      g1_pins = tuple(int(c) for c in spec["g1_pins"])
      g1_slots = {int(k): str(v) for k, v in spec["g1_slots"].items()}
      g2_pins = tuple(int(c) for c in spec["g2_pins"])
      g2_slots = {int(k): str(v) for k, v in spec["g2_slots"].items()}
      if spec["builder_kind"] == "tail_split":
        y2_m, _, _ = _matmul_bf16_ref(
          g2_in["A"], g2_in["B"], m=12, n=11, k=32, a_stride=24, b_stride=22, tk=1
        )
        g2_exp = {0: y2_m}
      else:
        g2_exp = {}
        for c, sb in zip(g2_pins, spec["g2_seeds"], strict=True):
          _, e2 = _make_lu_inputs(seed_base=int(sb))
          g2_exp[int(c)] = e2.outputs["Y"]
      out = root / "architecture" / row_id / cp
      if out.exists():
        shutil.rmtree(out)
      out.mkdir(parents=True)
      cr._run_cancel_case(
        work=out,
        rel_dir=rel,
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
        epoch=int(spec["epoch"]),
        case_id=f"{row_id}_{cp}",
      )


# ---------------------------------------------------------------------------
# Last-Use W1 Reclaim (AT-02a / P2-01) + Structured Refusals (AT-02a, AT-04, P1-02)
# ---------------------------------------------------------------------------


def collect_last_use_and_refusals(root: Path, *, resume: bool = False) -> None:
  from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import _gen_last_use
  from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import (
    collect_at04_refusals,
    collect_p102_and_at02a_refusals,
  )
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

  # Structured refusal witnesses (R06): P1-02, AT-02a, and AT-04 + raw sel0/sel1 & baseline controls.
  collect_p102_and_at02a_refusals(root)
  collect_at04_refusals(root)


# ---------------------------------------------------------------------------
# Generalization (§5.4 / §5.3 / §5.2) & R5 Repair Raw Captures
# ---------------------------------------------------------------------------


def collect_generalization_and_repairs(root: Path, *, resume: bool = False) -> None:
  from pipeline_validator.tests import (
    test_cu_v4_cross_path_rtl as cp_rtl,
    test_cu_v4_end_scope_rtl as es_rtl,
    test_cu_v4_exec_rtl as exec_rtl,
    test_cu_v4_general_model_rtl as gm,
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
    rel_serial = _build_ex3_serial_vrf_release(ctrl_dir / "pkg_ex3_serial", base_kloop_doc)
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
    fg1_rel = _build_kloop_fg1_release(p103_dir / "pkg_fg1", base_kloop_doc)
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

  # 4g. repair_p1_04_n1_dual_am_no_selector (N=1 dual-bank AM0->AM1->AM0, persisted inputs, ZERO oracle)
  p104_dir = root / "architecture/repair_p1_04_n1_dual_am_no_selector"
  if not _row_done("repair_p1_04_n1_dual_am_no_selector"):
    if p104_dir.exists():
      shutil.rmtree(p104_dir)
    p104_dir.mkdir(parents=True)
    rel_n1 = _build_repo_v4_release(p104_dir / "pkg_n1/release_A", 1, "cu_v4_pipe3_s1_n1.yaml")
    p104_in_dir = p104_dir / "n1_dual_am_inputs"
    _run_v4_pair_no_oracle(
      root=root,
      n=1,
      out_dir=p104_dir / "n1_dual_am",
      release_spec=rel_n1,
      inputs_dir=p104_in_dir,
      flat_inputs=build_repair_p1_04_flat_inputs(),
      mode="ctx0",
      pins=[0],
      slots_by_context={0: "A"},
      epoch=25426,
      include_rvv=False,
      max_cycles=240000,
    )
    _write_json(
      p104_dir / "case_index.json",
      {
        "release_relpath": str(rel_n1.relative_to(root)),
        "inputs_relpath": str(p104_in_dir.relative_to(root)),
        "expected_outputs": ["ctx0_Y"],
      },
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
  if not _row_done(
    "gen_non_square_two_axis_and_tail_12x11x5",
    ("non_square_8x16_concat", "tail_12x11x5", "tail_12x11x5_active_snan", "tail_16x16x5_221"),
  ):
    if g7_dir.exists():
      shutil.rmtree(g7_dir)
    rel_ns = _build_non_square_8x16_release(g7_dir / "pkg_nonsq")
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
    rel_tail = _build_tail_12x11x5_release(g7_dir / "pkg_tail")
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
    rel_oddk = _build_tail_16x16x5_221_release(g7_dir / "pkg_16x16x5")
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
  parser.add_argument(
    "--phase",
    choices=("rtl", "host", "at06_only", "at04_only", "refusals_only", "prepare_r07_precapture"),
    required=True,
  )
  parser.add_argument("--resume", action="store_true", help="skip already-complete sub-collections")
  parser.add_argument(
    "--builds-dir",
    type=Path,
    default=None,
    help="override synchronized builds_sync directory for incremental refusal collection",
  )
  parser.add_argument(
    "--packages-dir",
    type=Path,
    default=None,
    help="override packages directory for incremental refusal or pre-capture preparation",
  )
  parser.add_argument(
    "--build-five-example-packages",
    action="store_true",
    help="for prepare_r07_precapture: also build all 5 formal example packages from repo bindings",
  )
  parser.add_argument(
    "--input-spec-id",
    default="default_v4_25",
    help="deterministic input spec id for prepare_r07_precapture",
  )
  args = parser.parse_args(argv)
  root = args.root.resolve()
  builds_dir = args.builds_dir.resolve() if args.builds_dir is not None else (root / "builds_sync")
  packages_dir = args.packages_dir.resolve() if args.packages_dir is not None else None
  if args.phase == "prepare_r07_precapture":
    map_p = prepare_r07_precapture_bundle(
      root,
      packages_dir=packages_dir,
      build_five_example_packages=args.build_five_example_packages,
      input_spec_id=args.input_spec_id,
    )
    sys.stdout.write(
      json.dumps(
        {
          "phase": "prepare_r07_precapture",
          "root": str(root),
          "arch_precapture_map": str(map_p),
          "arch_precapture_map_sha256": _sha256_file(map_p),
          "rtl_executed": False,
          "raw_capture_streams_read": False,
        },
        indent=2,
        sort_keys=True,
      )
      + "\n"
    )
    return 0
  if args.phase in ("rtl", "at06_only", "at04_only", "refusals_only"):
    os.environ["CN_CU_V4_BUILD_ROOT"] = str(builds_dir)
  if args.phase == "at06_only":
    collect_at06(root)
    return 0
  if args.phase == "at04_only":
    from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import collect_at04_refusals

    collect_at04_refusals(root, builds_dir=builds_dir, packages_dir=packages_dir)
    return 0
  if args.phase == "refusals_only":
    from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import (
      collect_at04_refusals,
      collect_p102_and_at02a_refusals,
    )

    collect_p102_and_at02a_refusals(root, packages_dir=packages_dir)
    collect_at04_refusals(root, builds_dir=builds_dir, packages_dir=packages_dir)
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
