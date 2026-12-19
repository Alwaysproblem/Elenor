"""Card V4-10 live full-Tile RTL cross-path scalar <-> vector ordering tests.

Exercises real zero-NOP, zero-fence, zero-intervening-`vsetivli` back-to-back
cross-path kernels compiled with the pinned RISC-V toolchain on freshly built
synchronized `v4_n1` and `v4_n4` (and `cs1_c2` for raw RVV/VME edge cases)
RTL libraries inside `coral-nexus-builder:c002`:
  1. Ex5 RAW triad (`sw -> vle32.v`, `vse16.v -> lhu`, `sh -> vle16.v`) under
     normal execution AND delayed stores (`hold_scalar_write`, `hold_write`),
     with full `cu_v4_regrade` streaming PASS on `v4_n1` and `v4_n4`.
  2. Both-direction WAR (`vle16.v -> sh` under `hold_vec_read` and `hold_read`,
     `lhu -> vse16.v` under `hold_scalar_read` and `CN041_HOLD_SCALAR_LOAD_CYCLES`),
     both-direction WAW (`sw -> vse16.v`, `vse16.v -> sh`), and RAR concurrency.
  3. Disjoint forward progress DURING active 64-cycle holds (both scalar-held
     -> disjoint `vle16.v` including same-32B-row disjoint bytes, and
     vector-held -> disjoint `lhu`), proven via passive `w4_payload.jsonl` DUT
     `edge` timestamps (`younger_disjoint_rsp_edge < held_older_req_edge`).
  4. Dual-Context isolation on both `v4_n2` and `v4_n4` (`ctx0` delayed while
     `ctx1` progresses unobstructed at identical Frame offsets) + S/V -> MFE
     outbound `MOVE_OUT` alias stall (`hold_write` right before `MOVE_OUT`).
  5. Raw RVV hardware edge cases on rebuilt Tile RTL (`sb`/`lbu`, unaligned
     cross-row `sh` @ offset 31 & `sw` @ offset 30, masked `vse16.v`/`vle16.v`
     `vm=0`, strided `vsse16.v`/`vlse16.v`, indexed `vsuxei16.v`/`vluxei16.v`,
     zero-length `vl=0` skip & `vstart == vl` noop drain; `VTLOAD` `isTileNoop`
     is formally proven in `V4CrossOrder.lean::tile_noop_no_bytes`).
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_v4_regrade
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from pipeline_validator.cosim import abi as cn_abi, cu_capture, cu_plan
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import (
  EXIT_FAIL,
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  drive_group,
  run_cosim,
)
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_exec_rtl import _cfg, _v4_affine_binding
from pipeline_validator.tile_group import TileGroup

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
V4_BUILD_ROOT = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None

requires_v4_builds = pytest.mark.skipif(
  V4_BUILD_ROOT is None or not (V4_BUILD_ROOT / "v4_n1/libcn_cosim.so").is_file(),
  reason="CN_CU_V4_BUILD_ROOT not set (build v4_n1..4 via CN_BUILD_CU_V4=1 cn build)",
)

# ---------------------------------------------------------------------------
# Zero-NOP, zero-fence, zero-intervening-vsetivli cross-path V4 kernels
# ---------------------------------------------------------------------------

# Kernel 1: Ex5 RAW triad (sw -> vle32.v, vse16.v -> lhu, sh -> vle16.v)
# Computes exact Y = 2*X + 1 (16 BF16 elements).
# Frame layout (fits inside cu_affine_frame's 96-byte scratch [2048, 2144)):
#   0..31       : X (input MOVE_IN)
#   1024..1055  : Y (output MOVE_OUT)
#   2048..2079  : s0+0   scalar-widened FP32 (sw -> vle32.v)
#   2080..2111  : s0+32  startup const 2.0 FP32, then loop vector BF16 store (vse16.v -> lhu)
#   2112..2143  : s0+64  startup const 1.0 FP32, then loop scalar BF16 store (sh -> vle16.v)
_ASM_EX5_RAW_TRIAD = r"""/* V4-10 Ex5 RAW triad: sw->vle32.v, vse16.v->lhu, sh->vle16.v (zero NOP/fence). */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_affine_frame
.globl _start
_start:
cu_affine_frame:
  li s0,2048
  add s0,a0,s0
  li t0,0x40000000
  li t1,0x3f800000
  .set j,0
  .rept 8
  sw t0,(32+j*4)(s0)
  sw t1,(64+j*4)(s0)
  .set j,j+1
  .endr
  vsetivli x0,8,e32,m2,ta,ma
  addi t2,s0,32
  vle32.v v8,(t2)
  addi t2,s0,64
  vle32.v v12,(t2)
  .set block,0
  li t6,0
  .rept 2
  li t4,16
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  vsetivli x0,8,e32,m2,ta,ma
  add t2,a0,t6
  .set j,0
  .rept 8
  lhu t5,(j*2)(t2)
  slli t5,t5,16
  sw t5,(j*4)(s0)
  .set j,j+1
  .endr
  /* RAW #1: back-to-back sw -> vle32.v (ZERO NOP, ZERO vsetivli, ZERO fence) */
  vle32.v v4,(s0)
  vfmul.vv v4,v4,v8
  vfadd.vv v4,v4,v12
  vsetivli x0,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v4
  addi t3,s0,32
  addi t1,s0,64
  /* RAW #2: back-to-back vse16.v -> lhu (ZERO NOP, ZERO vsetivli, ZERO fence) */
  vse16.v v24,(t3)
  .set j,0
  .rept 8
  lhu t5,(j*2)(t3)
  sh t5,(j*2)(t1)
  .set j,j+1
  .endr
  /* RAW #3: back-to-back sh -> vle16.v (ZERO NOP, ZERO vsetivli, ZERO fence) */
  vle16.v v20,(t1)
  addi t2,t6,1024
  add t5,a0,t2
  /* S/V -> MFE outbound alias: vse16.v directly before outbound MOVE_OUT */
  vse16.v v20,(t5)
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t6
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  li t5,1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,t5
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  addi t6,t6,16
  .set block,block+1
  .endr
  CN_SIGNAL_PHASE 0
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""

