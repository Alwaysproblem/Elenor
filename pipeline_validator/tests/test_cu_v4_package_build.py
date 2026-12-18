"""Card V4-05 acceptance: dual-slot v4 build, ELF PC-window extraction, N=1 disambiguation,
O(1) VRF/PRELOAD first_group & last_use plans, and rehashed/single-slot/fake-v4 rejections."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import shutil
import struct
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.execution_ir import GlobalBinding
from pipeline_validator.package import (
  PackageError,
  encode,
  load_file,
  load_text,
  package_hash,
  seal,
  verify,
  verify_image,
)
from pipeline_validator.package.binding_ir import H, canonical
from pipeline_validator.package.cu_frame import check_v4_frame_views
from pipeline_validator.package.cu_operand import (
  operand_moves,
  operand_stream,
  v4_operand_group,
  v4_operand_plan,
)
from pipeline_validator.package.cu_operation import (
  ChainBinding,
  MatrixParent,
  OperationSelector,
  PhaseGrant,
  last_use_plan,
)
from pipeline_validator.package.cu_policy_contract import (
  V4_SCHEMA,
  V4_SEAL_SHA256,
  validate_v4_policy,
)
from pipeline_validator.package.cu_progress import V4_VERSION, report_digest
from pipeline_validator.package.seal import elf_exec_symbols
from pipeline_validator.package.slot_freeze import freeze_digest, verify_slot_freeze

CU_N1 = H / "configs/cu_c2_n1.yaml"
CU_N4 = H / "configs/cu_c2_n4.yaml"
CU_RVV = H / "configs/cu_c2_n3_rvv.yaml"


def _cfg(path: Path) -> dict[str, Any]:
  return yaml.safe_load(path.read_bytes())


def _load_release_slot(root: Path, config_path: Path, slot: str = "A") -> tuple[dict, dict[str, Any]]:
  side = root / slot
  index = yaml.safe_load((root / "release.yaml").read_bytes())
  args: dict[str, Any] = {
    "compiled_text": (side / "compiled_program.json").read_text(),
    "image_bytes": (side / "image.elf").read_bytes(),
    "target": _cfg(config_path),
    "hw": HardwareConfig(),
    "sim": SimConfig(fidelity="runtime"),
    "actual_bindings": {n: GlobalBinding(name=n, **v) for n, v in index["launch_bindings"].items()},
    "slot_freeze": json.loads((root / "slot_freeze.json").read_bytes()),
  }
  return json.loads((side / "package.json").read_bytes()), args


def _renew_index(package: dict, freeze: dict) -> None:
  slot = package["binding_manifest"]["kernels"][0]["linked_slot"]["slot"]
  package["package_hash"] = package_hash(package)
  freeze["packages"][slot]["package_hash"] = package["package_hash"]


def _repin_image(package: dict, args: dict[str, Any]) -> None:
  slot = package["binding_manifest"]["kernels"][0]["linked_slot"]["slot"]
  digest = hashlib.sha256(args["image_bytes"]).hexdigest()
  package["image"]["bytes_sha256"] = digest
  package["binding_manifest"]["kernels"][0]["linked_slot"]["image_sha256"] = digest
  next(r for r in args["slot_freeze"]["slots"] if r["name"] == slot)["image_sha256"] = digest
  args["slot_freeze"]["packages"][slot]["image_sha256"] = digest
  package["binding_manifest"]["kernels"][0]["linked_slot"]["freeze_sha256"] = freeze_digest(
    args["slot_freeze"]
  )


def _replace_text(package: dict, args: dict[str, Any], new_text: bytes) -> None:
  old = bytes(verify_image(package, args["image_bytes"]))
  assert len(new_text) == len(old)
  pos = args["image_bytes"].index(old)
  args["image_bytes"] = args["image_bytes"][:pos] + new_text + args["image_bytes"][pos + len(old) :]
  _repin_image(package, args)


def _reload_both(root: Path, config_path: Path) -> dict[str, Any]:
  target = _cfg(config_path)
  index = yaml.safe_load((root / "release.yaml").read_bytes())
  freeze = json.loads((root / "slot_freeze.json").read_bytes())
  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  bindings = {n: GlobalBinding(name=n, **v) for n, v in index["launch_bindings"].items()}
  loaded = {}
  for slot in ("A", "B"):
    side = root / slot
    loaded[slot] = load_file(
      side / "package.json",
      compiled_path=side / "compiled_program.json",
      hw=hw,
      sim=sim,
      actual_bindings=bindings,
      image_path=side / "image.elf",
      target=target,
      slot_freeze=freeze,
    )
  verify_slot_freeze(freeze, loaded)
  return loaded


@pytest.fixture
def private_cu_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
  monkeypatch.syspath_prepend(str(H / "scripts/lib"))
  builder = importlib.import_module("cu_kernel_build")
  lib = tmp_path / "lib"
  source = lib / "cu"
  shutil.copytree(builder.LIB / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(builder.LIB / filename, lib / filename)
  monkeypatch.setattr(builder, "LIB", lib)
  return builder, source


# ---------------------------------------------------------------------------
# Minimal MLIR / Assembly / Binding Factories (real RV32 clang + ld.bfd)
# ---------------------------------------------------------------------------


def _pow_mlir(reserved_bytes: int = 3072, extra_alloc: str = "") -> str:
  return f"""builtin.module {{
  tile.program @v4_pow(%task : !nest.task, %xx : !nest.l2_buffer<8xbf16>,
      %yy : !nest.l2_buffer<8xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = {reserved_bytes}> {{
    %xv = tile.subview %xx offsets = [0] sizes = [8] strides = [1] : !nest.l2_view<8xbf16>
    %yv = tile.subview %yy offsets = [0] sizes = [8] strides = [1] : !nest.l2_view<8xbf16>
    %x = tile.alloc shape = [8] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8xbf16>
    %y = tile.alloc shape = [8] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8xbf16>
    %wide = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
{extra_alloc}    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @v4_pow_ctx(%X : !nest.global_memref<8xbf16>,
      %Y : !nest.global_memref<8xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 4096, requested_contexts_per_tile = 1> {{
    %gx = nest.subview %X offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xbf16>
    %gy = nest.subview %Y offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [8] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [8] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8xbf16>
    %px = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_pow l1_mode = 0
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


def _pow_asm(entry: str = "v4_pow", extra_before_ret: str = "", extra_at_start: str = "") -> str:
  return f"""#include "cn_csrs.inc"
#include "cu_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl {entry}
.globl _start
_start:
{entry}:
{extra_at_start}  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  CN_SIGNAL_PHASE 0
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,8
.Lw:
  lhu t4,0(t0)
  slli t4,t4,16
  sw t4,0(t1)
  addi t0,t0,2
  addi t1,t1,4
  addi t3,t3,-1
  bne t3,x0,.Lw
  li t1,2048
  add t1,a0,t1
  li t2,1024
  add t2,a0,t2
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v4,(t1)
  vfmul.vv v4,v4,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v8,v4
  vse16.v v8,(t2)
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
{extra_before_ret}  CN_TASK_RET
"""


def _pow_binding(target_name: str = "cu_c2_n4", stem: str = "v4_pow") -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": stem,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target_name,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-POW-TEST",
      "kernel_version": 1,
      "source_node": "v4_pow_0",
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
          "shape": [8],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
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
            "byte_length": 16,
            "event": 1,
          },
        ],
        "events": [{"after": []}, {"after": [0]}],
        "operations": [],
        "views": [
          {"offset": 0, "byte_length": 16, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 16, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 32, "readable": True, "writable": True},
        ],
        "chains": [],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 16,
            "dtype": "bf16",
            "shape": [8],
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
            "byte_length": 16,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [8],
            "value_id": 3,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }


def _ex5_mlir() -> str:
  return """builtin.module {
  tile.program @v4_ex5(%task : !nest.task,
      %aa : !nest.l2_buffer<2x16xbf16>,
      %bb : !nest.l2_buffer<4x16xbf16>,
      %dd : !nest.l2_buffer<32x16xbf16>,
      %ww : !nest.l2_buffer<64x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 10240> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.l2_view<2x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [4, 16] strides = [1, 1] : !nest.l2_view<4x16xbf16>
    %dv = tile.subview %dd offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %wv = tile.subview %ww offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.l2_view<64x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %b = tile.alloc shape = [4, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<4x16xbf16>
    %d = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %w = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %c = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %t = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %tk = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    %ed = tile.load.async %dv into %d : !tile.event<"load_d">
    tile.await %ed
    %ew = tile.load.async %wv into %w : !tile.event<"load_w">
    tile.await %ew
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @v4_ex5_ctx(
      %A : !nest.global_memref<2x16xbf16>,
      %B : !nest.global_memref<4x16xbf16>,
      %D : !nest.global_memref<32x16xbf16>,
      %W : !nest.global_memref<64x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.global_view<2x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [4, 16] strides = [1, 1] : !nest.global_view<4x16xbf16>
    %gd = nest.subview %D offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gw = nest.subview %W offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.global_view<64x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [2, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [4, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<4x16xbf16>
    %d = nest.alloc slot = "d" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %w = nest.alloc slot = "w" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %pd = nest.dma.prefetch.async %gd into %d : !nest.event<"prefetch_d">
    %pw = nest.dma.prefetch.async %gw into %w : !nest.event<"prefetch_w">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_ex5 l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %d, %w, %y) ins(%a, %b, %d, %w) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb, %pd, %pw) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    nest.release %d depends_on(%pd, %released)
    nest.release %w depends_on(%pw, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""


def _ex5_asm(*, stage2_preload: bool) -> str:
  # Frame layout:
  # A=0:64, B=1024:128, D=2048:1024, W=3072:2048, Y=5120:1024, C=6144:1024, T=7168:1024, TK=8192:1024
  stage2_block = """
.macro STAGE2_CHAIN c_act, c_ord, w_off, y_off, op_b, use_markers
  CU_SUBMIT \\c_act
  CU_ACC_MODE
  CU_SELECT \\op_b
  VTZERO 0
  li t0,8192
  add t0,a0,t0
  li t1,\\w_off
  add t1,a0,t1
  li t3,16
.Ls2k_\\@:
  CN_VSET_E16_M2 16
  .if \\use_markers
__cn_load_a_begin_\\c_ord:
  .endif
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  .if \\use_markers
__cn_load_a_end_\\c_ord:
  .endif
  addi t0,t0,32
  .if \\use_markers
__cn_load_b_begin_\\c_ord:
  .endif
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  .if \\use_markers
__cn_load_b_end_\\c_ord:
  .endif
  addi t1,t1,32
  CU_TK2_MODE 16
  CU_SELECT (\\op_b+1)
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Ls2k_\\@
  CU_CLOSE \\c_ord,(\\op_b+2),\\y_off
.endm
"""
  mk = 1 if stage2_preload else 0
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
{stage2_block}
.section .text._start,"ax",@progbits
.option norvc
.globl v4_ex5
.globl _start
_start:
v4_ex5:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 4
  CN_WAIT 4

  /* Stage 1 Chain 0 (A=0:64, B0=1024:64 -> C0=6144:512) */
  CU_SUBMIT 5
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_CLOSE 0,2,6144

  /* Stage 1 Chain 1 (A=0:64, B1=1088:64 -> C1=6656:512) */
  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 3
  VTZERO 0
  mv t0,a0
  li t1,1088
  add t1,a0,t1
  CN_VSET_E16_M2 16
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
  CU_TK2_MODE 16
  CU_SELECT 4
  VTFMM_ALT 0,8,16
  CU_CLOSE 1,5,6656
  CN_WAIT 5
  CN_WAIT 6

  /* RVV Add: T[7168:1024] = N(W(C[6144:1024]) + W(D[2048:1024])) using general vzext.vf2+vsll.vi */
  li t0,6144
  add t0,a0,t0
  li t1,2048
  add t1,a0,t1
  li t2,7168
  add t2,a0,t2
  li t3,64
.Ladd:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vle16.v v1,(t1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vzext.vf2 v4,v1
  vsll.vi v2,v2,16
  vsll.vi v4,v4,16
  vfadd.vv v6,v2,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v10,v6
  vse16.v v10,(t2)
  addi t0,t0,16
  addi t1,t1,16
  addi t2,t2,16
  addi t3,t3,-1
  bne t3,x0,.Ladd

  /* Scalar transpose T -> TK[8192:1024] */
  .irp blk,0,1
    li t0,7168+512*\\blk
    add t0,a0,t0
    li t1,8192+512*\\blk
    add t1,a0,t1
    li t3,16
.Ltr\\blk:
    .irp col,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
      lhu t4,2*\\col(t0)
      sh t4,32*\\col(t1)
    .endr
    addi t0,t0,32
    addi t1,t1,2
    addi t3,t3,-1
    bne t3,x0,.Ltr\\blk
  .endr

  /* Phase 1: open 2 instances for Stage 2 Chains 2 & 3 */
  CU_SUBMIT 7
  CN_WAIT 7
  STAGE2_CHAIN 8,2,3072,5120,6,{mk}
  STAGE2_CHAIN 9,3,4096,5632,9,{mk}
  CN_WAIT 8
  CN_WAIT 9
  CU_FINISH 10
"""


def _ex5_binding(*, stage2_preload: bool) -> dict[str, Any]:
  c2: dict[str, Any] = {
    "phase": 1,
    "source": "preload" if stage2_preload else "vrf",
    "family": "reference",
    "m": 16,
    "n": 16,
    "k": 32,
    "m_mask": 0xFFFF,
    "n_mask": 0xFFFF,
  }
  c3 = dict(c2)
  if stage2_preload:
    # Intentionally omit load_a/b_begin/end so cu_kernel_build extracts them per-slot from ELF symbols!
    c2.update(
      slice_k=32,
      first_group=0,
      a_view=7,
      b_view=3,
      a_offset=0,
      b_offset=0,
      a_stride=32,
      b_stride=32,
      a_ref=7,
      b_ref=3,
    )
    c3.update(
      slice_k=32,
      first_group=1,
      a_view=7,
      b_view=3,
      a_offset=0,
      b_offset=1024,
      a_stride=32,
      b_stride=32,
      a_ref=7,
      b_ref=3,
    )
  return {
    "schema": "cn_binding/v1",
    "kernel": "v4_ex5",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-EX5-TEST",
      "kernel_version": 1,
      "source_node": "v4_ex5_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [2, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [4, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "d",
          "external": "D",
          "actual_view": "l1:2",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "w",
          "external": "W",
          "actual_view": "l1:3",
          "shape": [64, 16],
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
          "actual_view": "l1:4",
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
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 64,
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
            "byte_length": 1024,
            "event": 2,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 3,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 2048,
            "event": 3,
          },
          {"kind": "phase", "instances": 2, "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 6},
          {"kind": "phase", "instances": 2, "event": 7},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 8},
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 9},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 4,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 5120,
            "byte_length": 1024,
            "event": 10,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [4]},
          {"after": [4]},
          {"after": [2, 3, 5, 6]},
          {"after": [7]},
          {"after": [7]},
          {"after": [8, 9]},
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
          {"chain": 3, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 3, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 3, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 64, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 128, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 5120, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 7168, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 2,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
          },
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 2,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
          },
          c2,
          c3,
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 64,
            "dtype": "bf16",
            "shape": [2, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 64,
            "dtype": "bf16",
            "shape": [2, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 64,
            "byte_length": 64,
            "dtype": "bf16",
            "shape": [2, 16],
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
            "binding": 2,
            "offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
          {
            "op": "binding_in",
            "binding": 3,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 3,
            "offset": 1024,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [7]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [9]},
          {"op": "widen_bf16_fp32", "in": [8]},
          {"op": "widen_bf16_fp32", "in": [3]},
          {"op": "fadd", "in": [11, 12]},
          {"op": "narrow_rne", "in": [13]},
          {"op": "widen_bf16_fp32", "in": [10]},
          {"op": "widen_bf16_fp32", "in": [4]},
          {"op": "fadd", "in": [15, 16]},
          {"op": "narrow_rne", "in": [17]},
          {"op": "transpose", "in": [14]},
          {"op": "transpose", "in": [18]},
          {"op": "concat", "in": [19, 20], "axis": 0},
          {"op": "chain_acc", "chain": 2, "occurrence": 0},
          {"op": "narrow_rne", "in": [22]},
          {"op": "chain_acc", "chain": 3, "occurrence": 0},
          {"op": "narrow_rne", "in": [24]},
        ],
        "chain_inputs": [
          {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
          {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
          {"a": 21, "b": 5, "a_src": "local", "b_src": "external"},
          {"a": 21, "b": 6, "a_src": "local", "b_src": "external"},
        ],
        "outputs": [
          {
            "binding": 4,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 23,
          },
          {
            "binding": 4,
            "l2_offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 25,
          },
        ],
        "last_use": {"mode": "final_matrix_wait", "final_phase": 1, "wait_events": [8, 9]},
      },
    },
  }


def _n1_dual_bank_mlir() -> str:
  # Contiguous A [0, 1024) input, B [1024, 3072) input, Y [3072, 4096) output -> ZERO gaps!
  return """builtin.module {
  tile.program @v4_n1_dual(%task : !nest.task,
      %aa : !nest.l2_buffer<32x16xbf16>,
      %bb : !nest.l2_buffer<64x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 4096> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.l2_view<64x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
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
  }
  nest.context @v4_n1_dual_ctx(
      %A : !nest.global_memref<32x16xbf16>,
      %B : !nest.global_memref<64x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.global_view<64x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_n1_dual l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""


def _n1_dual_bank_asm() -> str:
  return """#include "cu_fuse.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl v4_n1_dual
.globl _start
_start:
v4_n1_dual:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 2
  CN_WAIT 2
  /* Open both banks (chain 0 = bank 0, chain 1 = bank 1) without SELECT CSR! */
  CU_SUBMIT 3
  CU_SUBMIT 4

  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
__cn_op_begin_1:
  VTZERO 0
__cn_op_end_1:

  /* Chain 0 MAC loop */
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  li t3,16
.Lmac0:
  vle16.v v8,(t0)
  addi t2,t0,32
  vle16.v v12,(t2)
  vle16.v v16,(t1)
  addi t2,t1,32
  vle16.v v20,(t2)
__cn_op_begin_2:
  VTFMM_ALT 0,8,16
__cn_op_end_2:
  addi t0,t0,64
  addi t1,t1,64
  addi t3,t3,-1
  bne t3,x0,.Lmac0

  /* Chain 1 MAC loop (separate PC window!) */
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,16
.Lmac1:
  vle16.v v8,(t0)
  addi t2,t0,32
  vle16.v v12,(t2)
  vle16.v v16,(t1)
  addi t2,t1,32
  vle16.v v20,(t2)
__cn_op_begin_3:
  VTFMM_ALT 0,8,16
__cn_op_end_3:
  addi t0,t0,64
  addi t1,t1,64
  addi t3,t3,-1
  bne t3,x0,.Lmac1
  CN_SIGNAL_PHASE 0

  /* Drain Chain 0 -> Y[3072:512] */
  li t1,3072
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr0:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
__cn_op_begin_4:
  VTMV_V_T 4,RX_T0
__cn_op_end_4:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0

  /* Drain Chain 1 -> Y[3584:512] */
  li t1,3584
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr1:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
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
  CN_WAIT 3
  CN_WAIT 4
  CU_FINISH 5
"""


def _n1_dual_bank_binding() -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": "v4_n1_dual",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-N1-DUAL-TEST",
      "kernel_version": 1,
      "source_node": "v4_n1_dual_0",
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
          "shape": [64, 16],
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
            "byte_length": 2048,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 4},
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
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
        ],
        # Single contiguous cross-kind whole-Frame view matching R6 vector n1_dual_am_no_selector!
        "views": [{"offset": 0, "byte_length": 4096, "readable": True, "writable": True}],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
          },
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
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
            "offset": 1024,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [5]},
        ],
        "chain_inputs": [
          {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
          {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 4,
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


def _interleaved_preload_mlir() -> str:
  # K=64 (2 slices of 32), shared A=2048B [0,2048), B=4096B [2048,6144), Y=1024B [6144,7168).
  return """builtin.module {
  tile.program @v4_interleaved(%task : !nest.task,
      %aa : !nest.l2_buffer<64x16xbf16>,
      %bb : !nest.l2_buffer<128x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 8192> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.l2_view<64x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [128, 16] strides = [1, 1] : !nest.l2_view<128x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %b = tile.alloc shape = [128, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<128x16xbf16>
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
  }
  nest.context @v4_interleaved_ctx(
      %A : !nest.global_memref<64x16xbf16>,
      %B : !nest.global_memref<128x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [64, 16] strides = [1, 1] : !nest.global_view<64x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [128, 16] strides = [1, 1]
      : !nest.global_view<128x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [128, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<128x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_interleaved l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""


def _interleaved_preload_asm() -> str:
  # Ex3-style interleaved 2-chain preload with ELF markers bracketing vle16.v + trailing VTFMM trimmed.
  return """#include "cu_fuse.inc"
#include "cu_multi.inc"
CU_OPEN v4_interleaved,4
  mv t0,a0
  li t1,2048
  add t1,a0,t1
  mv a1,a0
  li a2,4096
  add a2,a0,a2
  li t3,32
.Lk64:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  CU_LOAD_TK2 t0,v8,v12
__cn_load_a_end_0:
__cn_load_b_begin_1:
  CU_LOAD_TK2 a2,v16,v20
__cn_load_b_end_1:
__cn_load_b_begin_0:
  CU_LOAD_TK2 t1,v16,v20
  CU_TK2_MODE 16
  CU_SELECT 2
  VTFMM_ALT 0,8,16
__cn_load_b_end_0:
  CN_VSET_E16_M2 16
__cn_load_a_begin_1:
  CU_LOAD_TK2 a1,v8,v12
  CU_TK2_MODE 16
  CU_SELECT 3
  VTFMM_ALT 0,8,16
__cn_load_a_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lk64
  CN_SIGNAL_PHASE 0
  CU_CLOSE 0,4,6144
  CU_CLOSE 1,5,6656
  CN_WAIT 3
  CN_WAIT 4
  CU_FINISH 5
"""


def _interleaved_preload_binding() -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": "v4_interleaved",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-INTERLEAVED-TEST",
      "kernel_version": 1,
      "source_node": "v4_interleaved_0",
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
          "shape": [128, 16],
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
            "carrier": "static_index",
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
            "byte_length": 4096,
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
            "frame_offset": 6144,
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
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 4096, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 64,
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
            "k": 64,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 1,
            "a_view": 0,
            "b_view": 1,
            "a_offset": 0,
            "b_offset": 2048,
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
            "byte_length": 2048,
            "dtype": "bf16",
            "shape": [64, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 2048,
            "dtype": "bf16",
            "shape": [64, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 2048,
            "byte_length": 2048,
            "dtype": "bf16",
            "shape": [64, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [5]},
        ],
        "chain_inputs": [
          {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
          {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 4,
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
        "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3, 4]},
      },
    },
  }


def _select_v4_binding() -> dict[str, Any]:
  # Reuses existing cu_range_select.{mlir,S} under cn_cu_setup_policy/v4 (path_count == 2)!
  return {
    "schema": "cn_binding/v1",
    "kernel": "cu_range_select",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-SELECT-TEST",
      "kernel_version": 1,
      "source_node": "v4_select_0",
      "ins": [
        {
          "handle": "s",
          "external": "S",
          "actual_view": "l1:0",
          "shape": [16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "x",
          "external": "X",
          "actual_view": "l1:1",
          "shape": [32],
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
          "shape": [16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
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
          {"offset": 0, "byte_length": 32, "readable": True, "writable": True},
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
            "shape": [16],
            "layout": "vector_1d",
            "selector_binding": 0,
            "selector_offset": 2,
          }
        ],
        "chain_inputs": [],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 32,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [16],
            "value_id": 0,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }


# ---------------------------------------------------------------------------
# 1. Dual-Slot Vector-Only Build, Reload, and Identity Checks
# ---------------------------------------------------------------------------


def test_v4_vector_only_pow_dual_slot_build_and_reload(tmp_path: Path, private_cu_library) -> None:
  builder, source = private_cu_library
  (source / "v4_pow.mlir").write_text(_pow_mlir())
  (source / "v4_pow.S").write_text(_pow_asm())
  out = tmp_path / "pow_release"
  report = builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), out)
  assert report["reload_identical"] is True
  loaded = _reload_both(out, CU_N4)

  proof_hashes = set()
  pkg_hashes = set()
  for slot in ("A", "B"):
    pkg = loaded[slot]
    raw = pkg.to_dict()
    (kernel,) = raw["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    assert policy["schema"] == V4_SCHEMA
    assert not operand_stream(policy)
    assert v4_operand_plan(policy) == {"has_preload": False, "chains": [], "source_locks": []}
    assert last_use_plan(policy) == {
      "mode": "none",
      "enable": 0,
      "final_phase": 0,
      "wait_events": (),
      "wait_mask": 0,
      "phase_chains": (),
    }
    proof = json.loads((out / slot / "cu_progress.json").read_bytes())
    assert proof["version"] == V4_VERSION
    assert proof["interface_seal_sha256"] == V4_SEAL_SHA256
    assert proof["linked_slot"] == kernel["linked_slot"]
    assert proof["linked_slot"]["slot"] == slot
    assert proof["path_count"] == 1
    assert kernel["cu_progress"] == {"version": V4_VERSION, "sha256": report_digest(proof)}
    proof_hashes.add(kernel["cu_progress"]["sha256"])
    pkg_hashes.add(pkg.package_hash)
  assert len(proof_hashes) == 2
  assert len(pkg_hashes) == 2


# ---------------------------------------------------------------------------
# 2. Ex5 Two-Phase VRF & Local-PRELOAD (Symbol-Derived Windows & last_use)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage2_preload", [False, True])
def test_v4_ex5_two_phase_vrf_and_local_preload_symbol_windows_and_last_use(
  tmp_path: Path, private_cu_library, stage2_preload: bool
) -> None:
  builder, source = private_cu_library
  (source / "v4_ex5.mlir").write_text(_ex5_mlir())
  (source / "v4_ex5.S").write_text(_ex5_asm(stage2_preload=stage2_preload))
  out = tmp_path / f"ex5_{stage2_preload}"
  report = builder.build(_ex5_binding(stage2_preload=stage2_preload), _cfg(CU_N4), out)
  assert report["reload_identical"] is True
  loaded = _reload_both(out, CU_N4)

  for slot in ("A", "B"):
    (kernel,) = loaded[slot].to_dict()["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    assert operand_stream(policy) is stage2_preload
    plan = v4_operand_plan(policy)
    lu = last_use_plan(policy)
    assert lu == {
      "mode": "final_matrix_wait",
      "enable": 1,
      "final_phase": 1,
      "wait_events": (8, 9),
      "wait_mask": (1 << 8) | (1 << 9),
      "phase_chains": (2, 3),
    }
    proof = json.loads((out / slot / "cu_progress.json").read_bytes())
    assert proof["v4_value_proof"]["total_effective_macs"] == 17408
    if stage2_preload:
      local_locks = [lk for lk in plan["source_locks"] if lk["producer_kind"] == 1]
      assert len(local_locks) == 1 and local_locks[0]["expected_reads"] == 64
      c2_plan, c3_plan = plan["chains"][2], plan["chains"][3]
      assert (c2_plan["first_group"], c3_plan["first_group"]) == (0, 1)
      assert (c2_plan["a_src"], c2_plan["b_src"]) == ("local", "external")
      assert c2_plan["a_lock_id"] == c3_plan["a_lock_id"]
      assert c2_plan["load_a_window"][0] < c2_plan["load_a_window"][1]
      assert c3_plan["load_b_window"][0] < c3_plan["load_b_window"][1]
    else:
      assert plan["has_preload"] is False and plan["source_locks"] == []


# ---------------------------------------------------------------------------
# 3. Interleaved Ex3-Style Multi-Chain PRELOAD with ELF Symbols & first_group
# ---------------------------------------------------------------------------


def test_v4_interleaved_preload_symbols_first_group_on_n4(tmp_path: Path, private_cu_library) -> None:
  builder, source = private_cu_library
  (source / "v4_interleaved.mlir").write_text(_interleaved_preload_mlir())
  (source / "v4_interleaved.S").write_text(_interleaved_preload_asm())
  out = tmp_path / "interleaved_release"
  report = builder.build(_interleaved_preload_binding(), _cfg(CU_N4), out)
  assert report["reload_identical"] is True
  loaded = _reload_both(out, CU_N4)

  for slot in ("A", "B"):
    (kernel,) = loaded[slot].to_dict()["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    plan = v4_operand_plan(policy)
    assert plan["has_preload"] is True
    c0, c1 = plan["chains"]
    assert (c0["first_group"], c0["slice_count"], c0["last_group"]) == (0, 2, 1)
    assert (c1["first_group"], c1["slice_count"], c1["last_group"]) == (1, 2, 0)
    assert c0["a_lock_id"] == c1["a_lock_id"]
    proof = json.loads((out / slot / "cu_progress.json").read_bytes())
    slices = proof["operand_slices"]
    assert [(s["chain"], s["slice_index"], s["operand_group"]) for s in slices] == [
      (0, 0, 0),
      (1, 0, 1),
      (0, 1, 1),
      (1, 1, 0),
    ]


# ---------------------------------------------------------------------------
# 4. N=1 Dual-Bank without SELECT (P1-04), Cross-Kind Whole-Frame View,
#    Padding-Gap Refusal, and 12x11x5 Multi-Mode N=1 Disambiguation
# ---------------------------------------------------------------------------


def test_v4_n1_dual_bank_no_selector_cross_kind_view_and_12x11x5_multimode(
  tmp_path: Path, private_cu_library
) -> None:
  builder, source = private_cu_library
  (source / "v4_n1_dual.mlir").write_text(_n1_dual_bank_mlir())
  (source / "v4_n1_dual.S").write_text(_n1_dual_bank_asm())
  out = tmp_path / "n1_dual"
  report = builder.build(_n1_dual_bank_binding(), _cfg(CU_N1), out)
  assert report["reload_identical"] is True
  loaded = _reload_both(out, CU_N1)

  for slot in ("A", "B"):
    (kernel,) = loaded[slot].to_dict()["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    # Single contiguous cross-kind view [0, 4096) spanning input + output passed check_v4_frame_views!
    assert len(policy["views"]) == 1 and policy["views"][0]["byte_length"] == 4096
    # Operations for same (phase, step) on N=1 have strictly disjoint PC windows
    ops = policy["operations"]
    assert ops[0]["pc_end"] <= ops[1]["pc_begin"]
    assert ops[2]["pc_end"] <= ops[3]["pc_begin"]
    assert ops[4]["pc_end"] <= ops[5]["pc_begin"]

  # Negative: contiguous check rejects any view extending into an unallocated Frame padding gap
  gap_env = {
    "reserved_bytes": 4096,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": 1024},
      {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 512},
    ],
  }
  with pytest.raises(PackageError, match="CU_VIEW_RANGE"):
    check_v4_frame_views(
      gap_env,
      [{"offset": 0, "byte_length": 2560, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True}],
    )

  # N=1 12x11x5 multi-mode (BF16-MAC-TK2 + BF16-MAC-TK1): omitting __cn_op markers on duplicate
  # 'mac' step MUST fail with CU_N1_AMBIGUOUS_PARENT, while marking the two mac rows succeeds!
  tail_asm_base = """#include "cu_fuse.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl v4_tail_n1
.globl _start
_start:
v4_tail_n1:
  CU_BEGIN v4_tail_n1_body
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTZERO 0
  mv t0,a0
  li t1,1024
  add t1,a0,t1
  li t3,2
.Ltk2:
  CN_VSET_E16_M2 12
  vle16.v v8,(t0)
  addi t2,t0,24
  vle16.v v12,(t2)
  CN_VSET_E16_M2 11
  vle16.v v16,(t1)
  addi t2,t1,22
  vle16.v v20,(t2)
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_BF16_TK2
  li t5,VME_VTYPE_BF16_TK2
  MSETMTYPE t4,t5
  li t2,11
  MSETTN x0,t2
{m1_b}  VTFMM_ALT 0,8,16
{m1_e}  addi t0,t0,48
  addi t1,t1,44
  addi t3,t3,-1
  bne t3,x0,.Ltk2
  CN_VSET_E16_M2 12
  vle16.v v8,(t0)
  CN_VSET_E16_M2 11
  vle16.v v16,(t1)
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_BF16_TK1
  li t5,VME_VTYPE_BF16_TK1
  MSETMTYPE t4,t5
  li t2,11
  MSETTN x0,t2
{m2_b}  VTFMM_ALT 0,8,16
{m2_e}  CN_SIGNAL_PHASE 0
  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,12
.Ldr:
  CN_VSET_E16_M2 0
  li t4,VME_MTYPE_FP32_MAC
  li t5,VME_VTYPE_FP32_MAC
  MSETMTYPE t4,t5
  li t2,16
  MSETTN x0,t2
  VTMV_V_T 4,RX_T0
  CN_VSET_E16_M2 11
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,22
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_FINISH 4
"""
  # Avoid duplicate _start label from CU_BEGIN
  tail_asm_base = tail_asm_base.replace(
    ".globl v4_tail_n1\n.globl _start\n_start:\nv4_tail_n1:\n  CU_BEGIN v4_tail_n1_body",
    "CU_BEGIN v4_tail_n1",
  )
  shutil.copyfile(source / "cu_short_tail.mlir", source / "v4_tail_n1.mlir")
  tail_binding = {
    "schema": "cn_binding/v1",
    "kernel": "v4_tail_n1",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-V4-TAIL-N1-TEST",
      "kernel_version": 1,
      "source_node": "v4_tail_n1_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [5, 12],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [5, 11],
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
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK1"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 120, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 110, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 264, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 12,
            "n": 11,
            "k": 5,
            "m_mask": 0xFFF,
            "n_mask": 0x7FF,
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
        "chain_inputs": [{"a": 0, "b": 1, "a_src": "external", "b_src": "external"}],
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
  # Without markers on the 2 'mac' rows -> CU_N1_AMBIGUOUS_PARENT and zero half-release!
  (source / "v4_tail_n1.S").write_text(tail_asm_base.format(m1_b="", m1_e="", m2_b="", m2_e=""))
  ambig_out = tmp_path / "tail_ambig"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(tail_binding, _cfg(CU_N1), ambig_out)
  assert exc.value.code == "CU_N1_AMBIGUOUS_PARENT"
  assert not ambig_out.exists()

  # With __cn_op markers on ops[1] and ops[2] (seed/drain still auto-derived uniquely!) -> PASS!
  (source / "v4_tail_n1.S").write_text(
    tail_asm_base.format(
      m1_b="__cn_op_begin_1:\n",
      m1_e="__cn_op_end_1:\n",
      m2_b="__cn_op_begin_2:\n",
      m2_e="__cn_op_end_2:\n",
    )
  )
  ok_out = tmp_path / "tail_ok"
  rep = builder.build(tail_binding, _cfg(CU_N1), ok_out)
  assert rep["reload_identical"] is True
  proof = json.loads((ok_out / "A/cu_progress.json").read_bytes())
  assert proof["v4_value_proof"]["total_effective_macs"] == 660


# ---------------------------------------------------------------------------
# 5. Multi-Path binding_select Build (Blocker 4) & Proven Stack on V4
# ---------------------------------------------------------------------------


def test_v4_multipath_binding_select_certify_and_proven_stack(tmp_path: Path, private_cu_library) -> None:
  builder, source = private_cu_library
  sel_out = tmp_path / "select_v4"
  rep = builder.build(_select_v4_binding(), _cfg(CU_N1), sel_out)
  assert rep["reload_identical"] is True
  loaded = _reload_both(sel_out, CU_N1)
  for slot in ("A", "B"):
    proof = json.loads((sel_out / slot / "cu_progress.json").read_bytes())
    assert proof["path_count"] == 2
    assert len(proof["paths"]) == 2
    assert "operand_slices" not in proof
    assert all("operand_slices" not in p for p in proof["paths"])
    assert loaded[slot].view["binding_manifest"]["kernels"][0]["cu_progress"]["version"] == V4_VERSION

  # Proven stack on V4 (stack_bytes == 16, view overlap rejected with zero half-release)
  (source / "v4_pow.mlir").write_text(
    _pow_mlir(
      reserved_bytes=4096,
      extra_alloc=(
        '    %stk = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>\n'
      ),
    )
  )
  (source / "v4_pow.S").write_text(
    _pow_asm(
      extra_before_ret=(
        "  li t0,3104\n  add sp,a0,t0\n  addi sp,sp,-16\n  sw zero,0(sp)\n  addi sp,sp,16\n"
      )
    )
  )
  stk_binding = _pow_binding("cu_c2_n4")
  stk_out = tmp_path / "pow_stack"
  builder.build(stk_binding, _cfg(CU_N4), stk_out)
  stk_loaded = _reload_both(stk_out, CU_N4)
  for slot in ("A", "B"):
    rm = stk_loaded[slot].view["resource_manifest"]
    assert rm["stack_bytes"] == 16
    assert rm["scratch_bytes"] == 32 + 32 - 16
    proof = json.loads((stk_out / slot / "cu_progress.json").read_bytes())
    assert (proof["stack_low"], proof["stack_top"]) == (3088, 3104)

  # View overlapping proven stack -> CU_STACK_OVERLAP and zero half-release!
  stk_binding["manifest_kernel"]["setup_policy"]["views"].append(
    {"offset": 3088, "byte_length": 16, "readable": True, "writable": False}
  )
  bad_stk_out = tmp_path / "pow_stack_overlap"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(stk_binding, _cfg(CU_N4), bad_stk_out)
  assert exc.value.code == "CU_STACK_OVERLAP"
  assert not bad_stk_out.exists()


# ---------------------------------------------------------------------------
# 6. Rehashed Defective Releases, Fake v4, Single-Slot Bad Table,
#    Zero Half-Release, and ELF Marker Soundness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("fake_v4_missing_keys", "CU_POLICY_VERSION"),
    ("downgrade_progress_v6", "CU_PROGRESS_MISMATCH"),
    ("sibling_progress_swap", "CU_PROGRESS_MISMATCH"),
    ("rvv_d_variant_target", "CU_TARGET"),
    ("wrong_op_span", "CU_OPERATION_PC"),
    ("view_into_padding_gap", "CU_VIEW_RANGE"),
    ("wrong_last_use_phase", "CU_PHASE_ORDER"),
    ("wrong_first_group_value", "CU_OPERAND_GROUP"),
    ("tampered_elf_skip_add", "CU_OUTPUT_ORDER"),
    ("wrong_bank_capacity", "CU_FRAME_RESOURCE"),
    ("wrong_stack_bytes", "CU_FRAME_RESOURCE"),
    ("swapped_slot_freeze", "SLOT_IDENTITY_MISMATCH"),
  ],
)
def test_v4_rehashed_single_slot_b_defects_rejected_by_seal_and_loader(
  tmp_path: Path, private_cu_library, defect: str, code: str
) -> None:
  builder, source = private_cu_library
  (source / "v4_ex5.mlir").write_text(_ex5_mlir())
  (source / "v4_ex5.S").write_text(_ex5_asm(stage2_preload=True))
  root = tmp_path / "ex5_release"
  builder.build(_ex5_binding(stage2_preload=True), _cfg(CU_N4), root)

  package, args = _load_release_slot(root, CU_N4, slot="B")
  (kernel,) = package["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  verify_fails = defect in {
    "fake_v4_missing_keys",
    "downgrade_progress_v6",
    "rvv_d_variant_target",
    "wrong_last_use_phase",
    "wrong_first_group_value",
  }
  if defect == "fake_v4_missing_keys":
    del policy["values"]
    del policy["chain_inputs"]
    del policy["last_use"]
  elif defect == "downgrade_progress_v6":
    kernel["cu_progress"]["version"] = "cn_cu_progress_audit/v6"
  elif defect == "sibling_progress_swap":
    sibling = json.loads((root / "A/package.json").read_bytes())
    kernel["cu_progress"] = sibling["binding_manifest"]["kernels"][0]["cu_progress"]
  elif defect == "rvv_d_variant_target":
    rvv_cfg = _cfg(CU_RVV)
    args["target"] = rvv_cfg
    package["target_fingerprint"]["target_name"] = "cu_c2_n3_rvv"
    package["target_fingerprint"]["capabilities_sha256"] = rvv_cfg["capabilities_sha256"]
    policy["target_sha256"] = rvv_cfg["capabilities_sha256"]
  elif defect == "wrong_op_span":
    policy["operations"][0]["pc_begin"] -= 4
  elif defect == "view_into_padding_gap":
    policy["views"][0]["byte_length"] += 4  # A is [0,64); [64,1024) is unallocated padding!
  elif defect == "wrong_last_use_phase":
    policy["last_use"]["final_phase"] = 0
  elif defect == "wrong_first_group_value":
    policy["chains"][2]["first_group"] = 2
  elif defect == "tampered_elf_skip_add":
    raw = bytearray(verify_image(package, args["image_bytes"]))
    words = [w for (w,) in struct.iter_unpack("<I", raw)]
    from pipeline_validator.package.instruction_coverage import decode_form

    vfadd_i = next(i for i, w in enumerate(words) if decode_form(w) == "vfadd.vv")
    # Swap vfadd.vv with vfmax.vv on same regs so v6 stays valid FP32 but fails CU_OUTPUT_ORDER.
    vfadd_w = words[vfadd_i]
    # vfmax.vv funct6 = 0b000110 (6 << 26); vfadd.vv funct6 = 0b000000 (0 << 26)
    words[vfadd_i] = (vfadd_w & ~(0x3F << 26)) | (6 << 26)
    _replace_text(package, args, struct.pack(f"<{len(words)}I", *words))
  elif defect == "wrong_bank_capacity":
    args["slot_freeze"]["bank_capacity"]["worst_case_bytes_on_one_bank"] -= 1
    kernel["linked_slot"]["freeze_sha256"] = freeze_digest(args["slot_freeze"])
  elif defect == "wrong_stack_bytes":
    package["resource_manifest"]["stack_bytes"] += 16
    package["resource_manifest"]["scratch_bytes"] -= 16
  else:
    assert defect == "swapped_slot_freeze"
    args["slot_freeze"]["packages"]["A"], args["slot_freeze"]["packages"]["B"] = (
      args["slot_freeze"]["packages"]["B"],
      args["slot_freeze"]["packages"]["A"],
    )

  if defect != "swapped_slot_freeze":
    _renew_index(package, args["slot_freeze"])

  if verify_fails:
    with pytest.raises(PackageError, match=code):
      verify(package)
  else:
    verify(package)

  with pytest.raises(PackageError, match=code):
    load_text(encode(package), **args)
  if defect != "swapped_slot_freeze":
    with pytest.raises(PackageError, match=code):
      seal(package, **args)


def test_v4_builder_fake_v4_marker_soundness_and_single_slot_b_zero_half_release(
  tmp_path: Path, private_cu_library
) -> None:
  builder, source = private_cu_library
  (source / "v4_pow.mlir").write_text(_pow_mlir())
  (source / "v4_pow.S").write_text(_pow_asm())

  # 1. Fake v4 (v3 policy relabeled as cn_cu_setup_policy/v4) -> CU_POLICY_VERSION (not MISSING_FIELD!)
  fake = _pow_binding("cu_c2_n4")
  del fake["manifest_kernel"]["setup_policy"]["values"]
  out_fake = tmp_path / "fake_v4"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(fake, _cfg(CU_N4), out_fake)
  assert exc.value.code == "CU_POLICY_VERSION"
  assert not out_fake.exists()

  # 2. Suspended D-variant target cu_c2_n3_rvv rejected at build -> CU_TARGET
  out_rvv = tmp_path / "rvv_v4"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(_pow_binding("cu_c2_n3_rvv"), _cfg(CU_RVV), out_rvv)
  assert exc.value.code == "CU_TARGET"
  assert not out_rvv.exists()

  # 3. Single-slot failure on Slot B only -> zero half-release
  orig_link = builder.rvv.link_slot_text

  def _fail_slot_b(src, work, slot, kid, tool):
    if slot["name"] == "B":
      raise PackageError("CU_SLOT_LAYOUT", "slot_B", "simulated slot B bad table")
    return orig_link(src, work, slot, kid, tool)

  saved = builder.rvv.link_slot_text
  builder.rvv.link_slot_text = _fail_slot_b
  out_half = tmp_path / "half_release"
  try:
    with pytest.raises(builder.BuildError) as exc:
      builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), out_half)
    assert exc.value.code == "CU_SLOT_LAYOUT"
    assert not out_half.exists()
  finally:
    builder.rvv.link_slot_text = saved

  # 4. Orphan / unrecognized __cn_* marker in ELF -> CU_OPERATION_PC, zero half-release
  (source / "v4_pow.S").write_text(_pow_asm(extra_before_ret="__cn_bogus_0:\n"))
  out_orphan = tmp_path / "orphan_marker"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), out_orphan)
  assert exc.value.code == "CU_OPERATION_PC"
  assert not out_orphan.exists()

  # 5. Half-pair view marker (__cn_view_begin_0 without __cn_view_end_0) -> CU_VIEW_PC
  (source / "v4_pow.S").write_text(_pow_asm(extra_before_ret="__cn_view_begin_0:\n"))
  out_half_m = tmp_path / "half_marker"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), out_half_m)
  assert exc.value.code == "CU_VIEW_PC"
  assert not out_half_m.exists()

  # 6. Dual-authority view (both ELF marker AND explicit YAML pc_begin/pc_end) -> CU_VIEW_PC
  (source / "v4_pow.S").write_text(
    _pow_asm(extra_before_ret="__cn_view_begin_0:\n  nop\n__cn_view_end_0:\n")
  )
  dual_b = _pow_binding("cu_c2_n4")
  dual_b["manifest_kernel"]["setup_policy"]["views"][0]["pc_begin"] = 0
  dual_b["manifest_kernel"]["setup_policy"]["views"][0]["pc_end"] = 16
  out_dual = tmp_path / "dual_auth"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(dual_b, _cfg(CU_N4), out_dual)
  assert exc.value.code == "CU_VIEW_PC"
  assert not out_dual.exists()

  # 7. SHN_ABS (non-exec-backed) and duplicate __cn_* markers rejected by elf_exec_symbols -> IMAGE_NOT_ELF
  (source / "v4_pow.S").write_text(_pow_asm(extra_before_ret=".equ __cn_view_begin_0, 0x0\n"))
  out_abs = tmp_path / "abs_marker"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), out_abs)
  assert exc.value.code == "IMAGE_NOT_ELF"
  assert not out_abs.exists()

  # Verify duplicate __cn_* symbol in raw ELF symtab triggers IMAGE_NOT_ELF in elf_exec_symbols
  (source / "v4_pow.S").write_text(
    _pow_asm(extra_at_start="__cn_view_begin_0:\n", extra_before_ret="__cn_view_end_0:\n")
  )
  ok_elf_out = tmp_path / "elf_dup_base"
  builder.build(_pow_binding("cu_c2_n4"), _cfg(CU_N4), ok_elf_out)
  elf_bytes = bytearray((ok_elf_out / "A/image.elf").read_bytes())
  syms, _ = elf_exec_symbols(bytes(elf_bytes))
  assert "__cn_view_begin_0" in syms and "__cn_view_end_0" in syms
  # Patch strtab so __cn_view_end_0 becomes __cn_view_begin_0? Lengths differ; rename in symtab instead:
  shoff = struct.unpack_from("<I", elf_bytes, 32)[0]
  shentsize, shnum = struct.unpack_from("<HH", elf_bytes, 46)
  for s_idx in range(shnum):
    base = shoff + s_idx * shentsize
    _, kind, _, _, s_off, s_size, s_link, _, _, entsize = struct.unpack_from("<IIIIIIIIII", elf_bytes, base)
    if kind == 2:
      str_off, str_size = struct.unpack_from("<II", elf_bytes, shoff + s_link * shentsize + 16)
      strings = bytes(elf_bytes[str_off : str_off + str_size])
      begin_name = strings.index(b"__cn_view_begin_0\x00")
      end_name = strings.index(b"__cn_view_end_0\x00")
      for off in range(s_off, s_off + s_size, entsize or 16):
        st_name = struct.unpack_from("<I", elf_bytes, off)[0]
        if st_name == end_name:
          struct.pack_into("<I", elf_bytes, off, begin_name)
      break
  with pytest.raises(PackageError, match="IMAGE_NOT_ELF"):
    elf_exec_symbols(bytes(elf_bytes))

  # 8. N >= 2 wrong instruction after SELECT -> CU_SELECT_MISMATCH
  (source / "v4_ex5.mlir").write_text(_ex5_mlir())
  bad_sel_asm = _ex5_asm(stage2_preload=False).replace("  CU_SELECT 0\n  VTZERO 0", "  CU_SELECT 0\n  nop")
  (source / "v4_ex5.S").write_text(bad_sel_asm)
  out_sel = tmp_path / "bad_select_step"
  with pytest.raises(builder.BuildError) as exc:
    builder.build(_ex5_binding(stage2_preload=False), _cfg(CU_N4), out_sel)
  assert exc.value.code == "CU_SELECT_MISMATCH"
  assert not out_sel.exists()


# ---------------------------------------------------------------------------
# 7. OperationSelector V4 & O(1) v4_operand_plan Unit Contracts
# ---------------------------------------------------------------------------


def test_v4_operation_selector_and_o1_operand_plan_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
  n1_cfg = _cfg(CU_N1)
  n4_cfg = _cfg(CU_N4)
  task = TaskKey(1, 1, 2, 3, 4)
  ctx = ContextKey(0, 0, 5)

  # Build a checked N=1 dual-bank v4 policy (disjoint PCs, final_matrix_wait on phase 0)
  pol_n1: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": n1_cfg["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 4096,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 64},
      {"name": "B", "access": "r", "byte_length": 128},
      {"name": "Y", "access": "w", "byte_length": 1024},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 64,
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
      {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 4},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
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
    "task_pairs": 1,
    "operations": [
      {"chain": 0, "step": "seed", "pc_begin": 0, "pc_end": 4, "mode": "FP32-MAC"},
      {"chain": 1, "step": "seed", "pc_begin": 4, "pc_end": 8, "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "pc_begin": 8, "pc_end": 12, "mode": "BF16-MAC-TK2"},
      {"chain": 1, "step": "mac", "pc_begin": 12, "pc_end": 16, "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "pc_begin": 16, "pc_end": 20, "mode": "FP32-MAC"},
      {"chain": 1, "step": "drain", "pc_begin": 20, "pc_end": 24, "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": 64, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "pc_begin": 0, "pc_end": 64, "readable": True, "writable": True},
      {
        "offset": 2048,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": 64,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      },
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      },
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 64,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [3]},
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [5]},
    ],
    "chain_inputs": [
      {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
      {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
    ],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 4,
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
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3, 4]},
  }
  checked = validate_v4_policy(
    pol_n1, target=n1_cfg, expected_sha256=hashlib.sha256(canonical(pol_n1)).hexdigest(), text_bytes=64
  )
  grant = PhaseGrant(task, ctx, 1, 1, (0,))
  sel = OperationSelector(checked, grant, phase=0)
  b0 = ChainBinding(grant, 0, 1, 0, 0, 0)
  b1 = ChainBinding(grant, 1, 1, 0, 1, 0)
  sel.open(b0)
  sel.open(b1)
  assert sel.is_final_last_use_phase is True
  assert sel.last_use_ready is False
  assert sel.resolve_n1_row(step="seed", pc=0) == 0
  assert sel.resolve_n1_row(step="seed", pc=4) == 1

  # N=1 forbids SELECT CSR
  with pytest.raises(PackageError, match="CU_N1_SELECTOR_FORBIDDEN"):
    sel.select(b0, row=0, pc=0, op_seq=0, mode="FP32-MAC")

  # Auto-disambiguation with direct_row=None on N=1 + wrong-chain check
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    sel.present(MatrixParent(b1, 0, 0, "seed", "FP32-MAC", 0, tn=16), stage="E2", ready=True)

  seq = 0
  for binding, base_pc in ((b0, 0), (b1, 4)):
    assert (
      sel.present(MatrixParent(binding, seq, base_pc, "seed", "FP32-MAC", 0, tn=16), stage="E2", ready=True)
      is not None
    )
    seq += 1
    assert (
      sel.present(
        MatrixParent(binding, seq, base_pc + 8, "mac", "BF16-MAC-TK2", 0, tn=16), stage="E2", ready=True
      )
      is not None
    )
    seq += 1
    for r in range(16):
      assert (
        sel.present(
          MatrixParent(binding, seq, base_pc + 16, "drain", "FP32-MAC", 0, drain_row=r, tn=16),
          stage="E2",
          ready=True,
        )
        is not None
      )
      seq += 1
    sel.end(binding)
    sel.complete(binding)
  assert sel.last_use_ready is True

  # Reopening a completed chain in final_matrix_wait phase -> CU_PHASE_ORDER
  with pytest.raises(PackageError, match="CU_PHASE_ORDER"):
    sel.open(replace(b0, incarnation=2))

  # Blocker 3: cancel() + complete() MUST NEVER set last_use_ready = True!
  sel_cancel = OperationSelector(checked, grant, phase=0)
  sel_cancel.open(b0)
  sel_cancel.open(b1)
  sel_cancel.cancel(grant)
  sel_cancel.complete(b0)
  sel_cancel.complete(b1)
  assert sel_cancel.last_use_ready is False

  # whole_task keeps is_final_last_use_phase == False and last_use_ready == False
  pol_wt = copy.deepcopy(pol_n1)
  pol_wt["last_use"] = {"mode": "whole_task"}
  sel_wt = OperationSelector(canonical(pol_wt), grant, phase=0)
  assert sel_wt.is_final_last_use_phase is False and sel_wt.last_use_ready is False

  # Overlapping N=1 windows rejected in OperationSelector.__init__ -> CU_N1_AMBIGUOUS_PARENT
  pol_ov = copy.deepcopy(pol_n1)
  pol_ov["operations"][1]["pc_begin"] = 0
  with pytest.raises(PackageError, match="CU_N1_AMBIGUOUS_PARENT"):
    OperationSelector(canonical(pol_ov), grant, phase=0)

  # 12x11x5 on reference family (m=12 <= tm=16) accepted by v4 OperationSelector
  pol_12 = copy.deepcopy(pol_n1)
  pol_12["chains"] = [
    {
      "phase": 0,
      "source": "vrf",
      "family": "reference",
      "m": 12,
      "n": 11,
      "k": 2,
      "m_mask": 0xFFF,
      "n_mask": 0x7FF,
    }
  ]
  pol_12["actions"] = [a for a in pol_12["actions"] if a.get("event") != 4]
  pol_12["operations"] = [op for op in pol_12["operations"] if op["chain"] == 0]
  pol_12["last_use"] = {"mode": "whole_task"}
  sel_12 = OperationSelector(canonical(pol_12), grant, phase=0)
  sel_12.open(b0)
  assert sel_12.present(MatrixParent(b0, 0, 0, "seed", "FP32-MAC", 0, tn=16), stage="E2", ready=True)
  assert sel_12.present(MatrixParent(b0, 1, 8, "mac", "BF16-MAC-TK2", 0, tn=11), stage="E2", ready=True)
  for r in range(12):
    assert sel_12.present(
      MatrixParent(b0, 2 + r, 16, "drain", "FP32-MAC", 0, drain_row=r, tn=16), stage="E2", ready=True
    )
  sel_12.end(b0)
  sel_12.complete(b0)

  # Blocker 3: require_v4_interface() is NOT bypassed by @cache _capabilities()
  import pipeline_validator.package.cu_operation as cu_op_mod

  def _bad_seal() -> str:
    raise PackageError("CU_V4_SEAL", "seal", "tampered seal")

  monkeypatch.setattr(cu_op_mod, "require_v4_interface", _bad_seal)
  with pytest.raises(PackageError, match="CU_V4_SEAL"):
    OperationSelector(checked, grant, phase=0)

  # Blocker 2: v4_operand_plan handles K = 4294967295, slice_k = 1 in O(1) memory & time!
  big_k = (1 << 32) - 1
  pol_big: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": n4_cfg["capabilities_sha256"],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 64,
        "event": 0,
      },
      {"kind": "phase", "instances": 1, "event": 1},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 2},
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [1]}],
    "views": [
      {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True}
    ],
    "chains": [
      {
        "phase": 0,
        "source": "preload",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": big_k,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "slice_k": 1,
        "first_group": 1,
        "a_view": 0,
        "b_view": 0,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 32,
        "b_stride": 32,
        "load_a_begin": 0,
        "load_a_end": 4,
        "load_b_begin": 4,
        "load_b_end": 8,
        "a_ref": 0,
        "b_ref": 0,
      }
    ],
    "values": [{"op": "binding_in", "binding": 0, "offset": 0, "byte_length": 64}],
    "chain_inputs": [{"a": 0, "b": 0, "a_src": "external", "b_src": "external"}],
  }
  plan_big = v4_operand_plan(pol_big)
  assert plan_big["has_preload"] is True
  c0_big = plan_big["chains"][0]
  assert c0_big["slice_count"] == big_k
  assert c0_big["first_group"] == 1
  assert c0_big["last_group"] == v4_operand_group(1, big_k - 1) == 1
  assert c0_big["group_period"] == (1, 0)
  assert "slice_groups" not in c0_big

  # operand_moves refuses v4; v4_operand_group rejects bool
  with pytest.raises(PackageError, match="CU_OPERAND_PROFILE"):
    operand_moves(pol_n1)
  with pytest.raises(PackageError, match="CU_OPERAND_GROUP"):
    v4_operand_group(True, 0)  # type: ignore[arg-type]
  with pytest.raises(PackageError, match="CU_RANGE"):
    v4_operand_group(0, True)  # type: ignore[arg-type]
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    v4_operand_plan({"schema": "cn_cu_setup_policy/v3"})
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    last_use_plan({"schema": "cn_cu_setup_policy/v3"})
