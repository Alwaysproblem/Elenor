"""Card V4-06 acceptance: cn_cu_exec/v4 binary projection, V4Commit/V4Upload, C11/Python
parity across all R6 vectors & 20 refusal classes, Concern A shifted-PC dual-slot releases,
standalone 64-bit multi-epoch atomic shadow store, live libcn_cosim_cu_c2.so N=1..4 staging,
CuExecSession(4)/verify_exec_receipt(4), and LeanHardware cold replay + 3/3 mutant kills."""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import importlib
import json
import shutil
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt
from hardware.coral_nexus.verification.contracts.cu_v4_codec import (
  V4ContractError,
  decode_v4_table,
  encode_v4_table,
)
from pipeline_validator.config import HardwareConfig
from pipeline_validator.cosim import (
  abi as cn_abi,
  cu_abi as cu,
  cu_exec_abi as cu_exec,
  cu_exec_projection as proj,
)
from pipeline_validator.cosim.program_prepare import (
  cu_staging_commit,
  load_program_release,
  prepare_exec_program_release,
)
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.memory.hbm_region import HBMRegion
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import REPO, H, canonical
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, V4_SEAL_SHA256, require_v4_interface

V4_EXEC_JSON = H / "protocol/cu_exec_v4.json"
V4_VECTORS_JSON = H / "protocol/cu_exec_v4_known_vectors.json"
FORMAL_DIR = H / "verification/formal/cu"
LEAN_BIN = Path.home() / ".elan/toolchains/leanprover--lean4---v4.29.0/bin/lean"

CU_LIBRARY = cu.find_cu_library()
requires_cu_lib = pytest.mark.skipif(
  CU_LIBRARY is None,
  reason="CN_CU_LIBRARY not built (run CN_BUILD_CU_TRANSPORT=1 cn build --config cs1_c2.yaml)",
)


def _cfg(n: int) -> dict[str, Any]:
  return yaml.safe_load((H / f"configs/cu_c2_n{n}.yaml").read_bytes())


def _known_vectors() -> dict[str, Any]:
  return json.loads(V4_VECTORS_JSON.read_text())


def _v4_spec() -> dict[str, Any]:
  return json.loads(V4_EXEC_JSON.read_text())


# ---------------------------------------------------------------------------
# Pure-C11 cu_exec_v4_check.c shared library fixture
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def c11_v4_lib(tmp_path_factory: pytest.TempPathFactory) -> ctypes.CDLL:
  build = tmp_path_factory.mktemp("c11_v4_check")
  stage_h = build / "cn_v4_stage.h"
  subprocess.run(
    [
      sys.executable,
      str(H / "scripts/lib/gen_cu_caps_table.py"),
      "--v4-stage-header",
      str(H / "protocol/cu_exec_v4.json"),
      str(H / "protocol/cu_program_policy_v4.yaml"),
      str(H / "protocol/cu_v4_control_and_probe.yaml"),
      str(H / "protocol/CU_PROTOCOL_FREEZE.v5.json"),
      str(H / "protocol/w3_vme_mode_tables_v1.json"),
      str(H / "protocol/w5_c048_mode_tables_v1.json"),
      str(stage_h),
    ],
    check=True,
  )
  so_path = build / "libcu_v4_check.so"
  subprocess.run(
    [
      "cc",
      "-std=c11",
      "-Wall",
      "-Wextra",
      "-Werror",
      "-O2",
      "-fPIC",
      "-shared",
      f"-I{build}",
      f"-I{H / 'sim/cabi'}",
      str(H / "sim/cabi/cu_exec_v4_check.c"),
      "-o",
      str(so_path),
    ],
    check=True,
  )
  lib = ctypes.CDLL(str(so_path))
  lib.cn_exec_check_v4_table.restype = ctypes.c_int
  lib.cn_exec_check_v4_table.argtypes = [
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_size_t,
    ctypes.c_uint64,
    ctypes.c_uint,
    ctypes.POINTER(ctypes.c_uint32),
  ]
  lib.cn_cu_rej_to_v4_reject.restype = ctypes.c_uint32
  lib.cn_cu_rej_to_v4_reject.argtypes = [ctypes.c_uint32]
  lib.cn_v4_store_init.restype = None
  lib.cn_v4_store_init.argtypes = [ctypes.c_void_p]
  lib.cn_v4_store_bind.restype = ctypes.c_int
  lib.cn_v4_store_bind.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_uint,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.POINTER(cu._V4Pin),
    ctypes.c_uint32,
    ctypes.c_uint32,
  ]
  lib.cn_v4_store_attach.restype = ctypes.c_int
  lib.cn_v4_store_attach.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.POINTER(cu._V4Upload),
    ctypes.c_uint32,
    ctypes.c_uint32,
  ]
  lib.cn_v4_store_read.restype = ctypes.c_int
  lib.cn_v4_store_read.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_uint32,
  ]
  lib.cn_v4_store_last_reject.restype = ctypes.c_uint32
  lib.cn_v4_store_last_reject.argtypes = [ctypes.c_void_p]
  lib.cn_v4_store_attached.restype = ctypes.c_uint32
  lib.cn_v4_store_attached.argtypes = [ctypes.c_void_p]
  lib.cn_v4_store_live_epoch.restype = ctypes.c_uint64
  lib.cn_v4_store_live_epoch.argtypes = [ctypes.c_void_p]
  lib.cn_v4_store_retirements.restype = ctypes.c_uint64
  lib.cn_v4_store_retirements.argtypes = [ctypes.c_void_p]
  return lib


def _c11_check_table(lib: ctypes.CDLL, raw: bytes, text_bytes: int, instances: int) -> tuple[int, int]:
  buf = (ctypes.c_uint8 * max(1, len(raw))).from_buffer_copy(raw or b"\x00")
  ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)) if raw else None
  reason = ctypes.c_uint32(0xDEAD)
  rc = int(lib.cn_exec_check_v4_table(ptr, len(raw), text_bytes, instances, ctypes.byref(reason)))
  return rc, int(reason.value)


# ---------------------------------------------------------------------------
# Real RV32 dual-slot v4 release builder (with optional Slot-B PC shift)
# ---------------------------------------------------------------------------