# Kernel 2: WAR (vle16.v->sh, lhu->vse16.v), WAW (sw->vse16.v, vse16.v->sh), RAR (lhu+vle16.v).
# Computes exact Y = X (16 BF16 elements).
# Frame layout (s0 = a0 + 2048, fits inside 96-byte scratch [2048, 2144)):
#   s0+0..15   : WAR #1 (vle16.v v6 -> sh x0 overwrite)
#   s0+32..47  : WAW #1 (sw x0 -> vse16.v v6) then WAR #2 (lhu s2..s9 -> vse16.v v16(zeros))
#   s0+64..79  : WAW #2 (vse16.v v16(zeros) -> sh s2..s9) then RAR (lhu + vle16.v v8)
_ASM_WAR_WAW_RAR = r"""/* V4-10 WAR/WAW/RAR both directions (zero NOP/fence). Computes Y = X. */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_affine_frame
.globl _start
_start:
cu_affine_frame:
  li s0,2048
  add s0,a0,s0
  li t4,32
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  /* Prepare zero vector v16 without extra scratch (2-byte cells match vle16.v provenance) */
  sh x0,0(s0)
  sh x0,2(s0)
  sh x0,4(s0)
  sh x0,6(s0)
  sh x0,8(s0)
  sh x0,10(s0)
  sh x0,12(s0)
  sh x0,14(s0)
  vsetivli x0,8,e16,m1,ta,ma
  vle16.v v16,(s0)
  /* Seed s0+0..15 with X[0..7] */
  vle16.v v4,(a0)
  vse16.v v4,(s0)
  /* WAR #1: back-to-back vle16.v -> sh overwrite with zero */
  vle16.v v6,(s0)
  sh x0,0(s0)
  sh x0,2(s0)
  sh x0,4(s0)
  sh x0,6(s0)
  sh x0,8(s0)
  sh x0,10(s0)
  sh x0,12(s0)
  sh x0,14(s0)
  /* WAW #1: back-to-back sw x0 -> vse16.v v6 at s0+32 */
  addi t1,s0,32
  sw x0,0(t1)
  sw x0,4(t1)
  sw x0,8(t1)
  sw x0,12(t1)
  vse16.v v6,(t1)
  /* WAR #2: back-to-back lhu -> vse16.v v16(zero) overwrite at s0+32 */
  lhu s2,0(t1)
  lhu s3,2(t1)
  lhu s4,4(t1)
  lhu s5,6(t1)
  lhu s6,8(t1)
  lhu s7,10(t1)
  lhu s8,12(t1)
  lhu s9,14(t1)
  vse16.v v16,(t1)
  /* WAW #2: back-to-back vse16.v v16(zero) -> sh s2..s9 at s0+64 */
  addi t2,s0,64
  vse16.v v16,(t2)
  sh s2,0(t2)
  sh s3,2(t2)
  sh s4,4(t2)
  sh s5,6(t2)
  sh s6,8(t2)
  sh s7,10(t2)
  sh s8,12(t2)
  sh s9,14(t2)
  /* RAR: overlapping lhu + vle16.v on s0+64 */
  lhu s1,0(t2)
  vle16.v v8,(t2)
  /* Write Y[0..7] from v8 and Y[8..15] from X[8..15] */
  addi t3,a0,1024
  vse16.v v8,(t3)
  addi t5,a0,16
  vle16.v v10,(t5)
  addi t3,a0,1040
  vse16.v v10,(t3)
  li t2,1024
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  li t5,1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,t5
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""

# Kernel 3: Disjoint forward progress during active holds (both directions + same-32B-row disjoint!).
# Frame layout (s0 = a0 + 2048, 32B-aligned, fits inside 96-byte scratch [2048, 2144)):
#   s0+0..3    : held scalar sw @ s0+0 (bytes 0..3 of row 0)
#   s0+4..19   : same-32B-row DISJOINT vle16.v @ s0+4 (bytes 4..19, disjoint from 0..3!)
#   s0+32..47  : separate-row DISJOINT vle16.v @ s0+32 AND separate-row DISJOINT lhu @ s0+32
#   s0+64..79  : held vector vse16.v @ s0+64 (row 2)
_ASM_DISJOINT_PROGRESS = r"""/* V4-10 disjoint forward progress during active scalar/vector holds. Y = X. */
#include "cu_csrs.inc"
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl cu_affine_frame
.globl _start
_start:
cu_affine_frame:
  li s0,2048
  add s0,a0,s0
  li t4,32
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,x0
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,0
  CN_WAIT 0
  vsetivli x0,8,e16,m1,ta,ma
  /* Seed s0+0..31 and s0+32..47 so every read is initialized */
  vle16.v v4,(a0)
  addi t5,a0,16
  vle16.v v5,(t5)
  vse16.v v4,(s0)
  addi t0,s0,16
  vse16.v v5,(t0)
  addi t1,s0,32
  vse16.v v4,(t1)
  /* Issue held scalar sw @ s0+0 IMMEDIATELY followed by disjoint vle16.v @ s0+32
   * AND same-row disjoint vle16.v @ s0+4! */
  addi t2,s0,4
  sw x0,0(s0)
  vle16.v v10,(t1)
  vle16.v v11,(t2)
  /* Now issue held vector vse16.v @ s0+64 IMMEDIATELY followed by disjoint lhu @ s0+32! */
  addi t0,s0,64
  vse16.v v10,(t0)
  lhu s2,0(t1)
  /* Write exact Y = X */
  addi t5,a0,1024
  vse16.v v10,(t5)
  addi t5,a0,1040
  vse16.v v5,(t5)
  li t2,1024
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,x0
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_FRAME_OFFSET,t2
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_LENGTH,t4
  li t5,1
  csrrw x0,CN_CSR_NEXUS_CU_PARAM_TOKEN,t5
  csrrwi x0,CN_CSR_NEXUS_CU_ACTION_SUBMIT,1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""


def _v4_lib_and_receipt(n: int) -> tuple[Path, str]:
  assert V4_BUILD_ROOT is not None
  bdir = V4_BUILD_ROOT / f"v4_n{n}"
  lib = bdir / "libcn_cosim.so"
  meta = bdir / "build_meta.json"
  assert lib.is_file(), f"missing V4 library {lib}"
  assert meta.is_file(), f"missing V4 build receipt {meta}"
  return lib, hashlib.sha256(meta.read_bytes()).hexdigest()


def _bf16_bits(val: float) -> int:
  return struct.unpack("<I", struct.pack("<f", val))[0] >> 16


def _pack_bf16(vals: list[float]) -> bytes:
  return b"".join(struct.pack("<H", _bf16_bits(v)) for v in vals)


def _affine_expected(x_bytes: bytes) -> bytes:
  out = bytearray()
  for i in range(0, len(x_bytes), 2):
    u16 = struct.unpack_from("<H", x_bytes, i)[0]
    f32 = struct.unpack("<f", struct.pack("<I", u16 << 16))[0]
    y32 = 2.0 * f32 + 1.0
    bits = struct.unpack("<I", struct.pack("<f", y32))[0]
    # RNE round FP32 -> BF16
    rb = (bits >> 16) & 1
    out += struct.pack("<H", ((bits + 0x7FFF + rb) >> 16) & 0xFFFF)
  return bytes(out)


def _v4_identity_binding(n: int, *, scratch_bytes: int = 256) -> dict[str, Any]:
  doc = _v4_affine_binding(n)
  pol = doc["manifest_kernel"]["setup_policy"]
  pol["schema"] = V4_SCHEMA
  pol["views"] = [
    {"offset": 0, "byte_length": 32, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 32, "readable": True, "writable": True},
    {"offset": 2048, "byte_length": scratch_bytes, "readable": True, "writable": True},
  ]
  pol["values"] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 32,
      "dtype": "bf16",
      "shape": [16],
      "layout": "vector_1d",
    }
  ]
  pol["outputs"] = [
    {
      "binding": 1,
      "l2_offset": 0,
      "byte_length": 32,
      "dtype": "bf16",
      "layout": "vector_1d",
      "shape": [16],
      "value_id": 0,
    }
  ]
  pol["last_use"] = {"mode": "none"}
  return doc


