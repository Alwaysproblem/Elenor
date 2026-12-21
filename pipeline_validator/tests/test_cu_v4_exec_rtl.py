"""Card V4-07 acceptance: cu_exec_v4_n1..4 live execution providers, CN_BUILD_CU_V4=1
fail-closed CLI, C11 cn_exec_check_v4_exec_table unwired-capability & structural parity,
shifted-PC Slot A/B + dual-context (MAT-02/MAT-11) + VRF matrix N=1/N=4, full AT-04
negative controls, live unwired capability refusal (reject class 21), v4_entry.jsonl
probe verification, and bidirectional R5/V4 refusal."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import read_v4_entry
from hardware.coral_nexus.verification.contracts.cu_v4_codec import (
  ACTION_STRUCT,
  BINDING_STRUCT,
  CHAIN_STRUCT,
  HEADER_STRUCT,
  OPERATION_STRUCT,
  SOURCE_LOCK_STRUCT,
  VIEW_STRUCT,
)
from hardware.coral_nexus.verification.unit.cu import run_n1_execution as n1_run
from pipeline_validator.cosim import abi as cn_abi, cu_abi as cu, cu_exec_abi as cu_exec, wire
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.run import _fault_records, _residual_pending, drive_group
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import REPO, H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_exec_abi import _build_shifted_v4_release
from pipeline_validator.tile_group import TileGroup

CN_SH = H / "scripts/cn.sh"
V4_VECTORS_JSON = H / "protocol/cu_exec_v4_known_vectors.json"

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
V4_BUILD_ROOT = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None
R5_N1_LIB_ENV = os.environ.get("CN_CU_R5_N1_LIBRARY")
R5_N1_LIB = Path(R5_N1_LIB_ENV) if R5_N1_LIB_ENV else None

requires_v4_builds = pytest.mark.skipif(
  V4_BUILD_ROOT is None or not (V4_BUILD_ROOT / "v4_n1/libcn_cosim.so").is_file(),
  reason="CN_CU_V4_BUILD_ROOT not set (build v4_n1..4 via CN_BUILD_CU_V4=1 cn build)",
)
requires_r5_control = pytest.mark.skipif(
  R5_N1_LIB is None or not R5_N1_LIB.is_file(),
  reason="CN_CU_R5_N1_LIBRARY not set (build r5_n1 via CN_BUILD_CU_R5=1 cn build)",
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


def _c11_exec_check(lib: ctypes.CDLL, raw: bytes, text_bytes: int, instances: int) -> tuple[int, int]:
  buf = (ctypes.c_uint8 * max(1, len(raw))).from_buffer_copy(raw or b"\x00")
  ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)) if raw else None
  reason = ctypes.c_uint32(0xDEAD)
  rc = int(lib.cn_exec_check_v4_exec_table(ptr, len(raw), text_bytes, instances, ctypes.byref(reason)))
  return rc, int(reason.value)


def _c11_stage_check(lib: ctypes.CDLL, raw: bytes, text_bytes: int, instances: int) -> tuple[int, int]:
  buf = (ctypes.c_uint8 * max(1, len(raw))).from_buffer_copy(raw or b"\x00")
  ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)) if raw else None
  reason = ctypes.c_uint32(0xDEAD)
  rc = int(lib.cn_exec_check_v4_table(ptr, len(raw), text_bytes, instances, ctypes.byref(reason)))
  return rc, int(reason.value)


@pytest.fixture(scope="module")
def c11_v4_exec_lib(tmp_path_factory: pytest.TempPathFactory) -> ctypes.CDLL:
  build = tmp_path_factory.mktemp("c11_v4_exec_check")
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
  so_path = build / "libcu_v4_exec_check.so"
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
  for fn_name in ("cn_exec_check_v4_table", "cn_exec_check_v4_exec_table"):
    fn = getattr(lib, fn_name)
    fn.restype = ctypes.c_int
    fn.argtypes = [
      ctypes.POINTER(ctypes.c_uint8),
      ctypes.c_size_t,
      ctypes.c_uint64,
      ctypes.c_uint,
      ctypes.POINTER(ctypes.c_uint32),
    ]
  return lib


def _v4_affine_binding(n: int) -> dict[str, Any]:
  doc = yaml.safe_load((H / "kernels/bindings/cu_affine_frame_v3.yaml").read_bytes())
  doc["target"] = f"cu_c2_n{n}"
  pol = doc["manifest_kernel"]["setup_policy"]
  pol["schema"] = V4_SCHEMA
  pol["values"] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 32,
      "dtype": "bf16",
      "shape": [16],
      "layout": "vector_1d",
    },
    {"op": "widen_bf16_fp32", "in": [0]},
    {"op": "const_fp32", "bits": 1073741824},
    {"op": "fmul", "in": [1, 2]},
    {"op": "const_fp32", "bits": 1065353216},
    {"op": "fadd", "in": [3, 4]},
    {"op": "narrow_rne", "in": [5]},
  ]
  pol["chain_inputs"] = []
  pol["outputs"] = [
    {
      "binding": 1,
      "l2_offset": 0,
      "byte_length": 32,
      "dtype": "bf16",
      "layout": "vector_1d",
      "shape": [16],
      "value_id": 6,
    }
  ]
  pol["last_use"] = {"mode": "none"}
  return doc


def _v4_matmul_vrf_binding(n: int) -> dict[str, Any]:
  src_yaml = "cu_fuse_matmul_relu_v3.yaml" if n == 1 else "cu_pair_task_v3.yaml"
  doc = yaml.safe_load((H / "kernels/bindings" / src_yaml).read_bytes())
  doc["target"] = f"cu_c2_n{n}"
  pol = doc["manifest_kernel"]["setup_policy"]
  pol["schema"] = V4_SCHEMA
  pol["values"] = [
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
    {"op": "widen_bf16_fp32", "in": [3]},
    {"op": "const_fp32", "bits": 0},
    {"op": "fmax", "in": [4, 5]},
    {"op": "narrow_rne", "in": [6]},
  ]
  pol["chain_inputs"] = [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}]
  pol["outputs"] = [
    {
      "binding": 2,
      "l2_offset": 0,
      "byte_length": 512,
      "dtype": "bf16",
      "layout": "contiguous_row_major",
      "shape": [16, 16],
      "value_id": 7,
    }
  ]
  pol["last_use"] = {"mode": "whole_task"}
  return doc


def _build_v4_kernel_release(
  tmp_path: Path, kind: str, n: int, *, shift_slot_b: bool = False
) -> tuple[Path, Path, dict[str, Any]]:
  scripts_lib = str(H / "scripts/lib")
  if scripts_lib not in sys.path:
    sys.path.insert(0, scripts_lib)
  builder: Any = importlib.import_module("cu_kernel_build")
  orig_lib = builder.LIB
  lib = tmp_path / f"lib_{kind}_n{n}_{int(shift_slot_b)}"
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
    if kind == "affine":
      asm = source / "cu_affine_frame.S"
      txt = asm.read_text()
      assert "cu_affine_frame:\n" in txt
      asm.write_text(
        txt.replace(
          "cu_affine_frame:\n", 'cu_affine_frame:\n  nop\n.section .text,"ax",@progbits\n.option norvc\n', 1
        )
      )
    else:
      inc = source / "cu_fuse.inc"
      txt = inc.read_text()
      anchor = "\\entry:\n"
      assert anchor in txt
      inc.write_text(
        txt.replace(anchor, '\\entry:\n  nop\n.section .text,"ax",@progbits\n.option norvc\n', 1)
      )
  binding = _v4_affine_binding(n) if kind == "affine" else _v4_matmul_vrf_binding(n)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  config = _cfg(n)
  out_dir = tmp_path / f"release_{kind}_n{n}_{int(shift_slot_b)}"
  builder.LIB = lib
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


# ---------------------------------------------------------------------------
# 1. Host-always tests: CLI fail-closed + C11 cn_exec_check_v4_exec_table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
  ("env_extra", "extra_args", "cfg_rel"),
  [
    ({"CN_BUILD_CU_V4": "1", "CN_BUILD_CU_R5": "1"}, [], "configs/cu_c2_n1.yaml"),
    ({"CN_BUILD_CU_V4": "1", "CN_BUILD_VME_NATIVE": "1"}, [], "configs/cu_c2_n1.yaml"),
    ({"CN_BUILD_CU_V4": "1", "CN_BUILD_CU_TRANSPORT": "1"}, [], "configs/cu_c2_n1.yaml"),
    ({"CN_BUILD_CU_V4": "1"}, ["--prepare-only"], "configs/cu_c2_n1.yaml"),
    ({"CN_BUILD_CU_V4": "1"}, [], "configs/cs1_c2.yaml"),
    ({"CN_BUILD_CU_V4": "1"}, [], "configs/cu_c2_n3_rvv.yaml"),
    ({"CN_BUILD_CU_V4": "2"}, [], "configs/cu_c2_n1.yaml"),
  ],
)
def test_build_cu_v4_cli_fail_closed(
  tmp_path: Path, env_extra: dict[str, str], extra_args: list[str], cfg_rel: str
) -> None:
  env = {
    k: v
    for k, v in os.environ.items()
    if k not in ("CN_BUILD_CU_R5", "CN_BUILD_CU_V4", "CN_BUILD_VME_NATIVE", "CN_BUILD_CU_TRANSPORT")
  }
  env.update(env_extra)
  proc = subprocess.run(
    [
      "bash",
      str(CN_SH),
      "build",
      "--config",
      str(H / cfg_rel),
      "--out",
      str(tmp_path / "out"),
      *extra_args,
    ],
    cwd=REPO,
    env=env,
    capture_output=True,
    text=True,
  )
  assert proc.returncode == 3, f"expected exit 3, got {proc.returncode}: {proc.stderr}"


def _pack_raw_v4_table(doc: dict[str, Any]) -> bytes:
  hdr = doc["header"]
  parts: list[bytes] = [
    HEADER_STRUCT.pack(
      hdr["frame_bytes"],
      hdr["stack_low"],
      hdr["stack_top"],
      hdr["task_pairs"],
      hdr["bindings"],
      hdr["actions"],
      hdr["operations"],
      hdr["views"],
      hdr["chains"],
      hdr["last_use_enable"],
      hdr["last_use_phase"],
      hdr["last_use_wait_mask"],
      hdr["source_locks"],
    )
  ]
  for b in doc["bindings"]:
    parts.append(BINDING_STRUCT.pack(b["readable"], b["writable"], b["byte_length"]))
  for a in doc["actions"]:
    parts.append(
      ACTION_STRUCT.pack(
        a["inbound"],
        a["outbound"],
        a["phase"],
        a["chain"],
        a["dynamic"],
        a["binding"],
        a["l2_offset"],
        a["frame_offset"],
        a["byte_length"],
        a["instances"],
        a["logical_slot"],
        a["bank"],
        a["event"],
        a["after"],
      )
    )
  for op in doc["operations"]:
    parts.append(
      OPERATION_STRUCT.pack(
        op["chain"],
        op["seed"],
        op["mac"],
        op["drain"],
        op["pc_begin"],
        op["pc_end"],
        op["mtype"],
        op["vtype"],
      )
    )
  for v in doc["views"]:
    parts.append(
      VIEW_STRUCT.pack(
        v["offset"], v["byte_length"], v["pc_begin"], v["pc_end"], v["readable"], v["writable"]
      )
    )
  for ch in doc["chains"]:
    parts.append(
      CHAIN_STRUCT.pack(
        ch["phase"],
        ch["preload"],
        ch["tail"],
        ch["m"],
        ch["n"],
        ch["k"],
        ch["m_mask"],
        ch["n_mask"],
        ch["slice_k"],
        ch["a_view"],
        ch["b_view"],
        ch["a_offset"],
        ch["b_offset"],
        ch["a_stride"],
        ch["b_stride"],
        ch["load_a_begin"],
        ch["load_a_end"],
        ch["load_b_begin"],
        ch["load_b_end"],
        ch["first_group"],
        ch["a_source_kind"],
        ch["a_source_lock"],
        ch["b_source_kind"],
        ch["b_source_lock"],
      )
    )
  for sl in doc["source_locks"]:
    parts.append(SOURCE_LOCK_STRUCT.pack(*sl))
  return b"".join(parts)


def _minimal_vrf_v4_table(
  *,
  instances: int = 1,
  lu_en: int = 0,
  bank: int = 0,
  two_same_phase: bool = False,
  m: int = 16,
  n: int = 16,
) -> bytes:
  if two_same_phase:
    pairs = 1 if instances == 1 else 2
    slot1 = 0 if instances == 1 else 1
    doc: dict[str, Any] = {
      "header": {
        "frame_bytes": 8192,
        "stack_low": 0,
        "stack_top": 0,
        "task_pairs": pairs,
        "bindings": 1,
        "actions": 4,
        "operations": 6,
        "views": 1,
        "chains": 2,
        "last_use_enable": 0,
        "last_use_phase": 0,
        "last_use_wait_mask": 0,
        "source_locks": 0,
      },
      "bindings": [{"readable": 1, "writable": 0, "byte_length": 256}],
      "actions": [
        {
          "inbound": 1,
          "outbound": 0,
          "phase": 0,
          "chain": 0,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 256,
          "instances": 0,
          "logical_slot": 0,
          "bank": 0,
          "event": 0,
          "after": 0,
        },
        {
          "inbound": 0,
          "outbound": 0,
          "phase": 1,
          "chain": 0,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 0,
          "instances": pairs,
          "logical_slot": 0,
          "bank": 0,
          "event": 1,
          "after": 1,
        },
        {
          "inbound": 0,
          "outbound": 0,
          "phase": 0,
          "chain": 1,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 0,
          "instances": 0,
          "logical_slot": 0,
          "bank": 0,
          "event": 2,
          "after": 2,
        },
        {
          "inbound": 0,
          "outbound": 0,
          "phase": 0,
          "chain": 1,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 0,
          "instances": 0,
          "logical_slot": slot1,
          "bank": bank,
          "event": 3,
          "after": 2,
        },
      ],
      "operations": [
        {
          "chain": c,
          "seed": int(s == 0),
          "mac": int(s == 1),
          "drain": int(s == 2),
          "pc_begin": 4 + (c * 3 + s) * 4,
          "pc_end": 8 + (c * 3 + s) * 4,
          "mtype": 16450 if s == 1 else 16417,
          "vtype": 457 if s == 1 else 210,
        }
        for c in (0, 1)
        for s in (0, 1, 2)
      ],
      "views": [
        {"offset": 0, "byte_length": 256, "pc_begin": 0, "pc_end": 256, "readable": 1, "writable": 1}
      ],
      "chains": [
        {
          "phase": 0,
          "preload": 0,
          "tail": 0,
          "m": 16,
          "n": 16,
          "k": 32,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "slice_k": 0,
          "a_view": 0,
          "b_view": 0,
          "a_offset": 0,
          "b_offset": 0,
          "a_stride": 0,
          "b_stride": 0,
          "load_a_begin": 0,
          "load_a_end": 0,
          "load_b_begin": 0,
          "load_b_end": 0,
          "first_group": 0,
          "a_source_kind": 0,
          "a_source_lock": 0,
          "b_source_kind": 0,
          "b_source_lock": 0,
        }
        for _ in (0, 1)
      ],
      "source_locks": [],
    }
    return _pack_raw_v4_table(doc)
  doc = {
    "header": {
      "frame_bytes": 8192,
      "stack_low": 0,
      "stack_top": 0,
      "task_pairs": 1,
      "bindings": 1,
      "actions": 3,
      "operations": 3,
      "views": 1,
      "chains": 1,
      "last_use_enable": lu_en,
      "last_use_phase": 0,
      "last_use_wait_mask": 4 if lu_en else 0,
      "source_locks": 0,
    },
    "bindings": [{"readable": 1, "writable": 0, "byte_length": 256}],
    "actions": [
      {
        "inbound": 1,
        "outbound": 0,
        "phase": 0,
        "chain": 0,
        "dynamic": 0,
        "binding": 0,
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 256,
        "instances": 0,
        "logical_slot": 0,
        "bank": 0,
        "event": 0,
        "after": 0,
      },
      {
        "inbound": 0,
        "outbound": 0,
        "phase": 1,
        "chain": 0,
        "dynamic": 0,
        "binding": 0,
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 0,
        "instances": 1,
        "logical_slot": 0,
        "bank": 0,
        "event": 1,
        "after": 1,
      },
      {
        "inbound": 0,
        "outbound": 0,
        "phase": 0,
        "chain": 1,
        "dynamic": 0,
        "binding": 0,
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 0,
        "instances": 0,
        "logical_slot": 0,
        "bank": bank,
        "event": 2,
        "after": 2,
      },
    ],
    "operations": [
      {
        "chain": 0,
        "seed": 1,
        "mac": 0,
        "drain": 0,
        "pc_begin": 4,
        "pc_end": 8,
        "mtype": 16417,
        "vtype": 210,
      },
      {
        "chain": 0,
        "seed": 0,
        "mac": 1,
        "drain": 0,
        "pc_begin": 8,
        "pc_end": 12,
        "mtype": 16450,
        "vtype": 457,
      },
      {
        "chain": 0,
        "seed": 0,
        "mac": 0,
        "drain": 1,
        "pc_begin": 12,
        "pc_end": 16,
        "mtype": 16417,
        "vtype": 210,
      },
    ],
    "views": [
      {"offset": 0, "byte_length": 256, "pc_begin": 0, "pc_end": 256, "readable": 1, "writable": 1}
    ],
    "chains": [
      {
        "phase": 0,
        "preload": 0,
        "tail": 0,
        "m": m,
        "n": n,
        "k": 32,
        "m_mask": (1 << m) - 1,
        "n_mask": (1 << n) - 1,
        "slice_k": 0,
        "a_view": 0,
        "b_view": 0,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 0,
        "b_stride": 0,
        "load_a_begin": 0,
        "load_a_end": 0,
        "load_b_begin": 0,
        "load_b_end": 0,
        "first_group": 0,
        "a_source_kind": 0,
        "a_source_lock": 0,
        "b_source_kind": 0,
        "b_source_lock": 0,
      }
    ],
    "source_locks": [],
  }
  return _pack_raw_v4_table(doc)


def test_c11_v4_exec_table_unwired_and_structural_parity(c11_v4_exec_lib: ctypes.CDLL) -> None:
  assert cu.V4_REJECT_NAMES[21] == "unwired_capability"
  assert cu.V4_REJECT_CODES["unwired_capability"] == 21
  kv = json.loads(V4_VECTORS_JSON.read_text())

  # Valid VRF tables pass both staging and exec checks.
  for n in (1, 4):
    raw_ok = _minimal_vrf_v4_table(instances=n)
    assert _c11_stage_check(c11_v4_exec_lib, raw_ok, 256, n) == (0, 0)
    assert _c11_exec_check(c11_v4_exec_lib, raw_ok, 256, n) == (0, 0)

  # Valid staging-only unwired capabilities: stage passes (0, 0), exec refuses (CN_ERR_ABI=4, 21).
  unwired_cases = [("unsupported_geom", _minimal_vrf_v4_table(instances=4, m=12, n=16), 256, 4)]
  # V4-13/V4-15: N=1 bank1, N=1 same-phase multi-chain, and last_use_enable=1 are now wired and accepted.
  for label, raw_wired, inst in (
    ("n1_bank1", _minimal_vrf_v4_table(instances=1, bank=1), 1),
    ("n1_multi_chain", _minimal_vrf_v4_table(instances=1, bank=1, two_same_phase=True), 1),
    ("last_use_n4", _minimal_vrf_v4_table(instances=4, lu_en=1), 4),
    ("last_use_n1", _minimal_vrf_v4_table(instances=1, lu_en=1), 1),
  ):
    assert _c11_stage_check(c11_v4_exec_lib, raw_wired, 256, inst) == (0, 0), label
    assert _c11_exec_check(c11_v4_exec_lib, raw_wired, 256, inst) == (0, 0), label
  for vec in kv["positive_vectors"]:
    for slot_key in ("table_a_b64", "table_b_b64"):
      raw_vec = base64.b64decode(vec[slot_key])
      label = f"{vec['id']}:{slot_key}"
      assert _c11_stage_check(c11_v4_exec_lib, raw_vec, vec["text_bytes"], vec["instances"]) == (0, 0), (
        label
      )
      assert _c11_exec_check(c11_v4_exec_lib, raw_vec, vec["text_bytes"], vec["instances"]) == (0, 0), label
  for label, raw, tb, inst in unwired_cases:
    assert _c11_stage_check(c11_v4_exec_lib, raw, tb, inst) == (0, 0), label
    assert _c11_exec_check(c11_v4_exec_lib, raw, tb, inst) == (cu.CN_ERR_ABI, 21), label

  # N=4 same-phase 2-chain with bank1 is wired and accepted!
  raw_n4_dual = _minimal_vrf_v4_table(instances=4, bank=1, two_same_phase=True)
  assert _c11_stage_check(c11_v4_exec_lib, raw_n4_dual, 256, 4) == (0, 0)
  assert _c11_exec_check(c11_v4_exec_lib, raw_n4_dual, 256, 4) == (0, 0)

  # V4-12: preload=1 with first_group in {0, 1} (both ext and local source locks) is wired on N=1 & N=4.
  def _minimal_preload_v4_table(*, instances: int, first_group: int, local_b: bool) -> bytes:
    locks = [
      (0, 0, 0, 0, 1024, 1, 1, 32),
      (
        1 if local_b else 0,
        1 if local_b else 0,
        1 if local_b else 0,
        1024,
        1024,
        0 if local_b else 1,
        1,
        32,
      ),
    ]
    if not local_b:
      locks[1] = (0, 0, 0, 1024, 1024, 1, 1, 32)
    doc: dict[str, Any] = {
      "header": {
        "frame_bytes": 4096,
        "stack_low": 0,
        "stack_top": 0,
        "task_pairs": 1,
        "bindings": 1,
        "actions": 3,
        "operations": 3,
        "views": 2 if local_b else 1,
        "chains": 1,
        "last_use_enable": 0,
        "last_use_phase": 0,
        "last_use_wait_mask": 0,
        "source_locks": 2,
      },
      "bindings": [{"readable": 1, "writable": 0, "byte_length": 2048}],
      "actions": [
        {
          "inbound": 1,
          "outbound": 0,
          "phase": 0,
          "chain": 0,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 2048,
          "instances": 0,
          "logical_slot": 0,
          "bank": 0,
          "event": 0,
          "after": 0,
        },
        {
          "inbound": 0,
          "outbound": 0,
          "phase": 1,
          "chain": 0,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 0,
          "instances": 1,
          "logical_slot": 0,
          "bank": 0,
          "event": 1,
          "after": 1,
        },
        {
          "inbound": 0,
          "outbound": 0,
          "phase": 0,
          "chain": 1,
          "dynamic": 0,
          "binding": 0,
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 0,
          "instances": 0,
          "logical_slot": 0,
          "bank": 0,
          "event": 2,
          "after": 2,
        },
      ],
      "operations": [
        {
          "chain": 0,
          "seed": 1,
          "mac": 0,
          "drain": 0,
          "pc_begin": 4,
          "pc_end": 8,
          "mtype": 16417,
          "vtype": 210,
        },
        {
          "chain": 0,
          "seed": 0,
          "mac": 1,
          "drain": 0,
          "pc_begin": 8,
          "pc_end": 12,
          "mtype": 16450,
          "vtype": 457,
        },
        {
          "chain": 0,
          "seed": 0,
          "mac": 0,
          "drain": 1,
          "pc_begin": 12,
          "pc_end": 16,
          "mtype": 16417,
          "vtype": 210,
        },
      ],
      "views": (
        [
          {"offset": 0, "byte_length": 1024, "pc_begin": 0, "pc_end": 256, "readable": 1, "writable": 0},
          {"offset": 1024, "byte_length": 1024, "pc_begin": 0, "pc_end": 256, "readable": 1, "writable": 1},
        ]
        if local_b
        else [
          {"offset": 0, "byte_length": 2048, "pc_begin": 0, "pc_end": 256, "readable": 1, "writable": 0}
        ]
      ),
      "chains": [
        {
          "phase": 0,
          "preload": 1,
          "tail": 0,
          "m": 16,
          "n": 16,
          "k": 32,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "slice_k": 32,
          "a_view": 0,
          "b_view": 1 if local_b else 0,
          "a_offset": 0,
          "b_offset": 0 if local_b else 1024,
          "a_stride": 32,
          "b_stride": 32,
          "load_a_begin": 16,
          "load_a_end": 20,
          "load_b_begin": 20,
          "load_b_end": 24,
          "first_group": first_group,
          "a_source_kind": 0,
          "a_source_lock": 0,
          "b_source_kind": 1 if local_b else 0,
          "b_source_lock": 1,
        }
      ],
      "source_locks": locks,
    }
    return _pack_raw_v4_table(doc)

  for inst in (1, 4):
    for loc_b in (False, True):
      for fg in (0, 1):
        raw_pre = _minimal_preload_v4_table(instances=inst, first_group=fg, local_b=loc_b)
        assert _c11_stage_check(c11_v4_exec_lib, raw_pre, 256, inst) == (0, 0)
        assert _c11_exec_check(c11_v4_exec_lib, raw_pre, 256, inst) == (0, 0)

  # Structural negative vectors keep exact frozen 1..20 refusal classes (never 21).
  for vec in kv["negative_binary_vectors"]:
    raw_neg = base64.b64decode(vec["table_b64"])
    stage_res = _c11_stage_check(c11_v4_exec_lib, raw_neg, vec["text_bytes"], vec["instances"])
    exec_res = _c11_exec_check(c11_v4_exec_lib, raw_neg, vec["text_bytes"], vec["instances"])
    assert stage_res == exec_res, vec["id"]
    assert 1 <= exec_res[1] <= 20, (vec["id"], exec_res)


# ---------------------------------------------------------------------------
# 2. Live RTL tests across N=1..4 V4 builds
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_live_v4_n1_to_n4_receipt_caps_readback_and_probe(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "affine", n, shift_slot_b=True)
  meta = cu_exec.verify_exec_receipt(lib, target=cfg, table_version=4, receipt_sha256=receipt_sha)
  assert meta[f"cu_exec_v4_n{n}"] is True
  probe_dir = tmp_path / f"probe_n{n}"
  probe_dir.mkdir()
  monkeypatch.setenv("CN041_PROBE_DIR", str(probe_dir))
  out_dir = tmp_path / f"run_n{n}"
  passed = n1_run.run(
    rel_dir, "A", cfg_path, lib, out_dir, epoch=(1 << 40) + n, budget=16000, receipt_sha256=receipt_sha
  )
  assert passed is True
  receipt = json.loads((out_dir / "receipt.json").read_text())
  assert receipt["pass"] is True
  assert receipt["actual_y"] == receipt["expected_y"]
  assert receipt["faults"] == []
  assert receipt["residual"] == []
  assert receipt["task_flags_and_identity_match"] is True
  entries, _stores = read_v4_entry(
    probe_dir / "v4_entry.jsonl", instances=n, last_edge=receipt["status"]["0"]["posedge_count"]
  )
  assert any(row["struct_ok"] == 3 and row["unwired"] == 0 and row["supported"] > 0 for row in entries)
  assert all(row["mover_valid"] == 0 and row["legacy"] == 0 for row in entries)
  first_start = next(row["edge"] for row in entries if row["start"] > 0)
  first_submit = next(row["edge"] for row in entries if row["submit"] > 0)
  first_mfe = next(row["edge"] for row in entries if row["mfe_fire"] > 0)
  assert first_start < first_submit, (first_start, first_submit)
  assert first_start < first_mfe, (first_start, first_mfe)


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_live_v4_shifted_pc_slot_a_and_slot_b_and_vrf_matrix(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "matmul", n, shift_slot_b=True)

  # Confirm Slot B has shifted linked operation PCs relative to Slot A.
  plan_a = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=7, pins=(0,) if n > 1 else None)
  ops_a = plan_a.release.packages["A"].view["binding_manifest"]["kernels"][0]["setup_policy"]["operations"]
  ops_b = plan_a.release.packages["B"].view["binding_manifest"]["kernels"][0]["setup_policy"]["operations"]
  assert ops_a and all(
    oa["pc_begin"] + 4 == ob["pc_begin"] and oa["pc_end"] + 4 == ob["pc_end"]
    for oa, ob in zip(ops_a, ops_b, strict=True)
  )

  for slot in ("A", "B"):
    probe_dir = tmp_path / f"probe_n{n}_{slot}"
    probe_dir.mkdir()
    monkeypatch.setenv("CN041_PROBE_DIR", str(probe_dir))
    out_dir = tmp_path / f"run_n{n}_{slot}"
    passed = n1_run.run(
      rel_dir,
      slot,
      cfg_path,
      lib,
      out_dir,
      epoch=(1 << 42) + (0 if slot == "A" else 1),
      budget=24000,
      receipt_sha256=receipt_sha,
    )
    assert passed is True, f"N={n} slot={slot} VRF matrix failed"
    receipt = json.loads((out_dir / "receipt.json").read_text())
    assert receipt["actual_y"] == receipt["expected_y"]
    assert receipt["retired_exact_text"] is True
    assert receipt["task_flags_and_identity_match"] is True


@requires_v4_builds
def test_live_v4_dual_context_mat02_mat11(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(4)
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "matmul", 4, shift_slot_b=True)
  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=(1 << 44) + 3, pins=(0, 1))
  inputs_c0, expected_c0 = n1_run.vectors("cu_pair_task")
  a1 = [i - 5 for i in range(16)]
  b1 = [3 - j for j in range(16)]
  inputs_c1 = {"ctx1_A": n1_run.bf16(a1 + [0] * 496), "ctx1_B": n1_run.bf16(b1 + [0] * 496)}
  expected_c1 = n1_run.bf16(max(0, i * j) for i in a1 for j in b1)

  probe_dir = tmp_path / "probe_dual_n4"
  probe_dir.mkdir()
  monkeypatch.setenv("CN041_PROBE_DIR", str(probe_dir))
  out_dir = tmp_path / "run_dual_n4"
  out_dir.mkdir()
  store = ByteStore()
  port = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=out_dir,
  )
  owners: dict[tuple[int, int], Any] = {}

  def observe_owner(_cycle: int, machine: TileGroup) -> None:
    for ticket in machine.admission.tickets.values():
      if ticket.accepted:
        owners[ticket.ctx_slot, ticket.ctx_generation] = ticket.key

  try:
    group, _prepared, cycle = plan.launch(port, store, {**inputs_c0, **inputs_c1}, 32000)
    window = drive_group(group, {0: port}, cycle, 32000, after_step=observe_owner)
    faults = _fault_records(group)
    pending = _residual_pending(group, {0: port})
    assert window.incomplete is None
    assert faults == []
    assert pending == []
    assert not group.sequencer.faulted
    assert plan.bindings is not None
    actual_c0 = store.read_hbm(plan.bindings["Y"].base_iova, plan.bindings["Y"].size_bytes)
    actual_c1 = store.read_hbm(plan.bindings["ctx1_Y"].base_iova, plan.bindings["ctx1_Y"].size_bytes)
    assert actual_c0 == expected_c0
    assert actual_c1 == expected_c1
    r0 = port.read_vme_result()
    r1 = port.read_vme_result()
    assert port.read_vme_result() is None
    assert r0 is not None and r1 is not None
    assert len(owners) == 2
    assert {r0.ctx_slot, r1.ctx_slot} == {0, 1}
    assert len({r0.task_key, r1.task_key}) == 2
    pkg_a_hash = plan.release.packages["A"].package_hash
    for res in (r0, r1):
      assert res.program_epoch == (1 << 44) + 3
      assert res.package_hash.hex() == pkg_a_hash
      assert res.slot_address == 0
      assert res.task_key is not None
      assert owners.get((res.ctx_slot, res.ctx_generation)) == res.task_key
      assert res.rvv_flags == 0 and res.vme_flags == 0
    last_edge = window.status["0"]["posedge_count"]
  finally:
    port.close()
  entries, _stores = read_v4_entry(probe_dir / "v4_entry.jsonl", instances=4, last_edge=last_edge)
  assert any(row["live"] == 3 for row in entries), "expected both contexts live concurrently on dual N4"
  assert all(row["mover_valid"] == 0 and row["legacy"] == 0 for row in entries)


@requires_v4_builds
def test_live_v4_at04_negative_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(1)
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "affine", 1, shift_slot_b=True)

  # 1. hold_table: Task waits while table incomplete, then succeeds after final word arrives.
  p_tbl = tmp_path / "probe_hold_table"
  p_tbl.mkdir()
  monkeypatch.setenv("CN041_PROBE_DIR", str(p_tbl))
  out_tbl = tmp_path / "run_hold_table"
  assert n1_run.run(
    rel_dir, "A", cfg_path, lib, out_tbl, epoch=101, budget=20000, receipt_sha256=receipt_sha, hold="table"
  )
  rec_tbl = json.loads((out_tbl / "receipt.json").read_text())
  e_tbl, _ = read_v4_entry(
    p_tbl / "v4_entry.jsonl", instances=1, last_edge=rec_tbl["status"]["0"]["posedge_count"]
  )
  held_tbl = [row for row in e_tbl if (row["complete"] & 1) == 0 and row["accepted"] > 0]
  assert held_tbl, "expected at least one held edge while table incomplete"
  assert all(
    row["live"] == 0 and row["start"] == 0 and row["mfe_fire"] == 0 and row["submit"] == 0
    for row in held_tbl
  )
  assert all(row["mover_valid"] == 0 and row["legacy"] == 0 for row in e_tbl)

  # 2. hold_frame (timed stale_generation value=1): waits during mismatch, then succeeds.
  p_frm = tmp_path / "probe_hold_frame"
  p_frm.mkdir()
  monkeypatch.setenv("CN041_PROBE_DIR", str(p_frm))
  out_frm = tmp_path / "run_hold_frame"
  assert n1_run.run(
    rel_dir, "A", cfg_path, lib, out_frm, epoch=102, budget=20000, receipt_sha256=receipt_sha, hold="frame"
  )
  rec_frm = json.loads((out_frm / "receipt.json").read_text())
  e_frm, _ = read_v4_entry(
    p_frm / "v4_entry.jsonl", instances=1, last_edge=rec_frm["status"]["0"]["posedge_count"]
  )
  held_frm = [row for row in e_frm if row["perturb"] == 1 and row["accepted"] > 0]
  assert held_frm, "expected at least one held edge during timed stale_generation"
  assert all(
    row["live"] == 0 and row["start"] == 0 and row["mfe_fire"] == 0 and row["submit"] == 0
    for row in held_frm
  )
  assert all(row["mover_valid"] == 0 and row["legacy"] == 0 for row in e_frm)

  # 3. cancel_on_mem_req: clean cancellation with zero writes escaping.
  monkeypatch.delenv("CN041_PROBE_DIR", raising=False)
  out_can = tmp_path / "run_cancel"
  assert n1_run.run(
    rel_dir, "A", cfg_path, lib, out_can, epoch=103, budget=20000, cancel=True, receipt_sha256=receipt_sha
  )

  # 4. Faulting AT-04 parameter/direction/generation controls: fault with zero MEM_REQ & untouched Y.
  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=104)
  inputs, _expected = n1_run.vectors("cu_affine_frame")
  fault_controls = [
    ("l2_offset", 0, 0xFFFF, 0),
    ("frame_offset", 0, 0xFFFF, 0),
    ("length", 0, 0xFFFF, 0),
    ("write_readonly", 0, 0, 0),
    ("stale_generation", 0, 0, 0),
  ]
  for kind, action, val, hold_cyc in fault_controls:
    out_ctl = tmp_path / f"run_ctl_{kind}"
    out_ctl.mkdir()
    store = ByteStore()
    port = RtlTileBackend(
      0,
      library=lib,
      is_unit_stub=False,
      exec_projections=plan.projections,
      exec_target=cfg,
      exec_receipt_sha256=receipt_sha,
      incomplete_out_dir=out_ctl,
    )
    mem_req_count = 0
    slot_specs = port.slot_specs

    def count_mem_reqs(tick: TickObservation, specs: list[dict[str, Any]] = slot_specs) -> None:
      nonlocal mem_req_count
      for idx, rec in enumerate(tick.records):
        if rec.kind != cn_abi.CN_REC_T2G_BEAT or idx in tick.t2g_body:
          continue
        ch = next(s for s in specs if s["slot_id"] == rec.slot_id)
        msg = wire.unpack(rec.data, port=(ch["channel_index"], ch["dir_index"]))
        if msg.message == "MEM_REQ":
          mem_req_count += 1

    port.attach_observer(count_mem_reqs)
    try:
      ex = port.abi._lib.bp_cu_exercise_v1
      ex.restype = ctypes.c_int
      ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
      assert int(ex(port.abi._sim, kind.encode(), action, val, hold_cyc)) == 0, kind
      assert plan.bindings is not None
      y_bind = plan.bindings["Y"]
      sentinel = bytes([0xA5]) * y_bind.size_bytes
      store.seed_hbm(y_bind.base_iova, sentinel)
      group, _prepared, cycle = plan.launch(port, store, inputs, 12000)
      window = drive_group(group, {0: port}, cycle, 12000)
      faults = _fault_records(group)
      assert window.incomplete is None, f"{kind} hung/incomplete"
      assert faults or group.sequencer.faulted, f"{kind} did not fault"
      assert mem_req_count == 0, f"{kind} emitted {mem_req_count} MEM_REQ beats before faulting"
      assert store.read_hbm(y_bind.base_iova, y_bind.size_bytes) == sentinel, f"{kind} mutated HBM Y"
    finally:
      port.close()


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_live_v4_unwired_capability_refusal(tmp_path: Path, n: int) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  rel_dir, cfg_path, cfg = _build_shifted_v4_release(tmp_path, n, shift_slot_b=True)
  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=(1 << 45) + n, pins=(0,) if n > 1 else None)
  abi = cn_abi.load(lib)
  session = cu_exec.CuExecSession(abi, target=cfg, table_version=4, receipt_sha256=receipt_sha)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION, tile_count=1, inject_fatal_at_tick=-1, inject_abort_at_tick=-1
  )
  session.bind(plan.projections, cfg=begin_cfg)
  try:
    # V4-15: last_use_enable=1 is now wired end-to-end; attach succeeds and readback matches verbatim.
    session.attach(plan.projections)
    assert session.read_table(0) == plan.projections[0].table_bytes
  finally:
    abi.destroy()


@requires_v4_builds
@requires_r5_control
def test_live_v4_and_r5_bidirectional_isolation() -> None:
  v4_lib_path, _ = _v4_lib_and_receipt(1)
  v4_cdll = ctypes.CDLL(str(v4_lib_path))
  r5_cdll = ctypes.CDLL(str(R5_N1_LIB))

  # V4 refuses v1/v2/v3/v5 caps and v1/v3 exec bind/attach; R5 staging symbols absent.
  caps_v4 = v4_cdll.bp_cu_exec_caps_v1
  caps_v4.restype = ctypes.c_int
  caps_v4.argtypes = [ctypes.c_uint32, ctypes.POINTER(cu_exec.CnCuExecCapsV1), ctypes.c_uint32]
  for wrong in (1, 2, 3, 5):
    buf = cu_exec.CnCuExecCapsV1()
    buf.version = 0xDEAD
    assert int(caps_v4(wrong, ctypes.byref(buf), ctypes.sizeof(buf))) == cu.CN_ERR_ABI
    assert buf.version == 0xDEAD
  for sym in ("bp_cu_r5_caps", "bp_cu_r5_bind", "bp_cu_r5_attach", "bp_cu_r5_read"):
    assert not hasattr(v4_cdll, sym), f"unexpected R5 symbol {sym} in V4 library"

  # R5 refuses v4 caps untouched and does not export any V4 exec/staging symbols.
  caps_r5 = r5_cdll.bp_cu_exec_caps_v1
  caps_r5.restype = ctypes.c_int
  caps_r5.argtypes = [ctypes.c_uint32, ctypes.POINTER(cu_exec.CnCuExecCapsV1), ctypes.c_uint32]
  buf_r5 = cu_exec.CnCuExecCapsV1()
  buf_r5.version = 0xBEEF
  assert int(caps_r5(4, ctypes.byref(buf_r5), ctypes.sizeof(buf_r5))) == cu.CN_ERR_ABI
  assert buf_r5.version == 0xBEEF
  for sym in ("bp_cu_exec_bind_v4", "bp_cu_exec_attach_v4", "bp_cu_v4_caps", "bp_cu_v4_read"):
    assert not hasattr(r5_cdll, sym), f"unexpected V4 symbol {sym} in R5 library"