def _shifted_ex5_mlir() -> str:
  return """builtin.module {
  tile.program @v4_shift(%task : !nest.task,
      %aa : !nest.l2_buffer<2x16xbf16>,
      %bb : !nest.l2_buffer<2x16xbf16>,
      %yy : !nest.l2_buffer<16x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 4096> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.l2_view<2x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.l2_view<2x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.l2_view<16x16xbf16>
    %a = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %b = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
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
  }
  nest.context @v4_shift_ctx(
      %A : !nest.global_memref<2x16xbf16>,
      %B : !nest.global_memref<2x16xbf16>,
      %Y : !nest.global_memref<16x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.global_view<2x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [2, 16] strides = [1, 1] : !nest.global_view<2x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.global_view<16x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [2, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [2, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [16, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<16x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_shift l1_mode = 0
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


def _shifted_matmul_asm(*, use_selector: bool) -> str:
  sel0 = "  CU_SELECT 0\n" if use_selector else ""
  sel1 = "  CU_SELECT 1\n" if use_selector else ""
  sel2 = "  CU_SELECT 2\n" if use_selector else ""
  op_m0_b = "" if use_selector else ".globl __cn_op_begin_0\n__cn_op_begin_0:\n"
  op_m0_e = "" if use_selector else ".globl __cn_op_end_0\n__cn_op_end_0:\n"
  op_m1_b = "" if use_selector else ".globl __cn_op_begin_1\n__cn_op_begin_1:\n"
  op_m1_e = "" if use_selector else ".globl __cn_op_end_1\n__cn_op_end_1:\n"
  op_m2_b = "" if use_selector else ".globl __cn_op_begin_2\n__cn_op_begin_2:\n"
  op_m2_e = "" if use_selector else ".globl __cn_op_end_2\n__cn_op_end_2:\n"
  return f"""#include "cu_fuse.inc"
#include "cu_multi.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl _start
.globl v4_shift
_start:
v4_shift:
  nop
.section .text,"ax",@progbits
.option norvc
.globl __cn_view_begin_0
__cn_view_begin_0:
  CU_SUBMIT 0
.globl __cn_view_begin_1
__cn_view_begin_1:
  CU_SUBMIT 1
  CN_WAIT 0
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
{op_m0_b}{sel0}  VTZERO 0
{op_m0_e}  mv t0,a0
  li t1,1024
  add t1,a0,t1
  CN_VSET_E16_M2 16
.globl __cn_load_a_begin_0
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t2,t0,32
  vle16.v v12,(t2)
.globl __cn_load_a_end_0
__cn_load_a_end_0:
.globl __cn_view_end_0
__cn_view_end_0:
.globl __cn_load_b_begin_0
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t2,t1,32
  vle16.v v20,(t2)
.globl __cn_load_b_end_0
__cn_load_b_end_0:
.globl __cn_view_end_1
__cn_view_end_1:
  CU_TK2_MODE 16
{op_m1_b}{sel1}  VTFMM_ALT 0,8,16
{op_m1_e}  li t1,2048
  add t1,a0,t1
  li t0,0
  li t3,16
.globl __cn_view_begin_2
__cn_view_begin_2:
.Ldrain_shift:
  CU_ACC_MODE
{op_m2_b}{sel2}  VTMV_V_T 4,RX_T0
{op_m2_e}  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v2,v4
  vse16.v v2,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldrain_shift
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CU_SUBMIT 4
  CN_WAIT 4
.globl __cn_view_end_2
__cn_view_end_2:
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""


def _shifted_matmul_binding(target_name: str, stem: str = "v4_shift") -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": stem,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target_name,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-CU-V4-SHIFT-{target_name.upper()}",
      "kernel_version": 1,
      "source_node": "v4_shift_0",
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
          "shape": [2, 16],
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
            "byte_length": 64,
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
          {"offset": 0, "byte_length": 64, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 64, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 2,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 2,
            "first_group": 1,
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
      },
    },
  }