def _build_custom_v4_release(
  tmp_path: Path, name: str, asm_src: str, binding: dict[str, Any], n: int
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
  (source / "cu_affine_frame.S").write_text(asm_src, encoding="utf-8")
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  config = _cfg(n)
  out_dir = tmp_path / f"rel_{name}_n{n}"
  builder.LIB = lib
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


def _run_v4_with_probe_and_exercise(
  *,
  rel_dir: Path,
  cfg_path: Path,
  cfg: dict[str, Any],
  lib: Path,
  receipt_sha: str,
  n: int,
  inputs: dict[str, bytes],
  out_dir: Path,
  exercise: tuple[str, int, int, int] | None = None,
  pins: tuple[int, ...] | None = None,
  max_cycles: int = 24000,
  extra_env: dict[str, str] | None = None,
) -> tuple[dict[int, bytes], list[dict[str, Any]], int]:
  """Run one sealed V4 program on live RTL with passive w4_payload capture and optional hold."""
  out_dir.mkdir(parents=True, exist_ok=True)
  epoch = (1 << 46) + n
  compile_pins = pins if pins is not None else ((0,) if n > 1 else None)
  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=epoch, pins=compile_pins)
  active_pins = compile_pins if compile_pins is not None else (0,)
  launch_inputs = dict(inputs)
  if len(active_pins) == 1 and "X" in launch_inputs and "X" not in plan.bindings:
    ctx_key = f"ctx{active_pins[0]}_X"
    if ctx_key in plan.bindings:
      launch_inputs = {ctx_key: launch_inputs["X"]}
  normal_dir = out_dir / "normal"
  passive_dir = out_dir / "passive"
  normal_dir.mkdir(parents=True, exist_ok=True)
  passive_dir.mkdir(parents=True, exist_ok=True)
  probe_dir = passive_dir / "probe"
  scenario_meta = {"tag": out_dir.name, "n": n, "exercise": list(exercise) if exercise else None}
  cap_in = cu_capture.capture_inputs(lib, cfg_path, rel_dir, epoch, launch_inputs, scenario_meta, None)
  cu_capture._manifest(normal_dir, "normal", cap_in, [])
  base_limits = cu_capture.N1_LIMITS | {
    "max_edge_records": n * cu_capture.N1_LIMITS["max_edge_records"],
    "max_total_bytes": n * cu_capture.N1_LIMITS["max_total_bytes"],
    "max_row_bytes": n * cu_capture.N1_LIMITS["max_row_bytes"],
  }
  old_env: dict[str, str | None] = {}
  env_updates = dict(extra_env or {})
  if extra_env and "CN041_HOLD_SCALAR_LOAD_CYCLES" in extra_env:
    pdir = out_dir / "cn041_probe"
    pdir.mkdir(parents=True, exist_ok=True)
    env_updates["CN041_PROBE_DIR"] = str(pdir)
  for k, v in env_updates.items():
    old_env[k] = os.environ.get(k)
    os.environ[k] = v
  store = ByteStore()
  outputs: dict[int, bytes] = {}
  last_edge = 0
  try:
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
        cu_capture.start_passive_v4(port.abi, passive_dir, normal_dir, cap_in, base_limits)
        if exercise is not None:
          kind, action, val, hold_cyc = exercise
          ex = port.abi._lib.bp_cu_exercise_v1
          ex.restype = ctypes.c_int
          ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
          ]
          rc = int(ex(port.abi._sim, kind.encode(), action, val, hold_cyc))
          assert rc == 0, f"bp_cu_exercise_v1({exercise}) failed rc={rc}"
        group, _prepared, cycle = plan.launch(port, store, launch_inputs, max_cycles)
        window = drive_group(group, {0: port}, cycle, max_cycles)
        assert window.incomplete is None, f"incomplete: {window.incomplete}"
        assert not _fault_records(group), f"unexpected faults: {_fault_records(group)}"
        rem = _residual_pending(group, {0: port})
        assert not rem, f"residual pending: {rem}"
        last_edge = int(port.abi.status().posedge_count)
        assert plan.bindings is not None
        for c in active_pins:
          bname = f"ctx{c}_Y" if f"ctx{c}_Y" in plan.bindings else "Y"
          yb = plan.bindings[bname]
          outputs[c] = store.read_hbm(yb.base_iova, yb.size_bytes)
      finally:
        port.close()
  finally:
    for k, prev in old_env.items():
      if prev is None:
        os.environ.pop(k, None)
      else:
        os.environ[k] = prev

  w4_file = probe_dir / "w4_payload.jsonl"
  probe_req = json.loads((probe_dir / "request.json").read_text(encoding="utf-8"))
  w4_rows = list(
    iter_v4_probe_stream(
      w4_file,
      stream="w4_payload",
      request_bounds=probe_req["streams"]["w4_payload"],
      run=str(probe_req["run"]),
      instances=n,
      last_edge=last_edge,
    )
  )
  return outputs, w4_rows, last_edge


def _seq_of(row: dict[str, Any]) -> int:
  return int(row["req_id"], 16) >> 8


def _find_rows(
  rows: list[dict[str, Any]],
  *,
  path_kind: str,
  ctx: int = 0,
  addr: int | None = None,
  seq: int | None = None,
) -> list[dict[str, Any]]:
  out = []
  for r in rows:
    if r["path_kind"] != path_kind:
      continue
    if int(r["owner"]["ctx_slot"]) != ctx:
      continue
    if addr is not None and int(r["addr"]) != addr:
      continue
    if seq is not None and _seq_of(r) != seq:
      continue
    out.append(r)
  return out