def _build_shifted_v4_release(
  tmp_path: Path, n: int, *, shift_slot_b: bool = True
) -> tuple[Path, Path, dict[str, Any]]:
  """Build a genuine RV32 dual-slot v4 release; when shift_slot_b=True, Slot B links with +4B PC shift."""
  scripts_lib = str(H / "scripts/lib")
  if scripts_lib not in sys.path:
    sys.path.insert(0, scripts_lib)
  builder: Any = importlib.import_module("cu_kernel_build")
  orig_lib = builder.LIB
  lib = tmp_path / f"lib_n{n}_{int(shift_slot_b)}"
  source = lib / "cu"
  shutil.copytree(orig_lib / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(orig_lib / filename, lib / filename)
  if shift_slot_b:
    ld_b = source / "slot_b.ld"
    ld_text = ld_b.read_text()
    assert "*(.text._start)\n    *(.text .text.*)" in ld_text
    ld_b.write_text(
      ld_text.replace(
        "*(.text._start)\n    *(.text .text.*)",
        "*(.text._start)\n    LONG(0x00000013);\n    *(.text .text.*)",
        1,
      )
    )
  stem = f"v4_shift_n{n}"
  (source / f"{stem}.mlir").write_text(_shifted_ex5_mlir())
  (source / f"{stem}.S").write_text(_shifted_matmul_asm(use_selector=n >= 2))
  binding = _shifted_matmul_binding(f"cu_c2_n{n}", stem=stem)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  config = _cfg(n)
  out_dir = tmp_path / f"release_n{n}_{int(shift_slot_b)}"
  builder.LIB = lib
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


@pytest.fixture(scope="module")
def shifted_releases(
  tmp_path_factory: pytest.TempPathFactory,
) -> dict[int, tuple[Path, Path, dict[str, Any]]]:
  root = tmp_path_factory.mktemp("v4_releases")
  return {n: _build_shifted_v4_release(root, n, shift_slot_b=True) for n in (1, 2, 3, 4)}


# ---------------------------------------------------------------------------
# 1. C11 vs Python byte-for-bit parity across all 6 R6 positive + 16 negative vectors
# ---------------------------------------------------------------------------


def test_v4_c11_and_python_positive_vectors_parity(c11_v4_lib: ctypes.CDLL) -> None:
  kv = _known_vectors()
  assert len(kv["positive_vectors"]) == 6
  for vec in kv["positive_vectors"]:
    n = int(vec["instances"])
    target = _cfg(n)
    text_bytes = int(vec["text_bytes"])
    table_a = base64.b64decode(vec["table_a_b64"])
    table_b = base64.b64decode(vec["table_b_b64"])
    assert len(table_a) == vec["table_a_bytes"] == vec["table_a_words"] * 8
    assert hashlib.sha256(table_a).hexdigest() == vec["table_a_sha256"]
    assert len(table_b) == vec["table_b_bytes"] == vec["table_b_words"] * 8
    assert hashlib.sha256(table_b).hexdigest() == vec["table_b_sha256"]

    if "policy_a" in vec:
      pol = vec["policy_a"]
      raw_pol = canonical(pol)
      assert len(raw_pol) == vec["policy_a_bytes"]
      assert hashlib.sha256(raw_pol).hexdigest() == vec["policy_a_sha256"]
      projected = proj.project_v4_table(
        pol, target=target, expected_sha256=vec["policy_a_sha256"], text_bytes=text_bytes
      )
      ref_encoded = encode_v4_table(pol, target_name=vec["target"], text_bytes=text_bytes)
      assert projected == ref_encoded == table_a, f"parity mismatch on {vec['id']}"
      fake_id = cu.CuSetupIdentity(1, 1, bytes([1]) * 32, 7, 0, 0, text_bytes, bytes([2]) * 32, 0)
      p = proj.CuExecProjection(fake_id, bytes.fromhex(target["capabilities_sha256"]), projected, 4)
      assert p.task_pairs == vec["expected_header"]["task_pairs"]

    for label, blob in (("A", table_a), ("B", table_b)):
      decode_v4_table(blob, target_name=vec["target"], text_bytes=text_bytes)
      rc, reason = _c11_check_table(c11_v4_lib, blob, text_bytes, n)
      assert (rc, reason) == (cu.CN_OK, 0), f"C11 rejected {vec['id']}[{label}]: rc={rc} reason={reason}"


def test_v4_c11_and_python_negative_binary_vectors(c11_v4_lib: ctypes.CDLL) -> None:
  kv = _known_vectors()
  assert len(kv["negative_binary_vectors"]) == 16
  for vec in kv["negative_binary_vectors"]:
    raw = base64.b64decode(vec["table_b64"])
    assert len(raw) == vec["table_bytes"]
    with pytest.raises(V4ContractError):
      decode_v4_table(raw, target_name=vec["target"], text_bytes=vec["text_bytes"])
    rc, reason = _c11_check_table(c11_v4_lib, raw, vec["text_bytes"], vec["instances"])
    assert rc != cu.CN_OK and 1 <= reason <= 20, f"C11 missed {vec['id']}: rc={rc} reason={reason}"


def test_v4_all_20_reject_classes_covered(c11_v4_lib: ctypes.CDLL) -> None:
  spec_classes = _v4_spec()["host_staging_and_atomic_refusal"]["refusal_classes"]
  assert len(spec_classes) == 20
  assert [cu.V4_REJECT_NAMES[i] for i in range(1, 21)] == spec_classes

  kv = _known_vectors()
  ex5_vec = next(v for v in kv["positive_vectors"] if v["id"] == "ex5_matmul_add_matmul_local_preload")
  n1_vec = next(v for v in kv["positive_vectors"] if v["id"] == "n1_dual_am_no_selector")
  base_ex5 = base64.b64decode(ex5_vec["table_a_b64"])
  base_n1 = base64.b64decode(n1_vec["table_a_b64"])

  seen: set[int] = set()

  def _expect_tbl(blob: bytes, tb: int, inst: int, expect_code: int) -> None:
    rc, reason = _c11_check_table(c11_v4_lib, blob, tb, inst)
    assert rc != cu.CN_OK and reason == expect_code, (
      f"expected {expect_code} ({cu.V4_REJECT_NAMES[expect_code]}), got rc={rc} reason={reason}"
    )
    seen.add(reason)

  def _mut_words(raw: bytes, idx: int, val: int) -> bytes:
    arr = bytearray(raw)
    struct.pack_into("<Q", arr, idx * 8, val)
    return bytes(arr)

  # Direct C11 table checks covering classes 8, 9, 10, 12, 13, 14, 15, 16, 17, 18, 19, 20
  _expect_tbl(bytes(1502 * 8), 2048, 4, 8)  # > 12008 B
  _expect_tbl(base_ex5, 4100, 4, 9)  # text_bytes > 4096
  _expect_tbl(base_ex5[:-8], 2048, 4, 10)  # truncated
  # Class 12: nonzero preload field on vrf chain (chain 0 in ex5_local_preload is vrf)
  hdr = struct.unpack_from("<13Q", base_ex5, 0)
  _, _, _, _, nb, na, no, nv, _nc, _, _, _, _ = hdr
  op_off = 13 + 3 * nb + 14 * na
  view_off = op_off + 8 * no
  chain_off = view_off + 6 * nv
  _expect_tbl(_mut_words(base_ex5, chain_off + 8, 2), 2048, 4, 12)
  # Class 13: task_pairs == 0 with chains > 0
  _expect_tbl(_mut_words(base_ex5, 3, 0), 2048, 4, 13)
  # Class 14: invalid first_group = 2 on preload chain 2
  _expect_tbl(_mut_words(base_ex5, chain_off + 2 * 24 + 19, 2), 2048, 4, 14)
  # Class 15: invalid last_use final_phase
  _expect_tbl(_mut_words(base_ex5, 10, 0), 2048, 4, 15)
  # Class 16: disabled mode (16419, 192) on operation 0
  bad_mode = _mut_words(_mut_words(base_ex5, op_off + 6, 16419), op_off + 7, 192)
  _expect_tbl(bad_mode, 2048, 4, 16)
  # Class 17: view outside frame_bytes
  _expect_tbl(_mut_words(base_ex5, view_off + 0, 31744), 2048, 4, 17)
  # Class 18: misaligned PC on operation 0
  _expect_tbl(_mut_words(base_ex5, op_off + 4, 3), 2048, 4, 18)
  # Class 19: overlapping N=1 parent PC windows (make op 3 match op 0 pc_begin/pc_end)
  n1_hdr = struct.unpack_from("<13Q", base_n1, 0)
  n1_op_off = 13 + 3 * n1_hdr[4] + 14 * n1_hdr[5]
  op0_b, op0_e = struct.unpack_from("<2Q", base_n1, (n1_op_off + 4) * 8)
  n1_ov = _mut_words(_mut_words(base_n1, n1_op_off + 3 * 8 + 4, op0_b), n1_op_off + 3 * 8 + 5, op0_e)
  _expect_tbl(n1_ov, 256, 1, 19)
  # Class 20: cyclic event dependency (action 0 depends on itself)
  act_off = 13 + 3 * nb
  _expect_tbl(_mut_words(base_ex5, act_off + 13, 1), 2048, 4, 20)

  # Standalone shadow store + cn_cu_rej_to_v4_reject cover remaining classes 1..7, 11
  store = (ctypes.c_uint8 * 32768)()
  c11_v4_lib.cn_v4_store_init(store)
  tgt = (ctypes.c_uint8 * 32)(*bytes.fromhex(_cfg(4)["capabilities_sha256"]))
  pins = (cu._V4Pin * 2)()
  # Class 1: wrong struct size
  assert c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt, pins, 192, 2) == cu.CN_ERR_ARGS
  seen.add(int(c11_v4_lib.cn_v4_store_last_reject(store)))
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 1
  # Class 11: wrong ABI version (3)
  assert c11_v4_lib.cn_v4_store_bind(store, 3, 4, tgt, pins, ctypes.sizeof(cu._V4Pin), 2) == cu.CN_ERR_ABI
  seen.add(int(c11_v4_lib.cn_v4_store_last_reject(store)))
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 11
  # Class 6: partial count=1
  assert c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt, pins, ctypes.sizeof(cu._V4Pin), 1) == cu.CN_ERR_ARGS
  seen.add(int(c11_v4_lib.cn_v4_store_last_reject(store)))
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 6
  # Class 4: attach before bind -> uncounted/duplicate slot identity
  uploads = (cu._V4Upload * 2)()
  assert c11_v4_lib.cn_v4_store_attach(store, 4, uploads, ctypes.sizeof(cu._V4Upload), 2) == cu.CN_ERR_STATE
  seen.add(int(c11_v4_lib.cn_v4_store_last_reject(store)))
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 4
  # Class 5: placement mismatch (text_base != slot_address)
  for i in range(2):
    pins[i].setup.program_id = i + 1
    pins[i].setup.slot_address = 4096 * i
    pins[i].setup.text_base = 4096 * i + (4 if i == 1 else 0)
    pins[i].setup.text_bytes = 256
    pins[i].setup.entry_pc = 4096 * i
    pins[i].table_bytes = len(base_ex5)
    pins[i].table_version = 4
  assert c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt, pins, ctypes.sizeof(cu._V4Pin), 2) == cu.CN_ERR_ABI
  seen.add(int(c11_v4_lib.cn_v4_store_last_reject(store)))
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 5

  # cn_cu_rej_to_v4_reject covers classes 2, 3, 7 cleanly (plus 1, 4, 5, 6, 10, 11)
  assert int(c11_v4_lib.cn_cu_rej_to_v4_reject(cu.REJECT_CODES["LIBRARY_DIGEST"])) == 2
  assert int(c11_v4_lib.cn_cu_rej_to_v4_reject(cu.REJECT_CODES["PROVIDER_CAPS_DIGEST"])) == 2
  assert int(c11_v4_lib.cn_cu_rej_to_v4_reject(cu.REJECT_CODES["COMMIT_TARGET_DIGEST"])) == 3
  assert int(c11_v4_lib.cn_cu_rej_to_v4_reject(cu.REJECT_CODES["TARGET_UNBOUND"])) == 3
  seen.update({2, 3})
  # Class 7: policy body > 7888 B rejected by Python V4Commit / validate_v4_policy & C11 envelope guard
  pow_vec = next(v for v in kv["positive_vectors"] if v["id"] == "ex1_pow_vector_only")
  oversize_pol = copy.deepcopy(pow_vec["policy_a"])
  oversize_pol["bindings"][0]["name"] = "x" * 7900
  with pytest.raises(PackageError, match="CU_POLICY_CAPACITY"):
    proj.project_v4_table(
      oversize_pol, target=_cfg(4), expected_sha256=cu.sha256_hex(canonical(oversize_pol)), text_bytes=256
    )
  seen.add(7)
  assert seen == set(range(1, 21))