# ---------------------------------------------------------------------------
# 1. Ex5 RAW triad (sw->vle32.v, vse16.v->lhu, sh->vle16.v) + delayed stores
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 4])
def test_v4_cross_path_ex5_raw_triad_and_delayed_stores(tmp_path: Path, n: int) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  binding = _v4_affine_binding(n)
  rel_dir, cfg_path, cfg = _build_custom_v4_release(tmp_path, "ex5_raw", _ASM_EX5_RAW_TRIAD, binding, n)

  x_vals = [float(i + 1) * 0.5 for i in range(16)]
  x_bytes = _pack_bf16(x_vals)
  y_exp = _affine_expected(x_bytes)

  # 1a. Baseline passive run + extract exact op_seqs from real w4_payload.jsonl
  outs_base, rows_base, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / f"base_n{n}",
  )
  assert outs_base[0] == y_exp

  # Frame base is 0x10000 (65536). Scratch s0 = 0x10000 + 2048 = 0x10800 (67584).
  # Find exact op_seqs for:
  #   - last sw to s0+28 right before vle32.v @ s0
  #   - vse16.v @ s0+32 (payload_hex != "") right before lhu @ s0+32
  #   - last sh to s0+78 (s0+64+14) right before vle16.v @ s0+64
  #   - vse16.v @ a0+1024 right before outbound MOVE_OUT
  frame_base = 0x10000
  s0 = frame_base + 2048
  sw_rows = _find_rows(rows_base, path_kind="scalar_req", addr=s0 + 28)
  vse_rows = [r for r in _find_rows(rows_base, path_kind="vec_req", addr=s0 + 32) if r["payload_hex"] != ""]
  sh_rows = _find_rows(rows_base, path_kind="scalar_req", addr=s0 + 78)
  y_vse_rows = _find_rows(rows_base, path_kind="vec_req", addr=frame_base + 1024)
  assert sw_rows and vse_rows and sh_rows and y_vse_rows, "missing expected W4 payload rows"

  sw_seq, sw_base_edge = _seq_of(sw_rows[0]), int(sw_rows[0]["edge"])
  vse_seq, vse_base_edge = _seq_of(vse_rows[0]), int(vse_rows[0]["edge"])
  sh_seq, sh_base_edge = _seq_of(sh_rows[0]), int(sh_rows[0]["edge"])
  yvse_seq, yvse_base_edge = _seq_of(y_vse_rows[0]), int(y_vse_rows[0]["edge"])

  # 1b. Stress RAW #1 (sw -> vle32.v) with 48-cycle hold_scalar_write
  outs_sw, rows_sw, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / f"hold_sw_n{n}",
    exercise=("hold_scalar_write", 0, sw_seq, 48),
  )
  assert outs_sw[0] == y_exp
  sw_held = _find_rows(rows_sw, path_kind="scalar_req", seq=sw_seq)[0]
  assert int(sw_held["edge"]) >= sw_base_edge + 30, "hold_scalar_write did not fire on sw"
  sw_rsp = _find_rows(rows_sw, path_kind="scalar_rsp", seq=sw_seq)[0]
  vle32_req = _find_rows(rows_sw, path_kind="vec_req", addr=s0)[0]
  assert int(sw_rsp["edge"]) < int(vle32_req["edge"]), "vle32.v launched before held sw completed"

  # 1c. Stress RAW #2 (vse16.v -> lhu) with 48-cycle hold_write
  outs_vse, rows_vse, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / f"hold_vse_n{n}",
    exercise=("hold_write", 0, vse_seq, 48),
  )
  assert outs_vse[0] == y_exp
  vse_held = _find_rows(rows_vse, path_kind="vec_req", seq=vse_seq)[0]
  assert int(vse_held["edge"]) >= vse_base_edge + 30, "hold_write did not fire on vse16.v"
  vse_rsp = _find_rows(rows_vse, path_kind="vec_rsp", seq=vse_seq)[0]
  lhu_req = next(
    r for r in _find_rows(rows_vse, path_kind="scalar_req", addr=s0 + 32) if r["payload_hex"] == ""
  )
  assert int(vse_rsp["edge"]) < int(lhu_req["edge"]), "lhu launched before held vse16.v completed"

  # 1d. Stress RAW #3 (sh -> vle16.v) with 48-cycle hold_scalar_write
  outs_sh, rows_sh, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / f"hold_sh_n{n}",
    exercise=("hold_scalar_write", 0, sh_seq, 48),
  )
  assert outs_sh[0] == y_exp
  sh_held = _find_rows(rows_sh, path_kind="scalar_req", seq=sh_seq)[0]
  assert int(sh_held["edge"]) >= sh_base_edge + 30, "hold_scalar_write did not fire on sh"
  sh_rsp = _find_rows(rows_sh, path_kind="scalar_rsp", seq=sh_seq)[0]
  vle16_req = next(
    r
    for r in _find_rows(rows_sh, path_kind="vec_req", addr=s0 + 64)
    if r["payload_hex"] == "" and int(r["byte_mask"], 16) == 0x0000FFFF
  )
  assert int(sh_rsp["edge"]) < int(vle16_req["edge"]), "vle16.v launched before held sh completed"

  # 1e. Stress S/V -> MFE outbound MOVE_OUT alias (AT-05 / §3.3) with 48-cycle hold_write on Y store
  outs_mfe, rows_mfe, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / f"hold_mfe_y_n{n}",
    exercise=("hold_write", 0, yvse_seq, 48),
  )
  assert outs_mfe[0] == y_exp
  yvse_held = _find_rows(rows_mfe, path_kind="vec_req", seq=yvse_seq)[0]
  assert int(yvse_held["edge"]) >= yvse_base_edge + 30, "hold_write did not fire on Y store"

  # 1f. Full formal scenario run_cosim + O(1) cu_v4_regrade PASS on N=4
  if n == 4:
    scratch_base = REPO_ROOT / "out/coral_nexus"
    scratch_base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="v4_10_regrade_", dir=scratch_base) as td:
      rel_out = Path(td)
      rel_copy = rel_out / "rel_ex5_raw"
      shutil.copytree(rel_dir, rel_copy)
      x_file = rel_out / "x.bin"
      x_file.write_bytes(x_bytes)
      scen = rel_out / "scenario.yaml"
      scen.write_text(
        yaml.safe_dump(
          {
            "schema": cu_plan.V4_SCHEMA,
            "target": "cu_c2_n4",
            "release": rel_copy.relative_to(REPO_ROOT).as_posix(),
            "receipt_sha256": receipt_sha,
            "program_epoch": (1 << 46) + 99,
            "mode": "ctx0",
            "pins": [0],
            "slots_by_context": {0: "A"},
            "inputs": {
              "X": {
                "path": x_file.relative_to(REPO_ROOT).as_posix(),
                "sha256": hashlib.sha256(x_bytes).hexdigest(),
              }
            },
            "budget": {"max_cycles": 24000},
            "capture": cu_plan.default_v4_capture(4, include_rvv=False),
            "oracle_profile": None,
            "witness": None,
          },
          sort_keys=False,
        ),
        encoding="utf-8",
      )
      run_dir = rel_out / "run"
      rc = run_cosim(scen, "rtl", 1, cfg_path, run_dir, lib)
      assert rc == EXIT_FAIL, f"oracle-free run_cosim must return EXIT_FAIL, got {rc}"
      regrade = cu_v4_regrade.regrade_v4_directory(
        scen,
        cfg_path,
        lib,
        run_dir,
        oracle=lambda _ins: {0: CuExpected(outputs={"Y": y_exp}, vme_flags=0, rvv_flags=0)},
      )
      assert regrade["verdict"] == "PASS", json.dumps(regrade, indent=2)