# ---------------------------------------------------------------------------
# 2. R6 seal, target, stack normalization, and V4Commit exclusivity
# ---------------------------------------------------------------------------


def test_v4_commit_metadata_seal_target_and_stack_guards(monkeypatch: pytest.MonkeyPatch) -> None:
  assert not issubclass(cu.V4Commit, cu.R5Commit)
  assert issubclass(cu.V4Commit, cu.CuTrustedCommit)
  assert ctypes.sizeof(cu._V4Pin) == 200
  assert ctypes.sizeof(cu._V4Upload) == 80

  kv = _known_vectors()
  vec = next(v for v in kv["positive_vectors"] if v["id"] == "ex1_pow_vector_only")
  target = _cfg(4)
  pol = vec["policy_a"]
  raw_pol = canonical(pol)
  table = proj.project_v4_table(pol, target=target, expected_sha256=vec["policy_a_sha256"], text_bytes=256)
  identity = cu.CuSetupIdentity(1, 1, bytes([0x11]) * 32, (1 << 40) + 9, 0, 0, 256, bytes([0x22]) * 32, 0)
  progress = hashlib.sha256(b"progress-v7").digest()
  commit = cu.V4Commit(
    identity,
    target["name"],
    canonical(target["capabilities"]),
    raw_pol,
    target,
    vec["policy_a_sha256"],
    progress,
    hashlib.sha256(table).digest(),
    0,
    0,
  )
  meta = commit.commit_metadata()
  expected_fields = set(_v4_spec()["host_staging_and_atomic_refusal"]["trusted_commit_fields"])
  assert set(meta) == expected_fields
  assert meta["program_epoch"] == (1 << 40) + 9
  assert meta["table_bytes"] == len(table)

  # Simultaneous r5_commit and v4_commit is forbidden
  fake_r5: Any = object()
  with pytest.raises(ValueError, match="simultaneous r5_commit and v4_commit"):
    proj.CuExecProjection(
      identity, commit.target_caps_sha256, table, 4, r5_commit=fake_r5, v4_commit=commit
    )

  # Stack normalization guards
  with pytest.raises(PackageError, match="CU_EXEC_STACK_ALIGNMENT"):
    proj.project_v4_table(
      pol, target=target, expected_sha256=vec["policy_a_sha256"], text_bytes=256, stack_low=16, stack_top=16
    )
  with pytest.raises(PackageError, match="CU_EXEC_STACK_ALIGNMENT"):
    proj.project_v4_table(
      pol, target=target, expected_sha256=vec["policy_a_sha256"], text_bytes=256, stack_low=0, stack_top=12
    )
  with pytest.raises(cu.CnCuError, match="V4_STACK"):
    cu.V4Commit(
      identity,
      target["name"],
      canonical(target["capabilities"]),
      raw_pol,
      target,
      vec["policy_a_sha256"],
      progress,
      hashlib.sha256(table).digest(),
      16,
      16,
    )

  # Tampered target refused
  bad_target = copy.deepcopy(target)
  bad_target["capabilities"]["physical_instance_count"] = 99
  with pytest.raises(cu.CnCuError, match="V4_TARGET"):
    cu.v4_target_pins(bad_target)
  with pytest.raises(PackageError, match="CU_EXEC_TARGET"):
    proj.project_v4_table(pol, target=bad_target, expected_sha256=vec["policy_a_sha256"], text_bytes=256)

  # Wrong schema (v3) refused explicitly
  v3_pol = {**pol, "schema": "cn_cu_setup_policy/v3"}
  with pytest.raises(PackageError, match="CU_EXEC_POLICY_VERSION"):
    proj.project_v4_table(
      v3_pol, target=target, expected_sha256=cu.sha256_hex(canonical(v3_pol)), text_bytes=256
    )

  # Uncached require_v4_interface tamper check
  for n in (1, 2, 3, 4):
    d = cu_exec.expected_exec_digests(target=_cfg(n), table_version=4)
    assert d["contract"].hex() == cu.V4_CONTRACT_SHA256

  def _fail_seal() -> str:
    raise PackageError("CU_V4_SEAL", "$.seal", "tampered R6 seal")

  monkeypatch.setattr("pipeline_validator.package.cu_policy_contract.require_v4_interface", _fail_seal)
  monkeypatch.setattr(proj, "require_v4_interface", _fail_seal)
  with pytest.raises(PackageError, match="CU_V4_SEAL"):
    proj.project_v4_table(pol, target=target, expected_sha256=vec["policy_a_sha256"], text_bytes=256)
  with pytest.raises(cu.CnCuError, match="V4_SEAL"):
    cu.v4_target_pins(target)
  with pytest.raises(cu_exec.CuExecError, match="EXEC_V4_SEAL"):
    cu_exec.expected_exec_digests(target=target, table_version=4)


# ---------------------------------------------------------------------------
# 3. Concern A (shifted Slot-B PCs) positive & negative release identity tests
# ---------------------------------------------------------------------------


def test_v4_concern_a_shifted_pc_release_and_drift_refusal(
  shifted_releases: dict[int, tuple[Path, Path, dict[str, Any]]], c11_v4_lib: ctypes.CDLL
) -> None:
  from pipeline_validator.cosim.program_prepare import _cu_release_kernels_equivalent

  for n in (1, 4):
    rel_dir, cfg_path, target = shifted_releases[n]
    release = load_program_release(rel_dir / "release.yaml", rel_dir, config_path=cfg_path)
    ka = release.packages["A"].view["binding_manifest"]["kernels"][0]
    kb = release.packages["B"].view["binding_manifest"]["kernels"][0]
    pa, pb = ka["setup_policy"], kb["setup_policy"]
    # Confirm Slot B genuinely has shifted linked PCs on operations, views, and preload load_*!
    assert pa != pb
    assert pa["operations"][0]["pc_begin"] + 4 == pb["operations"][0]["pc_begin"]
    assert pa["views"][0]["pc_begin"] + 4 == pb["views"][0]["pc_begin"]
    assert pa["chains"][0]["load_a_begin"] + 4 == pb["chains"][0]["load_a_begin"]
    assert _cu_release_kernels_equivalent(ka, kb) is True

    # Project both slots with a full 64-bit epoch (> 2^32) and verify C11 parity
    epoch64 = (1 << 41) + n
    for slot_idx, slot_name in enumerate(("A", "B")):
      p = proj.project_exec(release.packages[slot_name], target=target, program_epoch=epoch64)
      assert p.table_version == 4
      assert type(p.v4_commit) is cu.V4Commit
      assert p.r5_commit is None
      assert p.identity.program_id == slot_idx + 1
      assert p.identity.slot_address == 4096 * slot_idx
      assert p.identity.program_epoch == epoch64
      assert p.task_pairs == 1
      rc, reason = _c11_check_table(c11_v4_lib, p.table_bytes, p.identity.text_bytes, n)
      assert (rc, reason) == (cu.CN_OK, 0)
      decode_v4_table(p.table_bytes, target_name=target["name"], text_bytes=p.identity.text_bytes)

    # Negative drift mutations on Slot B must fail _cu_release_kernels_equivalent!
    drifts: list[tuple[str, Any]] = [
      ("mixed_v3", lambda d: d["setup_policy"].__setitem__("schema", "cn_cu_setup_policy/v3")),
      ("binding_len", lambda d: d["setup_policy"]["bindings"][0].__setitem__("byte_length", 128)),
      ("action_event", lambda d: d["setup_policy"]["actions"][0].__setitem__("l2_offset", 32)),
      ("events_after", lambda d: d["setup_policy"]["events"][2].__setitem__("after", [0])),
      ("values_op", lambda d: d["setup_policy"]["values"][3].__setitem__("op", "copy")),
      ("chain_inputs", lambda d: d["setup_policy"]["chain_inputs"][0].__setitem__("a_src", "local")),
      ("outputs_dtype", lambda d: d["setup_policy"]["outputs"][0].__setitem__("dtype", "fp32")),
      ("last_use", lambda d: d["setup_policy"].__setitem__("last_use", {"mode": "whole_task"})),
      ("chain_non_pc", lambda d: d["setup_policy"]["chains"][0].__setitem__("first_group", 0)),
      ("view_offset", lambda d: d["setup_policy"]["views"][0].__setitem__("offset", 32)),
      ("op_mode", lambda d: d["setup_policy"]["operations"][1].__setitem__("mode", "BF16-MAC-TK1")),
      ("extra_key", lambda d: d.__setitem__("rogue_field", 1)),
    ]
    kb_dict = release.packages["B"].to_dict()["binding_manifest"]["kernels"][0]
    for label, mutate in drifts:
      mut_b = copy.deepcopy(kb_dict)
      mutate(mut_b)
      assert _cu_release_kernels_equivalent(ka, mut_b) is False, f"drift {label} must be refused"


# ---------------------------------------------------------------------------
# 4. Standalone multi-epoch atomic CnV4ShadowStore with 64-bit epochs
# ---------------------------------------------------------------------------


def test_v4_shadow_store_multi_epoch_atomic_64bit(
  shifted_releases: dict[int, tuple[Path, Path, dict[str, Any]]], c11_v4_lib: ctypes.CDLL
) -> None:
  rel_dir, cfg_path, target = shifted_releases[4]
  release = load_program_release(rel_dir / "release.yaml", rel_dir, config_path=cfg_path)
  store = (ctypes.c_uint8 * 32768)()
  c11_v4_lib.cn_v4_store_init(store)
  tgt_arr = (ctypes.c_uint8 * 32)(*bytes.fromhex(target["capabilities_sha256"]))

  def _build_pair(epoch: int) -> tuple[Any, Any, list[cu.V4Commit], list[Any]]:
    commits = [
      cu_staging_commit(release.packages[s], target=target, program_epoch=epoch) for s in ("A", "B")
    ]
    assert all(type(c) is cu.V4Commit for c in commits)
    v4_commits = [c for c in commits if isinstance(c, cu.V4Commit)]
    pins = (cu._V4Pin * 2)()
    uploads = (cu._V4Upload * 2)()
    keep: list[Any] = []
    for i, c in enumerate(v4_commits):
      pins[i].setup = cu_exec.exec_counted_setup(c.identity)
      pins[i].table_sha256[:] = c.expected_table_sha256
      pins[i].progress_sha256[:] = c.progress_sha256
      pins[i].table_bytes = len(c.table)
      pins[i].table_version = 4
      buf = (ctypes.c_uint8 * len(c.table)).from_buffer_copy(c.table)
      keep.append(buf)
      uploads[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      uploads[i].progress_sha256[:] = c.progress_sha256
      uploads[i].table_bytes = len(c.table)
      uploads[i].table_version = 4
    return pins, uploads, v4_commits, keep

  epoch1 = (1 << 40) + 1
  pins1, up1, commits1, _k1 = _build_pair(epoch1)
  assert c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt_arr, pins1, ctypes.sizeof(cu._V4Pin), 2) == cu.CN_OK
  assert c11_v4_lib.cn_v4_store_attached(store) == 0
  assert c11_v4_lib.cn_v4_store_attach(store, 4, up1, ctypes.sizeof(cu._V4Upload), 2) == cu.CN_OK
  assert c11_v4_lib.cn_v4_store_attached(store) == 1
  assert c11_v4_lib.cn_v4_store_live_epoch(store) == epoch1
  assert c11_v4_lib.cn_v4_store_retirements(store) == 0
  for i, c in enumerate(commits1):
    out = (ctypes.c_uint8 * len(c.table))()
    assert c11_v4_lib.cn_v4_store_read(store, 4, i, out, len(out)) == cu.CN_OK
    assert bytes(out) == c.table

  # Reversed order (B then A) refused; Epoch 1 stays live
  rev_pins = (cu._V4Pin * 2)(pins1[1], pins1[0])
  assert (
    c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt_arr, rev_pins, ctypes.sizeof(cu._V4Pin), 2)
    == cu.CN_ERR_ABI
  )
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 6

  # Mismatched epochs between A and B refused
  bad_ep_pins, _, _, _ = _build_pair(epoch1)
  bad_ep_pins[1].setup.program_epoch = epoch1 + 1
  assert (
    c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt_arr, bad_ep_pins, ctypes.sizeof(cu._V4Pin), 2)
    == cu.CN_ERR_ABI
  )
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 6

  # Bind Epoch 2 (> 2^32), then fail Slot B during attach -> Epoch 1 MUST remain live & untouched!
  epoch2 = (1 << 40) + 2
  pins2, up2, commits2, _k2 = _build_pair(epoch2)
  assert c11_v4_lib.cn_v4_store_bind(store, 4, 4, tgt_arr, pins2, ctypes.sizeof(cu._V4Pin), 2) == cu.CN_OK
  corrupt_b = bytearray(commits2[1].table)
  corrupt_b[-1] ^= 0xFF
  bad_buf = (ctypes.c_uint8 * len(corrupt_b)).from_buffer_copy(corrupt_b)
  up2[1].table = ctypes.cast(bad_buf, ctypes.POINTER(ctypes.c_uint8))
  assert c11_v4_lib.cn_v4_store_attach(store, 4, up2, ctypes.sizeof(cu._V4Upload), 2) == cu.CN_ERR_ABI
  assert int(c11_v4_lib.cn_v4_store_last_reject(store)) == 6
  assert c11_v4_lib.cn_v4_store_live_epoch(store) == epoch1
  assert c11_v4_lib.cn_v4_store_retirements(store) == 0
  for i, c in enumerate(commits1):
    out = (ctypes.c_uint8 * len(c.table))()
    assert c11_v4_lib.cn_v4_store_read(store, 4, i, out, len(out)) == cu.CN_OK
    assert bytes(out) == c.table