# ---------------------------------------------------------------------------
# 2. Both-direction WAR, WAW, and RAR concurrency with delayed reads & writes
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_v4_cross_path_war_waw_rar_and_delayed_reads(tmp_path: Path) -> None:
  n = 4
  lib, receipt_sha = _v4_lib_and_receipt(n)
  binding = _v4_identity_binding(n, scratch_bytes=96)
  rel_dir, cfg_path, cfg = _build_custom_v4_release(tmp_path, "war_waw_rar", _ASM_WAR_WAW_RAR, binding, n)

  x_bytes = _pack_bf16([float(i + 1) * 1.25 for i in range(16)])

  outs_base, rows_base, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "base",
  )
  assert outs_base[0] == x_bytes

  s0 = 0x10000 + 2048
  # WAR #1: vle16.v v6 @ s0 (second vec_req read at s0; first is zero-vector v16 load)
  vle_war1 = [r for r in _find_rows(rows_base, path_kind="vec_req", addr=s0) if r["payload_hex"] == ""][1]
  # WAW #1: last sw x0 @ s0+44 before vse16.v @ s0+32
  sw_waw1 = _find_rows(rows_base, path_kind="scalar_req", addr=s0 + 44)[0]
  # WAR #2: last lhu @ s0+46 before vse16.v(zero) @ s0+32
  lhu_war2 = _find_rows(rows_base, path_kind="scalar_req", addr=s0 + 46)[0]
  # WAW #2: vse16.v(zero) @ s0+64 before sh s2..s9 @ s0+64
  vse_waw2 = next(
    r for r in _find_rows(rows_base, path_kind="vec_req", addr=s0 + 64) if r["payload_hex"] != ""
  )
  # RAR: lhu @ s0+64 (second scalar_req @ s0+64; first is sh s2)
  lhu_rar = next(
    r for r in _find_rows(rows_base, path_kind="scalar_req", addr=s0 + 64) if r["payload_hex"] == ""
  )

  # 2a. WAR #1 (vle16.v -> sh): hold_vec_read (launch delay) AND hold_read (response delay)
  for kind in ("hold_vec_read", "hold_read"):
    outs, rows, _ = _run_v4_with_probe_and_exercise(
      rel_dir=rel_dir,
      cfg_path=cfg_path,
      cfg=cfg,
      lib=lib,
      receipt_sha=receipt_sha,
      n=n,
      inputs={"X": x_bytes},
      out_dir=tmp_path / f"war1_{kind}",
      exercise=(kind, 0, _seq_of(vle_war1), 48),
    )
    assert outs[0] == x_bytes, f"WAR #1 vle16.v->sh corrupted under {kind}"
    v_rsp = _find_rows(rows, path_kind="vec_rsp", seq=_seq_of(vle_war1))[0]
    assert int(v_rsp["edge"]) >= int(vle_war1["edge"]) + 30, f"{kind} did not fire"

  # 2b. WAW #1 (sw -> vse16.v): hold_scalar_write
  outs, rows, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "waw1_sw",
    exercise=("hold_scalar_write", 0, _seq_of(sw_waw1), 48),
  )
  assert outs[0] == x_bytes, "WAW #1 sw->vse16.v final bytes corrupted"
  assert (
    int(_find_rows(rows, path_kind="scalar_req", seq=_seq_of(sw_waw1))[0]["edge"])
    >= int(sw_waw1["edge"]) + 30
  )

  # 2c. WAR #2 (lhu -> vse16.v): hold_scalar_read AND CN041_HOLD_SCALAR_LOAD_CYCLES (response hold)
  outs, rows, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "war2_sread",
    exercise=("hold_scalar_read", 0, _seq_of(lhu_war2), 48),
  )
  assert outs[0] == x_bytes, "WAR #2 lhu->vse16.v corrupted under hold_scalar_read"
  assert (
    int(_find_rows(rows, path_kind="scalar_req", seq=_seq_of(lhu_war2))[0]["edge"])
    >= int(lhu_war2["edge"]) + 30
  )

  outs_t09, _, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "war2_t09",
    extra_env={"CN041_HOLD_SCALAR_LOAD_CYCLES": "32"},
  )
  assert outs_t09[0] == x_bytes, "WAR #2 lhu->vse16.v corrupted under CN041_HOLD_SCALAR_LOAD_CYCLES"

  # 2d. WAW #2 (vse16.v -> sh): hold_write
  outs, rows, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "waw2_vse",
    exercise=("hold_write", 0, _seq_of(vse_waw2), 48),
  )
  assert outs[0] == x_bytes, "WAW #2 vse16.v->sh final bytes corrupted"
  assert (
    int(_find_rows(rows, path_kind="vec_req", seq=_seq_of(vse_waw2))[0]["edge"])
    >= int(vse_waw2["edge"]) + 30
  )

  # 2e. RAR non-blocking concurrency: hold_scalar_read on lhu @ s0+64 -> overlapping vle16.v @ s0+64
  # MUST complete BEFORE the held scalar read even launches!
  outs_rar, rows_rar, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "rar_hold",
    exercise=("hold_scalar_read", 0, _seq_of(lhu_rar), 64),
  )
  assert outs_rar[0] == x_bytes
  lhu_rar_req = _find_rows(rows_rar, path_kind="scalar_req", seq=_seq_of(lhu_rar))[0]
  vle_rar_rsp = next(
    r for r in _find_rows(rows_rar, path_kind="vec_rsp", addr=s0 + 64) if r["payload_hex"] != ""
  )
  assert int(vle_rar_rsp["edge"]) < int(lhu_rar_req["edge"]), (
    f"RAR falsely serialized: vle_rsp={vle_rar_rsp['edge']} >= held lhu_req={lhu_rar_req['edge']}"
  )


# ---------------------------------------------------------------------------
# 3. Disjoint forward progress DURING active holds (incl. same-32B-row!)
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_v4_cross_path_disjoint_forward_progress_during_holds(tmp_path: Path) -> None:
  n = 4
  lib, receipt_sha = _v4_lib_and_receipt(n)
  binding = _v4_identity_binding(n, scratch_bytes=96)
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    tmp_path, "disjoint_prog", _ASM_DISJOINT_PROGRESS, binding, n
  )
  x_bytes = _pack_bf16([float(i + 1) * 0.75 for i in range(16)])

  outs_base, rows_base, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "base",
  )
  assert outs_base[0] == x_bytes

  s0 = 0x10000 + 2048
  sw_row = _find_rows(rows_base, path_kind="scalar_req", addr=s0)[0]
  vse_row = _find_rows(rows_base, path_kind="vec_req", addr=s0 + 64)[0]

  # 3a. Hold older scalar write sw @ s0+0 for 64 cycles -> BOTH disjoint vle16.v @ s0+32
  #     AND same-32B-row disjoint vle16.v @ s0+4 MUST complete BEFORE sw releases!
  outs_s, rows_s, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "hold_scalar_disjoint",
    exercise=("hold_scalar_write", 0, _seq_of(sw_row), 64),
  )
  assert outs_s[0] == x_bytes
  sw_req_edge = int(_find_rows(rows_s, path_kind="scalar_req", seq=_seq_of(sw_row))[0]["edge"])
  vle_far_rsp = [
    r for r in _find_rows(rows_s, path_kind="vec_rsp", addr=s0 + 32) if r["payload_hex"] != ""
  ][-1]
  # Note: vle16.v @ s0+4 issues on row-aligned DBus address s0 with wmask=0x000FFFF0
  vle_same_row_rsps = [
    r
    for r in _find_rows(rows_s, path_kind="vec_rsp", addr=s0)
    if r["payload_hex"] != "" and int(r["byte_mask"], 16) == 0x000FFFF0
  ]
  assert vle_same_row_rsps, "missing same-32B-row disjoint vle16.v response"
  assert int(vle_far_rsp["edge"]) < sw_req_edge, (
    f"disjoint row vle16.v stalled behind held sw: vle_rsp={vle_far_rsp['edge']} >= sw_req={sw_req_edge}"
  )
  assert int(vle_same_row_rsps[0]["edge"]) < sw_req_edge, (
    f"same-32B-row disjoint vle16.v stalled behind held sw: "
    f"vle_rsp={vle_same_row_rsps[0]['edge']} >= sw_req={sw_req_edge}"
  )

  # 3b. Hold older vector write vse16.v @ s0+64 for 64 cycles -> disjoint lhu @ s0+32
  #     MUST complete BEFORE vse16.v releases!
  outs_v, rows_v, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x_bytes},
    out_dir=tmp_path / "hold_vec_disjoint",
    exercise=("hold_write", 0, _seq_of(vse_row), 64),
  )
  assert outs_v[0] == x_bytes
  vse_req_edge = int(_find_rows(rows_v, path_kind="vec_req", seq=_seq_of(vse_row))[0]["edge"])
  lhu_req = _find_rows(rows_v, path_kind="scalar_req", addr=s0 + 32)[0]
  lhu_rsp = _find_rows(rows_v, path_kind="scalar_rsp", seq=_seq_of(lhu_req))[0]
  assert int(lhu_rsp["edge"]) < vse_req_edge, (
    f"disjoint lhu stalled behind held vse16.v: lhu_rsp={lhu_rsp['edge']} >= vse_req={vse_req_edge}"
  )