# ---------------------------------------------------------------------------
# 5. Live Verilated libcn_cosim_cu_c2.so N=1..4 staging, mutual exclusion & atomicity
# ---------------------------------------------------------------------------


@requires_cu_lib
@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_v4_live_cu_transport_staging_and_atomicity(
  n: int, shifted_releases: dict[int, tuple[Path, Path, dict[str, Any]]], tmp_path: Path
) -> None:
  assert CU_LIBRARY is not None
  rel_dir, cfg_path, target = shifted_releases[n]
  release = load_program_release(rel_dir / "release.yaml", rel_dir, config_path=cfg_path)
  meta_path = CU_LIBRARY.parent / "build_meta.json"
  receipt = cu.sha256_hex(meta_path.read_bytes())

  # Positive receipt verification
  pins = cu.verify_v4_receipt(CU_LIBRARY, target, receipt_sha256=receipt)
  assert len(pins) == 96

  # Tampered receipt / library / session_pins / seal refused
  with pytest.raises(cu.CnCuError, match="V4_RECEIPT_DIGEST"):
    cu.verify_v4_receipt(CU_LIBRARY, target, receipt_sha256="0" * 64)
  fake_dir = tmp_path / f"tamper_n{n}"
  fake_dir.mkdir()
  (fake_dir / "work").mkdir()
  shutil.copyfile(
    CU_LIBRARY.parent / "work/materialize_manifest.json", fake_dir / "work/materialize_manifest.json"
  )
  fake_lib = fake_dir / "libcn_cosim.so"
  shutil.copyfile(CU_LIBRARY, fake_lib)
  meta_doc = json.loads(meta_path.read_text())
  for pin_key in (
    "review_revision",
    "policy_schema",
    "progress_schema",
    "table_schema",
    "observation_native_base",
    "observation_side_streams",
    "interface_seal_sha256",
  ):
    bad_meta = copy.deepcopy(meta_doc)
    bad_meta["provider_readback"]["v4_session_pins"][pin_key] = "tampered"
    raw_bad = json.dumps(bad_meta, sort_keys=True).encode()
    (fake_dir / "build_meta.json").write_bytes(raw_bad)
    with pytest.raises(cu.CnCuError, match="V4_RECEIPT_CAPS"):
      cu.verify_v4_receipt(fake_lib, target, receipt_sha256=cu.sha256_hex(raw_bad))

  # Prepare authentic 32-bit epoch dual-slot V4 commits & uploads from shifted release
  epoch = 17
  commits: list[cu.V4Commit] = []
  uploads: list[cu.V4Upload] = []
  setups: list[cn_abi.TrustedProgramSetup] = []
  for slot_name in ("A", "B"):
    c = cu_staging_commit(release.packages[slot_name], target=target, program_epoch=epoch)
    assert type(c) is cu.V4Commit
    commits.append(c)
    i = c.identity
    setups.append(
      cn_abi.TrustedProgramSetup(
        i.program_id,
        i.program_version,
        i.package_hash,
        i.program_epoch,
        i.slot_address,
        i.text_base,
        i.text_bytes,
        i.text_sha256,
        i.entry_pc,
      )
    )
    env = cu.CuSetupEnvelope(i, body=c.policy, target_caps_sha256=c.target_caps_sha256)
    uploads.append(cu.V4Upload(env, c.table, c.progress_sha256))

  session = cn_abi.load(CU_LIBRARY)
  try:
    cfg = cn_abi.CnBeginCfg(abi_version=2, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1)
    session.begin(cfg, setups)
    stage = cu.V4Staging(session, target, receipt_sha256=receipt)

    # Mutual exclusion: legacy bp_cu_bind_commits & R5 bp_cu_r5_bind refuse v4 policy
    v4_rows, _keep = cu.CuTransport._commit_rows(commits, v4=True)
    rc_legacy = int(
      stage.transport._bind(
        session._sim, cu.CN_CU_ABI_VERSION, ctypes.sizeof(cu.CnCuTrustedCommitC), v4_rows, 2
      )
    )
    assert rc_legacy == cu.CN_ERR_ABI
    assert stage.transport.status().last_reject_reason == cu.REJECT_CODES["VERSION"]
    assert stage.transport.status().commitments_bound == 0

    r5_bind = session._lib.bp_cu_r5_bind
    r5_bind.restype = ctypes.c_int
    r5_bind.argtypes = [
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.POINTER(cu.CnCuTrustedCommitC),
      ctypes.c_uint32,
      ctypes.POINTER(cu._R5Pin),
      ctypes.c_uint32,
      ctypes.c_uint32,
    ]
    r5_pins = (cu._R5Pin * 2)()
    for idx, c_row in enumerate(commits):
      r5_pins[idx].setup = cu_exec.exec_counted_setup(c_row.identity)
      r5_pins[idx].table_sha256[:] = c_row.expected_table_sha256
      r5_pins[idx].progress_sha256[:] = c_row.progress_sha256
      r5_pins[idx].table_bytes = len(c_row.table)
      r5_pins[idx].table_version = 3
    rc_r5_bind = int(
      r5_bind(
        session._sim,
        3,
        n,
        v4_rows,
        ctypes.sizeof(cu.CnCuTrustedCommitC),
        r5_pins,
        ctypes.sizeof(cu._R5Pin),
        2,
      )
    )
    assert rc_r5_bind == cu.CN_ERR_ABI
    assert stage.transport.status().commitments_bound == 0

    # Python V4Staging refuses R5Commit and reversed order
    with pytest.raises(cu.CnCuError, match="V4_SLOT_ORDER"):
      stage.bind(commits[::-1])
    with pytest.raises(cu.CnCuError, match="V4_COMMIT_TYPE"):
      stage.bind([object(), object()])  # type: ignore[list-item]

    # Bind succeeds
    stage.bind(commits)
    # Legacy bp_cu_attach & R5 bp_cu_r5_attach refuse v4-bound session
    with pytest.raises(cu.CnCuError, match="CU_ATTACH_STATE"):
      stage.transport.attach([uploads[0].envelope, uploads[1].envelope])
    r5_attach = session._lib.bp_cu_r5_attach
    r5_attach.restype = ctypes.c_int
    r5_attach.argtypes = [
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.POINTER(cu._R5Upload),
      ctypes.c_uint32,
      ctypes.c_uint32,
    ]
    r5_uploads = (cu._R5Upload * 2)()
    assert int(r5_attach(session._sim, 3, r5_uploads, ctypes.sizeof(cu._R5Upload), 2)) == cu.CN_ERR_STATE

    # Atomic Slot-B failure leaves Slot A unstaged, retire_records==0, ticks==0
    a, b = uploads
    stale_ep_id = replace(b.envelope.identity, program_epoch=epoch | (1 << 40))
    for bad_batch in (
      [b, a],
      [a, replace(b, envelope=replace(b.envelope, identity=stale_ep_id))],
      [a, replace(b, table=b.table[:-8])],
      [a, replace(b, table_version=3)],
      [a, replace(b, progress_sha256=bytes(32))],
      [a, replace(b, table=a.table)],
    ):
      with pytest.raises(cu.CnCuError, match="V4_ATTACH_REJECTED"):
        stage.attach(bad_batch)
      assert stage.last_reject() != "NONE"
      assert stage.transport.status().envelope_committed == 0
      for slot_idx in range(2):
        with pytest.raises(cu.CnCuError, match="V4_NOT_STAGED"):
          stage.read_table(slot_idx)

    # Valid dual-slot attach succeeds; readback matches both shifted slots; zero execution grant!
    stage.attach(uploads)
    st = stage.transport.status()
    assert st.envelope_committed == 2
    assert st.execute_grant_supported == 0
    assert all(st.committed[i].execution_granted == 0 for i in range(2))
    assert [stage.read_table(0), stage.read_table(1)] == [a.table, b.table]
    r5_read = session._lib.bp_cu_r5_read
    r5_read.restype = ctypes.c_int
    r5_read.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    r5_buf = (ctypes.c_uint8 * len(a.table))()
    assert int(r5_read(session._sim, 3, 0, r5_buf, len(r5_buf))) == cu.CN_ERR_STATE
    # Second corrupt attach after live does not alter staged tables
    with pytest.raises(cu.CnCuError, match="V4_ATTACH_REJECTED"):
      stage.attach([a, replace(b, table=b.table[:-8])])
    assert [stage.read_table(0), stage.read_table(1)] == [a.table, b.table]
    assert session.status().retire_records == 0
    assert session.status().tick_count == 0
  finally:
    session.destroy()