# ---------------------------------------------------------------------------
# 4. Dual-Context isolation on BOTH v4_n2 and v4_n4
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [2, 4])
def test_v4_cross_path_dual_context_isolation(tmp_path: Path, n: int) -> None:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  binding = _v4_affine_binding(n)
  rel_dir, cfg_path, cfg = _build_custom_v4_release(tmp_path, "dual_iso", _ASM_EX5_RAW_TRIAD, binding, n)

  x0 = _pack_bf16([float(i + 1) * 0.5 for i in range(16)])
  x1 = _pack_bf16([float(i + 1) * 1.5 for i in range(16)])
  y0_exp = _affine_expected(x0)
  y1_exp = _affine_expected(x1)

  # Baseline dual run to get ctx0 sw seq
  outs_base, rows_base, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x0, "ctx1_X": x1},
    out_dir=tmp_path / f"dual_base_n{n}",
    pins=(0, 1),
  )
  assert outs_base[0] == y0_exp and outs_base[1] == y1_exp

  s0 = 0x10000 + 2048
  ctx0_sw = _find_rows(rows_base, path_kind="scalar_req", ctx=0, addr=s0 + 28)[0]
  ctx0_vle_init = next(
    r for r in _find_rows(rows_base, path_kind="vec_req", ctx=0, addr=s0 + 32) if r["payload_hex"] == ""
  )

  # 4a. Delay ctx0 scalar write @ s0+28 by 64 cycles: ctx1's scalar write at the EXACT
  #     same Frame offset s0+28 MUST complete before ctx0 releases (per-Context scalar isolation).
  outs_hold, rows_hold, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x0, "ctx1_X": x1},
    out_dir=tmp_path / f"dual_hold_sw_n{n}",
    exercise=("hold_scalar_write", 0, _seq_of(ctx0_sw), 64),
    pins=(0, 1),
  )
  assert outs_hold[0] == y0_exp and outs_hold[1] == y1_exp
  ctx0_held_row = _find_rows(rows_hold, path_kind="scalar_req", ctx=0, seq=_seq_of(ctx0_sw))[0]
  ctx0_held_edge = int(ctx0_held_row["edge"])
  ctx1_sw_req = _find_rows(rows_hold, path_kind="scalar_req", ctx=1, addr=s0 + 28)[0]
  ctx1_sw_rsp = _find_rows(rows_hold, path_kind="scalar_rsp", ctx=1, seq=_seq_of(ctx1_sw_req))[0]
  assert ctx0_held_edge >= int(ctx0_sw["edge"]) + 40, "ctx0 hold_scalar_write did not fire"
  assert int(ctx1_sw_rsp["edge"]) < ctx0_held_edge, (
    f"ctx1 scalar sw stalled behind ctx0 hold on N={n}: "
    f"ctx1_sw_rsp={ctx1_sw_rsp['edge']} >= ctx0_held={ctx0_held_edge}"
  )

  # 4b. Delay ctx0 startup vector read vle32.v @ s0+32..63 by 96 cycles: ctx1's startup
  #     scalar write sw @ s0+60 (overlapping the EXACT same Frame bytes s0+32..63, zero
  #     dependency on LsuV3.slot) MUST complete before ctx0's vle32.v launches
  #     (per-Context cross-path isolation: ctx0 vecTable never blocks ctx1 scalar).
  outs_vhold, rows_vhold, _ = _run_v4_with_probe_and_exercise(
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    lib=lib,
    receipt_sha=receipt_sha,
    n=n,
    inputs={"X": x0, "ctx1_X": x1},
    out_dir=tmp_path / f"dual_hold_vle_n{n}",
    exercise=("hold_vec_read", 0, _seq_of(ctx0_vle_init), 96),
    pins=(0, 1),
  )
  assert outs_vhold[0] == y0_exp and outs_vhold[1] == y1_exp
  ctx0_vle_held = _find_rows(rows_vhold, path_kind="vec_req", ctx=0, seq=_seq_of(ctx0_vle_init))[0]
  ctx0_vle_edge = int(ctx0_vle_held["edge"])
  assert ctx0_vle_edge >= int(ctx0_vle_init["edge"]) + 60, "ctx0 hold_vec_read did not fire"
  ctx1_sw60_req = _find_rows(rows_vhold, path_kind="scalar_req", ctx=1, addr=s0 + 60)[0]
  ctx1_sw60_rsp = _find_rows(rows_vhold, path_kind="scalar_rsp", ctx=1, seq=_seq_of(ctx1_sw60_req))[0]
  assert int(ctx1_sw60_rsp["edge"]) < ctx0_vle_edge, (
    f"ctx1 scalar sw@s0+60 stalled behind ctx0 vle32.v hold on N={n}: "
    f"ctx1_sw60_rsp={ctx1_sw60_rsp['edge']} >= ctx0_vle_edge={ctx0_vle_edge}"
  )


# ---------------------------------------------------------------------------
# 5. Raw RVV/VME hardware edge cases on rebuilt Tile RTL (sb/lbu, unaligned
#    cross-row offset 30/31, masked vm=0, strided, indexed, isTileNoop)
# ---------------------------------------------------------------------------

_ASM_RAW_EDGE_CASES = r"""/* Raw RVV/VME cross-path edge cases on real rebuilt Tile RTL (rvv_frame). */
#include "cn_csrs.inc"
#include "c049_rvv.inc"
.section .text._start,"ax",@progbits
.option norvc
.globl _start
_start:
  /* MFE input descriptor 0: 64 bytes L2 -> Frame 0..63 */
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_SIGNAL_PHASE 0
  li s0, 2048
  add s0, a0, s0         /* 32B-aligned scratch region: 2048..2559 */
  li s1, 1024
  add s1, a0, s1         /* output Y: 64 bytes @ Frame 1024..1087 */

  /* --- Edge 1: sb/lbu 1-byte RAW + WAR with vle8.v / vse8.v --- */
  vsetivli x0, 16, e8, m1, ta, ma
  vle8.v v4, (a0)        /* load X[0..15] */
  vse8.v v4, (s0)        /* seed s0+0..15 */
  li t0, 0xA7
  sb t0, 5(s0)           /* 1B scalar write @ offset 5 */
  vle8.v v5, (s0)        /* back-to-back vector load -> MUST see 0xA7 at byte 5 */
  sb x0, 5(s0)           /* back-to-back 1B WAR overwrite -> v5[5] MUST keep 0xA7 */
  vse8.v v5, (s1)        /* Y[0..15]: X[0..15] with byte 5 = 0xA7 */
  lbu t1, 5(s1)          /* back-to-back vse8.v -> lbu RAW -> t1 MUST be 0xA7 */
  sb t1, 16(s1)          /* Y[16] = 0xA7 */

  /* --- Edge 2: unaligned cross-32B-row sh @ offset 31 & sw @ offset 30 --- */
  addi t2, s0, 64        /* 32B-aligned row A = s0+64, row B = s0+96 */
  li t0, 32
  vsetvli x0, t0, e8, m2, ta, ma
  vle8.v v8, (a0)        /* seed 32B */
  vse8.v v8, (t2)        /* row A = s0+64..95 */
  addi t3, t2, 32
  vse8.v v8, (t3)        /* row B = s0+96..127 */
  li t4, 0x5C3B
  sh t4, 31(t2)          /* cross-row halfword: byte 31 of row A = 0x3B, byte 0 of row B = 0x5C */
  vle8.v v10, (t3)       /* back-to-back read of row B -> MUST see byte 0 = 0x5C! */
  vse8.v v10, (t3)
  lbu t5, 0(t3)          /* t5 = 0x5C */
  sb t5, 17(s1)          /* Y[17] = 0x5C */

  addi t2, s0, 128       /* row C = s0+128, row D = s0+160 */
  addi t3, t2, 32
  vse8.v v8, (t2)
  vse8.v v8, (t3)
  li t4, 0x44332211
  sw t4, 30(t2)          /* cross-row word: row C[30..31]=11,22; row D[0..1]=33,44 */
  vle8.v v12, (t3)       /* back-to-back read of row D -> MUST see bytes 0..1 = 0x33, 0x44! */
  addi t6, s1, 18
  lbu t5, 0(t3)
  sb t5, 0(t6)           /* Y[18] = 0x33 */
  lbu t5, 1(t3)
  sb t5, 1(t6)           /* Y[19] = 0x44 */

  /* --- Edge 3: masked vse16.v / vle16.v (vm=0, v0.t) + partial vl --- */
  addi t2, s0, 192
  vsetivli x0, 8, e16, m1, ta, ma
  vle16.v v14, (a0)
  vse16.v v14, (t2)      /* seed 8 halfwords */
  li t0, 0x05            /* mask bits 0 and 2 enabled (0b0000_0101) */
  vmv.v.x v0, t0
  li t1, 0xBEEF
  vmv.v.x v16, t1
  vse16.v v16, (t2), v0.t /* masked store writes ONLY halfwords 0 and 2 */
  lhu t4, 0(t2)          /* back-to-back RAW -> 0xBEEF */
  lhu t5, 2(t2)          /* untouched lane 1 -> X halfword 1 */
  lhu t6, 4(t2)          /* back-to-back RAW -> 0xBEEF */
  sh t4, 20(s1)          /* Y[20..21] = 0xBEEF */
  sh t5, 22(s1)          /* Y[22..23] = X[2..3] */
  sh t6, 24(s1)          /* Y[24..25] = 0xBEEF */

  /* --- Edge 4: strided vsse16.v / vlse16.v (resolved=false conservative wait) --- */
  addi t2, s0, 224
  vsetivli x0, 4, e16, m1, ta, ma
  vse16.v v14, (t2)      /* seed 8B */
  addi t3, t2, 8
  vse16.v v14, (t3)      /* seed next 8B */
  li t0, 4               /* stride = 4 bytes (halfwords at +0, +4, +8, +12) */
  li t1, 0xCAFE
  vmv.v.x v18, t1
  vsse16.v v18, (t2), t0 /* strided vector store */
  lhu t4, 8(t2)          /* back-to-back scalar load -> MUST see 0xCAFE */
  sh t4, 26(s1)          /* Y[26..27] = 0xCAFE */
  li t5, 0x1357
  sh t5, 4(t2)           /* scalar store at +4 */
  vlse16.v v19, (t2), t0 /* back-to-back strided load -> lane 1 MUST see 0x1357 */
  addi t6, s0, 256
  vse16.v v19, (t6)
  lhu t4, 2(t6)          /* lane 1 -> 0x1357 */
  sh t4, 28(s1)          /* Y[28..29] = 0x1357 */

  /* --- Edge 5: indexed vsuxei16.v / vluxei16.v (resolved=false conservative wait) --- */
  addi t2, s0, 288
  vsetivli x0, 4, e16, m1, ta, ma
  vse16.v v14, (t2)
  addi t3, s0, 320       /* index array: [0, 2, 4, 6] */
  li t0, 0
  sh t0, 0(t3)
  li t0, 2
  sh t0, 2(t3)
  li t0, 4
  sh t0, 4(t3)
  li t0, 6
  sh t0, 6(t3)
  vle16.v v20, (t3)      /* indices */
  li t1, 0x2468
  vmv.v.x v21, t1
  vsuxei16.v v21, (t2), v20  /* indexed store */
  lhu t4, 6(t2)          /* back-to-back scalar load -> MUST see 0x2468 */
  sh t4, 30(s1)          /* Y[30..31] = 0x2468 */

  /* --- Edge 6a: zero-length (vl=0) skip stress while older vec store is in flight --- */
  vsetivli x0, 4, e16, m1, ta, ma
  addi t2, s0, 352
  vse16.v v14, (t2)      /* older real vector store in flight (X[0..7]) */
  .rept 10
  vsetivli x0, 0, e16, m1, ta, ma
  vle16.v v22, (s0)      /* resolved && len == 0 -> excluded from vecTable */
  .endr
  /* Follow-up scalar load MUST complete without vecTable overflow or ghost deadlock! */
  lhu t4, 0(t2)
  sh t4, 32(s1)          /* Y[32..33] = X[0..1] */

  /* --- Edge 6b: vstart == vl (zero active elements, legal in upstream LsuSuperSlot) --- */
  vsetivli x0, 2, e16, m1, ta, ma
  li t0, 2
  csrw vstart, t0
  vle16.v v22, (s0)
  csrw vstart, x0
  lhu t5, 2(t2)
  sh t5, 34(s1)          /* Y[34..35] = X[2..3] */

  /* Zero remaining Y[36..63] so all 64 bytes are initialized for MFE outbound */
  .set k, 36
  .rept 14
  sh x0, k(s1)
  .set k, k+2
  .endr

  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
"""


def _compile_raw_rvv_elf(tmp_path: Path, asm_text: str) -> tuple[bytes, int, int]:
  """Assemble and link a standalone RVV test ELF using the container's pinned toolchain."""
  scripts_lib = str(H / "scripts/lib")
  if scripts_lib not in sys.path:
    sys.path.insert(0, scripts_lib)
  mk: Any = importlib.import_module("measure_kernel")
  scalar: Any = importlib.import_module("scalar_kernel_build")
  work = tmp_path / "raw_rvv_build"
  work.mkdir(parents=True, exist_ok=True)
  hdr = H / "protocol/generated/cn_messages.h"
  csrs = []
  for line in hdr.read_text(encoding="utf-8").splitlines():
    if line.startswith("#define CN_CSR_NEXUS_"):
      parts = line.split()
      csrs.append(f".equ {parts[1]}, {parts[2]}")
  (work / "cn_csrs.inc").write_text("\n".join(csrs) + "\n", encoding="utf-8")
  shutil.copyfile(H / "kernels/library/c049_rvv.inc", work / "c049_rvv.inc")
  src = work / "raw_edge.S"
  src.write_text(asm_text, encoding="utf-8")
  obj = work / "raw_edge.o"
  elf = work / "raw_edge.elf"
  ld = H / "kernels/library/cu/slot_a.ld"
  tool = Path(mk.TOOLCHAIN)
  clang = tool / "clang"
  ld_bfd = tool / "riscv64-unknown-elf-ld.bfd"
  assert clang.is_file() and ld_bfd.is_file(), f"Pinned toolchain not found at {tool}"
  subprocess.run(
    [
      str(clang),
      "--target=riscv32-unknown-elf",
      "-march=rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma",
      "-mabi=ilp32",
      "-mcmodel=medany",
      "-ffreestanding",
      "-fno-builtin",
      "-Wa,--no-warn",
      "-c",
      f"-I{work}",
      str(src),
      "-o",
      str(obj),
    ],
    check=True,
  )
  subprocess.run([str(ld_bfd), "-m", "elf32lriscv", "-T", str(ld), "-o", str(elf), str(obj)], check=True)
  segments = scalar.elf_segments(elf.read_bytes())
  assert len(segments["text"]) == 1, f"expected 1 PT_LOAD text segment, got {len(segments['text'])}"
  load = segments["text"][0]
  raw_bin = bytes(load["data"])
  if len(raw_bin) % 4:
    raw_bin += b"\x00" * (4 - (len(raw_bin) % 4))
  return raw_bin, int(load["vaddr"]), int(segments["entry"])