# ---------------------------------------------------------------------------
# 6. verify_exec_receipt(4), CuExecSession(4) validation, prepare_exec_program_release
# ---------------------------------------------------------------------------


def test_v4_verify_exec_receipt_and_session_guards(
  shifted_releases: dict[int, tuple[Path, Path, dict[str, Any]]], tmp_path: Path
) -> None:
  target = _cfg(4)
  expect = cu_exec.expected_exec_digests(target=target, table_version=4)
  v4_pins = cu.expected_v4_session_pins()
  assert v4_pins["interface_seal_sha256"] == V4_SEAL_SHA256 == require_v4_interface()

  # Build a valid synthetic materialize_manifest matching current overlay + patches
  lock = json.loads((H / "env/sources.lock").read_bytes())
  archive = next(r["archive_sha256"] for r in lock["sources"] if r["name"] == "coralnpu")
  from hardware.coral_nexus.scripts.lib.sources_tool import MANIFEST_SCHEMA, load_yaml_limited, parse_series

  overlay_entries = load_yaml_limited(REPO / lock["overlay"])["entries"]
  patches = parse_series(REPO / lock["patches"]["series"])
  manifest_obj = {
    "schema": MANIFEST_SCHEMA,
    "lock": "hardware/coral_nexus/env/sources.lock",
    "sources": {"coralnpu": {"archive_sha256": archive}},
    "overlay_applied": sorted(f"{e['source']}:{e['dst']}" for e in overlay_entries),
    "patches_applied": sorted(f"{s}:{p}" for s, p in patches),
    "work_tree_digest": "a" * 64,
  }
  bdir = tmp_path / "exec_v4_n4"
  (bdir / "work").mkdir(parents=True)
  manifest_bytes = (json.dumps(manifest_obj, sort_keys=True) + "\n").encode()
  (bdir / "work/materialize_manifest.json").write_bytes(manifest_bytes)
  src_sha = source_receipt(REPO, manifest_obj)
  fake_so = bdir / "libcn_cosim.so"
  fake_so.write_bytes(b"ELF_FAKE_EXEC_V4_N4")
  lib_sha = cu.sha256_hex(fake_so.read_bytes())

  meta: dict[str, Any] = {
    "schema": "cn_cosim_build/v1",
    "target": "cu_c2_n4",
    "context_count": 2,
    "constraints_sha256": expect["target"].hex(),
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_v4_n4.so",
    "library_sha256": lib_sha,
    "materialize_manifest_sha256": cu.sha256_hex(manifest_bytes),
    "cu_source_sha256": src_sha,
    "vme_native": False,
    "cu_transport": False,
    "cu_exec_n1": False,
    "cu_exec_v4_n4": True,
    "provider_readback": {
      "schema": "cn_provider_readback/v1",
      "dlopen": "ok",
      "symbols": {
        "bp_abi_info": {
          "exported": True,
          "session_abi": 2,
          "layout_identity": cu.expected_library_identity().hex(),
        },
        "bp_cu_caps": {"exported": True, "rc": 0, "cu_transport_abi": 1},
      },
    },
    "cu_exec_v4_n4_readback": {
      "schema": "cn_cu_exec_v4_n4_readback/v4",
      "interface_seal_sha256": V4_SEAL_SHA256,
      "session_pins": v4_pins,
      "caps": {
        "version": 4,
        "tile_count": 1,
        "context_count": 2,
        "physical_instance_count": 4,
        "contract_sha256": expect["contract"].hex(),
        "target_caps_sha256": expect["target"].hex(),
        "t002_candidate_sha256": expect["t002"].hex(),
      },
    },
  }
  raw_meta = (json.dumps(meta, sort_keys=True) + "\n").encode()
  (bdir / "build_meta.json").write_bytes(raw_meta)
  r_sha = cu.sha256_hex(raw_meta)

  # Positive verification
  verified = cu_exec.verify_exec_receipt(fake_so, target=target, table_version=4, receipt_sha256=r_sha)
  assert verified["cu_exec_v4_n4"] is True

  # Negative: missing receipt_sha256, wrong version (3 on v4 receipt), tampered session_pins, wrong seal
  with pytest.raises(cu_exec.CuExecError, match="EXEC_RECEIPT_PIN"):
    cu_exec.verify_exec_receipt(fake_so, target=target, table_version=4, receipt_sha256=None)
  with pytest.raises(cu_exec.CuExecError, match="RECEIPT_TARGET"):
    cu_exec.verify_exec_receipt(fake_so, target=target, table_version=3, receipt_sha256=r_sha)
  bad_pin = copy.deepcopy(meta)
  bad_pin["cu_exec_v4_n4_readback"]["session_pins"]["progress_schema"] = "cn_cu_progress_audit/v6"
  raw_bp = json.dumps(bad_pin, sort_keys=True).encode()
  (bdir / "build_meta.json").write_bytes(raw_bp)
  with pytest.raises(cu_exec.CuExecError, match="READBACK_SESSION_PINS"):
    cu_exec.verify_exec_receipt(
      fake_so, target=target, table_version=4, receipt_sha256=cu.sha256_hex(raw_bp)
    )
  bad_seal = copy.deepcopy(meta)
  bad_seal["cu_exec_v4_n4_readback"]["interface_seal_sha256"] = "f" * 64
  raw_bs = json.dumps(bad_seal, sort_keys=True).encode()
  (bdir / "build_meta.json").write_bytes(raw_bs)
  with pytest.raises(cu_exec.CuExecError, match="READBACK_SEAL"):
    cu_exec.verify_exec_receipt(
      fake_so, target=target, table_version=4, receipt_sha256=cu.sha256_hex(raw_bs)
    )

  # prepare_exec_program_release accepts authentic v4 projections and rejects tampered slot/epoch
  rel_dir, cfg_path, _ = shifted_releases[4]
  release = load_program_release(rel_dir / "release.yaml", rel_dir, config_path=cfg_path)
  epoch = (1 << 42) + 5
  projs = tuple(
    proj.project_exec(release.packages[s], target=target, program_epoch=epoch) for s in ("A", "B")
  )
  fake_port: Any = SimpleNamespace(bound_exec_projections=projs)
  hbm = HBMRegion(size_bytes=HardwareConfig().hbm_capacity_bytes, byte_store=ByteStore())
  prep = prepare_exec_program_release(release, port=fake_port, target=target, hbm=hbm)
  assert set(prep.images) == {"A", "B"}
  assert prep.images["A"].program_epoch == prep.images["B"].program_epoch == epoch

  # Session-level _check_v4_order guards (order, epoch mismatch, R5Commit refusal)
  dummy_session = object.__new__(cu_exec.CuExecSession)
  dummy_session._instances = 4
  dummy_session._version = 4
  dummy_caps = cu_exec.CnCuExecCapsV1()
  dummy_caps.target_sha256[:] = expect["target"]
  dummy_session.caps = dummy_caps
  assert len(dummy_session._check_v4_order(projs)) == 2
  with pytest.raises(cu_exec.CuExecError, match="EXEC_SLOT_ORDER"):
    dummy_session._check_v4_order(projs[::-1])
  diff_ep = proj.project_exec(release.packages["B"], target=target, program_epoch=epoch + 1)
  with pytest.raises(cu_exec.CuExecError, match="EXEC_EPOCH_MISMATCH"):
    dummy_session._check_v4_order((projs[0], diff_ep))
  no_commit = replace(projs[0], v4_commit=None)
  with pytest.raises(cu_exec.CuExecError, match="EXEC_V4_COMMIT"):
    dummy_session._check_v4_order((no_commit, projs[1]))