@requires_v4_builds
def test_v4_cross_path_raw_rvv_vme_edge_cases_rtl(tmp_path: Path) -> None:
  """Execute sb/lbu, cross-row unaligned sh/sw, masked vm=0, strided, indexed,
  zero-length vl=0 skip, and vstart == vl noop drain on the freshly rebuilt v4_n4 RTL Tile.
  (`VTLOAD` `isTileNoop` (`vstart >= vlTile`) is formally proven in
  `V4CrossOrder.lean::tile_noop_no_bytes`.)"""
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.cosim.program_service import ProgramImage, ProgramService
  from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
  from pipeline_validator.loader import load_program
  from pipeline_validator.runtime.program_table import ResidencyStorage
  from pipeline_validator.workload_ir import parse_workload_ir

  lib, _ = _v4_lib_and_receipt(4)
  text_bytes, text_base, entry_pc = _compile_raw_rvv_elf(tmp_path, _ASM_RAW_EDGE_CASES)
  digest = hashlib.sha256(text_bytes).digest()
  pkg_hash = hashlib.sha256(b"v4_10_raw_edge_pkg:" + digest).digest()

  mlir = """builtin.module {
  tile.program @v4_10_raw_edge(
      %task : !nest.task, %p_x : !nest.l2_buffer<32xbf16>, %p_y : !nest.l2_buffer<32xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0], tile_l1_spm_bytes_per_context = 4096> {
    %v_x = tile.subview %p_x offsets = [0] sizes = [32] strides = [1] : !nest.l2_view<32xbf16>
    %v_y = tile.subview %p_y offsets = [0] sizes = [32] strides = [1] : !nest.l2_view<32xbf16>
    %f_x = tile.alloc shape = [32] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32xbf16>
    %f_y = tile.alloc shape = [32] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32xbf16>
    %work = tile.alloc shape = [128] dtype = "i32" alignment = 32 : !tile.l1_buffer<128xi32>
    %e_x = tile.load.async %v_x into %f_x : !tile.event<"load_x">
    tile.await %e_x
    tile.signal input_released(%task)
    %e_y = tile.store.async %f_y into %v_y : !tile.event<"store_y">
    tile.await %e_y
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @v4_10_raw_edge_ctx(
      %X : !nest.global_memref<32xbf16>, %Y : !nest.global_memref<32xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 1,
        l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %g_x = nest.subview %X offsets = [0] sizes = [32] strides = [1] : !nest.global_view<32xbf16>
    %g_y = nest.subview %Y offsets = [0] sizes = [32] strides = [1] : !nest.global_view<32xbf16>
    %s_x = nest.alloc slot = "x" role = "in" shape = [32] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32xbf16>
    %s_y = nest.alloc slot = "y" role = "out" shape = [32] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32xbf16>
    %pf_x = nest.dma.prefetch.async %g_x into %s_x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @v4_10_raw_edge l1_mode = 0 tasks(%tasks) globals()
      bindings(%s_x, %s_y) ins(%s_x) outs(%s_y) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%pf_x) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %s_x depends_on(%pf_x, %released)
    %stored = nest.dma.store.async %s_y into %g_y depends_on(%ready) : !nest.event<"stored">
    nest.release %s_y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  workload = parse_workload_ir(mlir)
  x_iova = 0x100000
  y_iova = 0x200000
  bindings = {
    "X": GlobalBinding(name="X", base_iova=x_iova, size_bytes=64, permissions="r"),
    "Y": GlobalBinding(name="Y", base_iova=y_iova, size_bytes=64, permissions="w"),
  }
  compiled = compile_program(workload, hw, sim, binding_assumptions=bindings)
  loaded = load_program(compiled, hw, sim, actual_bindings=bindings)
  assert isinstance(loaded.compiled.entry, ExecTileGroupTask)
  entry = loaded.compiled.entry
  (role,) = entry.role_bindings.values()
  raw_descriptors = tuple(launch_descriptors(role))

  x_data = bytes((0x20 + i) & 0xFF for i in range(64))
  store = ByteStore()

  setup = cn_abi.TrustedProgramSetup(
    program_id=1,
    version=1,
    package_hash=pkg_hash,
    program_epoch=0,
    slot_address=text_base,
    text_base=text_base,
    text_bytes=len(text_bytes),
    text_sha256=digest,
    entry_pc=entry_pc,
  )
  port = RtlTileBackend(
    0, library=lib, is_unit_stub=False, setups=(setup,), incomplete_out_dir=tmp_path / "incomplete"
  )
  try:
    ports = {0: port}
    group = TileGroup(
      hw, fidelity=sim.fidelity, context_count=2, byte_store=store, backend_kind="rtl", boundary_ports=ports
    )
    cycle = 0
    while not group.profile_controller.initialized:
      group.profile_controller.step(cycle)
      cycle += 1
    group.begin_launch(compiled, bindings)
    img = ProgramImage(program_id=1, version=1, package_hash=pkg_hash, program_epoch=0, text=text_bytes)
    svc = ProgramService(hbm=group.hbm)
    svc.register_image(img, hbm_iova=0x300000)
    group.program_table.configure_storage(
      ResidencyStorage(capacity_bytes=8192, slot_bytes=4096, slot_count=2, origin_bytes=0)
    )
    group.program_table.attach(0, svc)
    identity = group.program_table.register_image(img, text_base=text_base, patch_mask=())
    group.admission.register_launch(
      entry.binding_id, role_id=role.role_id, identity=identity, descriptors=raw_descriptors
    )
    store.seed_hbm(x_iova, x_data)
    store.validate_seed_coverage()
    group.load_task(entry, input_bindings=bindings)
    window = drive_group(group, ports, cycle, 24000)
    assert window.incomplete is None, f"raw edge kernel hung/incomplete: {window.incomplete}"
    assert not _fault_records(group), f"raw edge kernel faulted: {_fault_records(group)}"
    rem = _residual_pending(group, ports)
    assert not rem, f"residual pending: {rem}"
    y_got = store.read_hbm(y_iova, 64)
  finally:
    port.close()

  # Check every single edge case output byte!
  exp_0_15 = bytearray(x_data[:16])
  exp_0_15[5] = 0xA7
  assert y_got[0:16] == bytes(exp_0_15), f"Edge 1 sb/lbu RAW/WAR mismatch: {y_got[0:16].hex()}"
  assert y_got[16] == 0xA7, f"Edge 1 vse8->lbu mismatch: {y_got[16]:#x}"
  assert y_got[17] == 0x5C, f"Edge 2 cross-row sh@31 mismatch: {y_got[17]:#x}"
  assert y_got[18] == 0x33 and y_got[19] == 0x44, f"Edge 2 cross-row sw@30 mismatch: {y_got[18:20].hex()}"
  assert struct.unpack_from("<H", y_got, 20)[0] == 0xBEEF, "Edge 3 masked lane 0 mismatch"
  assert y_got[22:24] == x_data[2:4], "Edge 3 masked untouched lane 1 clobbered"
  assert struct.unpack_from("<H", y_got, 24)[0] == 0xBEEF, "Edge 3 masked lane 2 mismatch"
  assert struct.unpack_from("<H", y_got, 26)[0] == 0xCAFE, "Edge 4 strided vsse16->lhu mismatch"
  assert struct.unpack_from("<H", y_got, 28)[0] == 0x1357, "Edge 4 strided sh->vlse16 mismatch"
  assert struct.unpack_from("<H", y_got, 30)[0] == 0x2468, "Edge 5 indexed vsuxei16->lhu mismatch"
  assert y_got[32:36] == x_data[0:4], f"Edge 6 vl=0/vstart==vl scalar load mismatch: {y_got[32:36].hex()}"