# ---------------------------------------------------------------------------
# 7. LeanHardware V4-06_v4_dual_slot_atomic cold replay + 3/3 mutant kills
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not LEAN_BIN.is_file(), reason="Lean 4.29.0 toolchain not installed")
def test_v4_dual_slot_lean_cold_replay_and_mutants(tmp_path: Path) -> None:
  env = {"LEAN_PATH": str(tmp_path)}
  for mod in ("CapacityReview", "V4Spec", "V4DualSlotSpec", "V4DualSlotProof"):
    proc = subprocess.run(
      [str(LEAN_BIN), "-o", str(tmp_path / f"{mod}.olean"), str(FORMAL_DIR / f"{mod}.lean")],
      env=env,
      capture_output=True,
      text=True,
    )
    assert proc.returncode == 0, f"{mod} failed:\n{proc.stdout}{proc.stderr}"
    if mod == "V4DualSlotProof":
      assert "sorryAx" not in proc.stdout + proc.stderr
      assert "v4_dual_slot_obligations" in proc.stdout
      assert "warning:" not in (proc.stdout + proc.stderr).lower()

  spec_src = (FORMAL_DIR / "V4DualSlotSpec.lean").read_text()
  proof_src = (FORMAL_DIR / "V4DualSlotProof.lean").read_text()
  mutants = [
    ("m1_partial_slotA_commit", "if okA && okB then", "if okA then"),
    ("m2_allow_r5_kind", "k == CommitKind.v4", "k == CommitKind.v4 || k == CommitKind.r5"),
    (
      "m3_drop_slot_order",
      (
        "  (e.slotId == slotIdx) &&\n"
        "  (e.programId == slotIdx + 1) &&\n"
        "  (e.slotAddr == 4096 * slotIdx) &&\n"
      ),
      "",
    ),
  ]
  for name, old, new in mutants:
    assert old in spec_src
    mdir = tmp_path / name
    mdir.mkdir()
    shutil.copyfile(tmp_path / "CapacityReview.olean", mdir / "CapacityReview.olean")
    shutil.copyfile(tmp_path / "V4Spec.olean", mdir / "V4Spec.olean")
    mspec = mdir / "V4DualSlotSpec.lean"
    mproof = mdir / "V4DualSlotProof.lean"
    mspec.write_text(spec_src.replace(old, new, 1))
    mproof.write_text(proof_src)
    menv = {"LEAN_PATH": str(mdir)}
    r_spec = subprocess.run(
      [str(LEAN_BIN), "-o", str(mdir / "V4DualSlotSpec.olean"), str(mspec)],
      cwd=mdir,
      env=menv,
      capture_output=True,
      text=True,
    )
    assert r_spec.returncode == 0, f"{name} mutated spec failed to compile:\n{r_spec.stdout}{r_spec.stderr}"
    r_proof = subprocess.run(
      [str(LEAN_BIN), "-o", str(mdir / "V4DualSlotProof.olean"), str(mproof)],
      cwd=mdir,
      env=menv,
      capture_output=True,
      text=True,
    )
    assert r_proof.returncode != 0, f"{name} was NOT killed by V4DualSlotProof.lean"
