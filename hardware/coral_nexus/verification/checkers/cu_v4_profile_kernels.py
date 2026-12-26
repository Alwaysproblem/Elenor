"""V4-26: Deterministic kernel/package generator, workload roster, and independent bitwise oracles.

Generates and builds all `cn_cu_setup_policy/v4` dual-slot (`A`/`B`) packages and legacy `cs1_c2`
(`A`) packages for Card V4-26 without modifying any frozen Route A files or kernel directories:
- 55 active measurement sub-rows across all 8 profile/ablation/control families (330 cold/warm pairs)
  including segregated `dense_steady/N4_dual_2x_scale` (32 blocks, steady `(8, 8)`).
- 30 per-instance peak experiments across `cu_c2_n1..4` (`10` physical instances x `3` modes, each
  evaluated under `peak_p` and `peak_q` = 60 peak pairs), including `probe_vme3` with deferred
  `vme2` companion sub-range moves and `vme3`-first execution (BLOCKER-2 + CONCERN-3.5).
- Independent bitwise C047/RVV oracles for every row; zero oracle logic in `run_v4_profile.py`.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  H,
  WorkloadCase,
  _ensure_oracle_path,
  dense_steady_pair_cases,
  dual_contention_cases,
  fused3_full_case,
  rvv_relu_256_oracle,
  rvv_steady_4k_case,
  short_tail_legacy_case,
)

REPO_ROOT = H.parents[1]
CN_SH = H / "scripts/cn.sh"
SCRIPTS_LIB = H / "scripts/lib"
PEAK_PARENTS = 4

VARIANT_TO_TARGET: dict[str, str] = {
  "A": "cs1_c2",
  "B": "cu_c2_n1",
  "pool_control": "cu_c2_n2",
  "C": "cu_c2_n3",
  "N4": "cu_c2_n4",
}

VARIANT_TO_PROVIDER: dict[str, str] = {
  "A": "cs1_c2_vme",
  "B": "v4_n1",
  "pool_control": "v4_n2",
  "C": "v4_n3",
  "N4": "v4_n4",
}

VARIANT_TO_PROVIDER_KIND: dict[str, str] = {
  "A": "legacy_vme",
  "B": "cu_v4_n1",
  "pool_control": "cu_v4_n2",
  "C": "cu_v4_n3",
  "N4": "cu_v4_n4",
}

TARGET_TO_N: dict[str, int] = {"cs1_c2": 1, "cu_c2_n1": 1, "cu_c2_n2": 2, "cu_c2_n3": 3, "cu_c2_n4": 4}

TARGET_TO_PROVIDER: dict[str, str] = {
  "cs1_c2": "cs1_c2_vme",
  "cu_c2_n1": "v4_n1",
  "cu_c2_n2": "v4_n2",
  "cu_c2_n3": "v4_n3",
  "cu_c2_n4": "v4_n4",
}

TARGET_TO_PROVIDER_KIND: dict[str, str] = {
  "cs1_c2": "legacy_vme",
  "cu_c2_n1": "cu_v4_n1",
  "cu_c2_n2": "cu_v4_n2",
  "cu_c2_n3": "cu_v4_n3",
  "cu_c2_n4": "cu_v4_n4",
}

PEAK_MODES: dict[str, tuple[int, int, int, str, str]] = {
  # mode: (m, tn, tk, short_tag, acc_mode)
  "BF16-MAC-TK2": (16, 16, 2, "tk2", "FP32-MAC"),
  "BF16-MAC-TK1": (16, 16, 1, "tk1", "FP32-MAC"),
  "BF16-TAIL": (12, 16, 1, "tail", "FP32-TAIL"),
}

PEAK_INSTANCES: tuple[tuple[str, int], ...] = (
  ("cu_c2_n1", 0),
  ("cu_c2_n2", 0),
  ("cu_c2_n2", 1),
  ("cu_c2_n3", 0),
  ("cu_c2_n3", 1),
  ("cu_c2_n3", 2),
  ("cu_c2_n4", 0),
  ("cu_c2_n4", 1),
  ("cu_c2_n4", 2),
  ("cu_c2_n4", 3),
)


@dataclass(frozen=True, slots=True)
class V4ProfileRow:
  workload: str
  name: str
  variant: str
  temperature: str
  programs: tuple[str, ...]
  waves: tuple[WaveSpec, ...]
  prefetch: tuple[str, ...] = ()
  steady_exclusions: tuple[int, int] | None = None
  expected_program_epoch: int = 0
  scoped_probe_env: bool = False
  segregated_scaling: bool = False
  work_unit: str = "mac"

  @property
  def row_key(self) -> str:
    return f"{self.workload}/{self.name}"

  @property
  def target(self) -> str:
    return VARIANT_TO_TARGET[self.variant]

  @property
  def config(self) -> str:
    return self.target

  @property
  def provider(self) -> str:
    return VARIANT_TO_PROVIDER[self.variant]

  @property
  def provider_kind(self) -> str:
    return VARIANT_TO_PROVIDER_KIND[self.variant]

  @property
  def cu(self) -> bool:
    return self.variant != "A"

  @property
  def measured(self) -> tuple[WaveSpec, ...]:
    return tuple(w for w in self.waves if not w.warmup)

  @property
  def total_work(self) -> int:
    if self.work_unit == "element":
      return sum(len(w.case.outputs["Y"]) // 2 for w in self.measured)
    return sum(w.case.useful_macs for w in self.measured)


@dataclass(frozen=True, slots=True)
class V4PeakCase:
  target: str
  instance: int
  mode: str
  launch_policy: str  # "peak_p" | "peak_q"
  peer_gate: str
  programs: tuple[str, ...]  # (probe,) or (peer, probe)
  waves: tuple[WaveSpec, ...]
  probe_target_chain: int  # 0 for s1 and for probe_vme3 (where chain 0 uses logical_slot=1)
  probe_target_slot: int  # 0 for s1, 1 for probe_vme3
  probe_chains: int
  peer_chains: int

  @property
  def name(self) -> str:
    mtag = PEAK_MODES[self.mode][3]
    return f"{self.target}_vme{self.instance}_{mtag}_{self.launch_policy}"

  @property
  def n(self) -> int:
    return TARGET_TO_N[self.target]

  @property
  def provider(self) -> str:
    return TARGET_TO_PROVIDER[self.target]

  @property
  def provider_kind(self) -> str:
    return TARGET_TO_PROVIDER_KIND[self.target]

  @property
  def m(self) -> int:
    return PEAK_MODES[self.mode][0]

  @property
  def tn(self) -> int:
    return PEAK_MODES[self.mode][1]

  @property
  def tk(self) -> int:
    return PEAK_MODES[self.mode][2]

  @property
  def k(self) -> int:
    return PEAK_PARENTS * self.tk

  @property
  def peak_macs_per_edge(self) -> int:
    # TE=16, STRIPS=4 -> tm * 16 * tk // 4 = 4 * tm * tk
    return 4 * self.m * self.tk

  def to_profile_row(self) -> V4ProfileRow:
    variant = {1: "B", 2: "pool_control", 3: "C", 4: "N4"}[self.n]
    return V4ProfileRow(
      workload="peak",
      name=self.name,
      variant=variant,
      temperature="cold",
      programs=self.programs,
      waves=self.waves,
      prefetch=(),
      steady_exclusions=None,
      expected_program_epoch=0,
      scoped_probe_env=True,
      segregated_scaling=False,
      work_unit="mac",
    )


def peak_peer_gate(instance: int, launch_policy: str) -> str:
  if launch_policy == "peak_p":
    return "not_applicable_instance_0" if instance == 0 else "all_programs_ready_then_dispatch_order"
  if launch_policy == "peak_q":
    if instance == 0:
      return "not_applicable_instance_0"
    if instance == 1:
      return "single_chain_peer_dispatch_order"
    return "dual_chain_peer_input_released"
  raise CaptureError("input_error", f"unknown launch_policy {launch_policy!r}")


# ---------------------------------------------------------------------------
# Independent bitwise C047 / RVV oracles for V4-26 extra cases & peak cases
# ---------------------------------------------------------------------------


def _bf16_exact_int(value: int) -> int:
  magnitude = abs(value)
  exponent = magnitude.bit_length() - 1
  return (
    (0x8000 if value < 0 else 0)
    | ((127 + exponent) << 7)
    | ((magnitude - (1 << exponent)) << (7 - exponent))
  )


def _peak_exact_peer_inputs(chains: int, m: int, tn: int, k: int) -> tuple[list[int], list[int]]:
  a: list[int] = []
  b: list[int] = []
  for chain in range(chains):
    gain = chain + 1
    for step in range(k):
      a.extend(_bf16_exact_int((1 if 2 * r < m else -1) * (1 + gain * ((r >> step) & 1))) for r in range(m))
      b.extend(
        _bf16_exact_int((1 if 2 * c < tn else -1) * (1 + gain * ((c >> (step + 1)) & 1))) for c in range(tn)
      )
  return a, b


@cache
def _peak_case(tag: str, chains: int, m: int, tn: int, tk: int, role: str) -> WorkloadCase:
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv
  import bitwise_vme_matmul as matrix
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  k = PEAK_PARENTS * tk
  if role == "peer":
    a_vals, b_vals = _peak_exact_peer_inputs(chains, m, tn, k)
  else:
    seed_a = int.from_bytes(hashlib.sha256(f"cn_cu_v4_peak/v1:{tag}:A".encode()).digest()[:8], "little")
    seed_b = int.from_bytes(hashlib.sha256(f"cn_cu_v4_peak/v1:{tag}:B".encode()).digest()[:8], "little")
    a_vals = list(vme.generate_bf16_tensor(seed_a, chains * k * m))
    b_vals = list(vme.generate_bf16_tensor(seed_b, chains * k * tn))
  per_block_y: list[bytes] = []
  vme_flags = 0
  rvv_flags = 0
  for c in range(chains):
    a_c = a_vals[c * k * m : (c + 1) * k * m]
    b_c = b_vals[c * k * tn : (c + 1) * k * tn]
    acc = ((0,) * tn,) * tn
    for step in range(PEAK_PARENTS):
      base = step * tk
      rows = [tuple(a_c[(base + j) * m + r] for j in range(tk)) if r < m else (0,) * tk for r in range(tn)]
      cols = [tuple(b_c[(base + j) * tn + col] for j in range(tk)) for col in range(tn)]
      res = matrix.vtfmm_tile(acc, rows, cols, tm=m, tn=tn, tk=tk, frm=FRM_RNE)
      acc = res.tile
      vme_flags |= res.fflags_delta
    words = tuple(v for row in acc[:m] for v in row)
    drain = rvv.vfncvtbf16_f_f_w(words, frm=FRM_RNE)
    rvv_flags |= drain.fflags_delta
    per_block_y.append(vme.bf16_bytes(drain.lanes))
  return WorkloadCase(
    f"{tag}_{role}",
    {"A": vme.bf16_bytes(a_vals), "B": vme.bf16_bytes(b_vals)},
    {"Y": b"".join(per_block_y)},
    vme_flags,
    rvv_flags,
    chains * m * tn * k,
    chains,
    per_block_y=tuple(per_block_y),
  )


@cache
def dense_steady_16_pair_cases() -> tuple[WorkloadCase, ...]:
  """16 distinct 16x16x256 paired waves (32 distinct output blocks) for N4_dual_2x_scale."""
  base = list(dense_steady_pair_cases())
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv
  import bitwise_vme_matmul as matrix
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  for idx in range(8, 16):
    seed_a = int.from_bytes(hashlib.sha256(f"cn_v4_dense_2x:{idx}:A".encode()).digest()[:8], "little")
    seed_b0 = int.from_bytes(hashlib.sha256(f"cn_v4_dense_2x:{idx}:B0".encode()).digest()[:8], "little")
    seed_b1 = int.from_bytes(hashlib.sha256(f"cn_v4_dense_2x:{idx}:B1".encode()).digest()[:8], "little")
    a_vals = list(vme.generate_bf16_tensor(seed_a, 256 * 16))
    b0_vals = list(vme.generate_bf16_tensor(seed_b0, 256 * 16))
    b1_vals = list(vme.generate_bf16_tensor(seed_b1, 256 * 16))
    per_block_y: list[bytes] = []
    vme_flags = 0
    rvv_flags = 0
    for b_vals in (b0_vals, b1_vals):
      acc = ((0,) * 16,) * 16
      for step in range(128):
        k0 = step * 2
        rows = [tuple(a_vals[(k0 + j) * 16 + r] for j in range(2)) for r in range(16)]
        cols = [tuple(b_vals[(k0 + j) * 16 + col] for j in range(2)) for col in range(16)]
        res = matrix.vtfmm_tile(acc, rows, cols, tm=16, tn=16, tk=2, frm=FRM_RNE)
        acc = res.tile
        vme_flags |= res.fflags_delta
      words = tuple(v for row in acc for v in row)
      drain = rvv.vfncvtbf16_f_f_w(words, frm=FRM_RNE)
      rvv_flags |= drain.fflags_delta
      per_block_y.append(vme.bf16_bytes(drain.lanes))
    base.append(
      WorkloadCase(
        f"dense2x_p{idx}",
        {"A": vme.bf16_bytes(a_vals), "B": vme.bf16_bytes(b0_vals) + vme.bf16_bytes(b1_vals)},
        {"Y": b"".join(per_block_y)},
        vme_flags,
        rvv_flags,
        2 * 16 * 16 * 256,
        2,
        per_block_y=tuple(per_block_y),
      )
    )
  return tuple(base)


@cache
def ablation_3block_case() -> WorkloadCase:
  """Direct-drain 3-block 16x16x32 case (24,576 MACs) shared identically across all 4 N3 ablation cells."""
  f3 = fused3_full_case()
  return WorkloadCase(
    "v4_ablation_3block",
    dict(f3.inputs),
    {"Y": b"".join(f3.per_block_c)},
    f3.vme_flags,
    f3.per_block_drain_rvv_flags[0] | f3.per_block_drain_rvv_flags[1] | f3.per_block_drain_rvv_flags[2],
    24_576,
    3,
    per_block_y=tuple(f3.per_block_c),
  )


@cache
def last_use_2block_relu_cases() -> tuple[WorkloadCase, WorkloadCase]:
  """Two distinct 2-block 16x16x32 matmul+ReLU cases (16,384 MACs/task) for Row 8 W1 last-use control."""
  _ensure_oracle_path()
  import bitwise_rvv_fp32 as rvv
  import bitwise_vme_matmul as matrix
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  out: list[WorkloadCase] = []
  for ctx in (0, 1):
    seed_a = int.from_bytes(hashlib.sha256(f"cn_v4_last_use:{ctx}:A".encode()).digest()[:8], "little")
    seed_b0 = int.from_bytes(hashlib.sha256(f"cn_v4_last_use:{ctx}:B0".encode()).digest()[:8], "little")
    seed_b1 = int.from_bytes(hashlib.sha256(f"cn_v4_last_use:{ctx}:B1".encode()).digest()[:8], "little")
    a_vals = list(vme.generate_bf16_tensor(seed_a, 32 * 16))
    b0_vals = list(vme.generate_bf16_tensor(seed_b0, 32 * 16))
    b1_vals = list(vme.generate_bf16_tensor(seed_b1, 32 * 16))
    per_block_y: list[bytes] = []
    vme_flags = 0
    rvv_flags = 0
    for b_vals in (b0_vals, b1_vals):
      acc = ((0,) * 16,) * 16
      for step in range(16):
        k0 = step * 2
        rows = [tuple(a_vals[(k0 + j) * 16 + r] for j in range(2)) for r in range(16)]
        cols = [tuple(b_vals[(k0 + j) * 16 + col] for j in range(2)) for col in range(16)]
        res = matrix.vtfmm_tile(acc, rows, cols, tm=16, tn=16, tk=2, frm=FRM_RNE)
        acc = res.tile
        vme_flags |= res.fflags_delta
      words = tuple(v for row in acc for v in row)
      drain = rvv.vfncvtbf16_f_f_w(words, frm=FRM_RNE)
      rvv_flags |= drain.fflags_delta
      c_bytes = vme.bf16_bytes(drain.lanes)
      y_bytes, r_fl = rvv_relu_256_oracle(c_bytes)
      rvv_flags |= r_fl
      per_block_y.append(y_bytes)
    out.append(
      WorkloadCase(
        f"last_use_ctx{ctx}",
        {"A": vme.bf16_bytes(a_vals), "B": vme.bf16_bytes(b0_vals) + vme.bf16_bytes(b1_vals)},
        {"Y": b"".join(per_block_y)},
        vme_flags,
        rvv_flags,
        2 * 16 * 16 * 32,
        2,
        per_block_y=tuple(per_block_y),
      )
    )
  return (out[0], out[1])


# ---------------------------------------------------------------------------
# Complete V4-26 Row Roster (55 active sub-rows + 60 peak pairs)
# ---------------------------------------------------------------------------


def _primed(row: V4ProfileRow) -> V4ProfileRow:
  if row.temperature == "cold":
    return row
  first: dict[str, WaveSpec] = {}
  for w in row.waves:
    first.setdefault(w.slot, w)
  prefix: list[WaveSpec] = []
  previous: str | None = None
  for w in first.values():
    name = "prime_" + w.wave_id
    dependency = "prime_" + w.input_from if w.input_from is not None else None
    prefix.append(
      replace(
        w, wave_id=name, prev_wave_id=previous, other_dependencies=(), input_from=dependency, warmup=True
      )
    )
    previous = name
  actual = tuple(replace(w, prev_wave_id=previous) if not w.prev_wave_id else w for w in row.waves)
  order = tuple(w.wave_id for w in prefix) + row.prefetch if row.prefetch else ()
  return replace(row, waves=(*prefix, *actual), prefetch=order)


def _dense_rows(temperature: str) -> list[V4ProfileRow]:
  cases8 = dense_steady_pair_cases()
  serial8 = tuple(
    WaveSpec(f"p{i}", 0, "A", case, f"p{i - 1}" if i else None) for i, case in enumerate(cases8)
  )
  rows: list[V4ProfileRow] = [
    V4ProfileRow("dense_steady", "B_serial", "B", temperature, ("v4_dense_s1_n1",), serial8, (), (4, 4)),
    V4ProfileRow(
      "dense_steady", "C_same_task_pair", "C", temperature, ("v4_dense_s2_n3",), serial8, (), (4, 4)
    ),
    V4ProfileRow(
      "dense_steady", "N4_same_task_pair", "N4", temperature, ("v4_dense_s2_n4",), serial8, (), (4, 4)
    ),
  ]
  for variant, programs in (
    ("B", ("v4_dense_s1_n1",)),
    ("pool_control", ("v4_dense_s1_n2",)),
    ("C", ("v4_dense_s2_n3", "v4_dense_s1_n3")),
    ("N4", ("v4_dense_s2_n4",)),
  ):
    waves = tuple(
      WaveSpec(
        f"p{i}",
        i % 2,
        "B" if i % 2 and len(programs) == 2 else "A",
        case,
        f"p{i - 2}" if i >= 2 else None,
        other_dependencies=(f"p{1 - i % 2}",) if i in (2, 3) else (),
      )
      for i, case in enumerate(cases8)
    )
    for order, ids in (("grouped", (0, 2, 4, 6, 1, 3, 5, 7)), ("interleaved", tuple(range(8)))):
      rows.append(
        V4ProfileRow(
          "dense_steady",
          f"{variant}_dual_{order}",
          variant,
          temperature,
          programs,
          waves,
          tuple(f"p{i}" for i in ids),
          (4, 4),
        )
      )
  # Segregated 2x scaling row: 16 waves x 2 blocks = 32 blocks (2,097,152 MACs), steady (8, 8).
  cases16 = dense_steady_16_pair_cases()
  waves16 = tuple(
    WaveSpec(
      f"p{i}",
      i % 2,
      "A",
      case,
      f"p{i - 2}" if i >= 2 else None,
      other_dependencies=(f"p{1 - i % 2}",) if i in (2, 3) else (),
    )
    for i, case in enumerate(cases16)
  )
  rows.append(
    V4ProfileRow(
      "dense_steady",
      "N4_dual_2x_scale",
      "N4",
      temperature,
      ("v4_dense_s2_n4",),
      waves16,
      tuple(f"p{i}" for i in range(16)),
      (8, 8),
      segregated_scaling=True,
    )
  )
  return rows


def _short_tail_rows(temperature: str) -> list[V4ProfileRow]:
  ref = short_tail_legacy_case()
  case = WorkloadCase(
    "matmul_kblock_tail",
    {"A": ref.input_bytes["MAT_A"], "B": ref.input_bytes["MAT_B"]},
    {"Y": ref.expected_output_bytes},
    ref.vme_flags_delta,
    ref.rvv_flags_delta,
    660,
    1,
  )
  waves = (WaveSpec("tail0", 0, "A", case), WaveSpec("tail1", 0, "A", case, "tail0"))
  return [
    V4ProfileRow("short_tail", f"{variant}_{scope}", variant, temperature, (program,), waves[:count])
    for variant, program in (
      ("A", "matmul_kblock_tail"),
      ("B", "v4_short_tail_n1"),
      ("C", "v4_short_tail_n3"),
      ("N4", "v4_short_tail_n4"),
    )
    for scope, count in (("single", 1), ("batch", 2))
  ]


def _fused_rows(temperature: str) -> list[V4ProfileRow]:
  case = fused3_full_case()
  a_waves: list[WaveSpec] = []
  for i in range(3):
    matrix = WorkloadCase(
      f"matrix{i}",
      {k: v[i * 1024 : (i + 1) * 1024] for k, v in case.inputs.items()},
      {"Y": case.per_block_c[i]},
      case.per_block_vme_flags[i],
      case.per_block_drain_rvv_flags[i],
      8192,
      1,
    )
    a_waves.append(WaveSpec(matrix.name, 0, "A", matrix, a_waves[-1].wave_id if a_waves else None))
  for i in range(3):
    y, rf = rvv_relu_256_oracle(case.per_block_c[i])
    if y != case.per_block_y[i]:
      raise CaptureError("input_error", "independent epilogue disagrees with fused oracle")
    relu = WorkloadCase(f"relu{i}", {}, {"Y": y}, 0, rf, 0, 1)
    a_waves.append(WaveSpec(relu.name, 0, "B", relu, a_waves[-1].wave_id, input_from=f"matrix{i}"))
  return [
    V4ProfileRow(
      "fused", "A_nonfused", "A", temperature, ("matmul_kblock", "rvv_relu_256"), tuple(a_waves)
    ),
    V4ProfileRow(
      "fused", "B_fused", "B", temperature, ("v4_fused3_n1",), (WaveSpec("fused", 0, "A", case),)
    ),
    V4ProfileRow(
      "fused", "C_fused", "C", temperature, ("v4_fused3_n3",), (WaveSpec("fused", 0, "A", case),)
    ),
    V4ProfileRow(
      "fused", "N4_fused", "N4", temperature, ("v4_fused3_n4",), (WaveSpec("fused", 0, "A", case),)
    ),
  ]


def _rvv_steady_rows(temperature: str) -> list[V4ProfileRow]:
  waves: list[WaveSpec] = []
  for ctx in (0, 1):
    ref = rvv_steady_4k_case(ctx)
    c = WorkloadCase(
      ref.name, ref.input_bytes, {"Y": ref.expected_output_bytes}, 0, ref.rvv_flags_delta, 0, 1
    )
    waves.append(WaveSpec(f"ctx{ctx}", ctx, "A", c))
  return [
    V4ProfileRow(
      "rvv_steady",
      f"{variant}_{mode}",
      variant,
      temperature,
      (program,),
      tuple(waves[:count]),
      scoped_probe_env=True,
      work_unit="element",
    )
    for variant, program in (("C", "v4_rvv_fadd_4096_n3"), ("N4", "v4_rvv_fadd_4096_n4"))
    for mode, count in (("single", 1), ("dual", 2))
  ]


def _dual_contention_rows(temperature: str) -> list[V4ProfileRow]:
  cases = dual_contention_cases()
  return [
    V4ProfileRow(
      "dual_contention",
      f"{variant}_{mode}",
      variant,
      temperature,
      (program,),
      tuple(WaveSpec(f"ctx{ctx}", ctx, "A", cases[ctx]) for ctx in pins),
    )
    for variant, program in (
      ("A", "matmul_kblock"),
      ("B", "v4_matmul_pure_n1"),
      ("pool_control", "v4_matmul_pure_n2"),
      ("C", "v4_matmul_pure_n3"),
      ("N4", "v4_matmul_pure_n4"),
    )
    for mode, pins in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1)))
  ]


def _ablation_rows(temperature: str) -> list[V4ProfileRow]:
  case = ablation_3block_case()
  return [
    V4ProfileRow("ablation", cell, "C", temperature, (program,), (WaveSpec("ablation", 0, "A", case),))
    for cell, program in (
      ("serial", "v4_ablation_serial_n3"),
      ("operand_double_only", "v4_ablation_op_double_n3"),
      ("am_double_only", "v4_ablation_am_double_n3"),
      ("both_double", "v4_ablation_both_double_n3"),
    )
  ]


def _control_mfe_prefetch_rows(temperature: str) -> list[V4ProfileRow]:
  cases8 = dense_steady_pair_cases()
  serial8 = tuple(
    WaveSpec(f"p{i}", 0, "A", case, f"p{i - 1}" if i else None) for i, case in enumerate(cases8)
  )
  return [
    V4ProfileRow("control_mfe_prefetch", name, variant, temperature, (program,), serial8, (), (4, 4))
    for name, variant, program in (
      ("n1_serial", "B", "v4_mfe_serial_n1"),
      ("n1_prefetched", "B", "v4_mfe_prefetched_n1"),
      ("n3_serial", "C", "v4_mfe_serial_n3"),
      ("n3_prefetched", "C", "v4_mfe_prefetched_n3"),
    )
  ]


def _control_w1_last_use_rows(temperature: str) -> list[V4ProfileRow]:
  c0, c1 = last_use_2block_relu_cases()
  waves = (WaveSpec("task_a", 0, "A", c0), WaveSpec("task_b", 1, "A", c1))
  return [
    V4ProfileRow("control_w1_last_use", name, variant, temperature, (program,), waves)
    for name, variant, program in (
      ("n3_whole_task", "C", "v4_last_use_whole_n3"),
      ("n3_last_use", "C", "v4_last_use_reclaim_n3"),
      ("n4_whole_task", "N4", "v4_last_use_whole_n4"),
      ("n4_last_use", "N4", "v4_last_use_reclaim_n4"),
    )
  ]


@cache
def all_profile_rows(temperature: str) -> tuple[V4ProfileRow, ...]:
  if temperature not in ("cold", "warm"):
    raise CaptureError("input_error", f"invalid temperature {temperature!r}")
  raw: list[V4ProfileRow] = []
  raw.extend(_dense_rows(temperature))
  raw.extend(_short_tail_rows(temperature))
  raw.extend(_fused_rows(temperature))
  raw.extend(_rvv_steady_rows(temperature))
  raw.extend(_dual_contention_rows(temperature))
  raw.extend(_ablation_rows(temperature))
  raw.extend(_control_mfe_prefetch_rows(temperature))
  raw.extend(_control_w1_last_use_rows(temperature))
  return tuple(_primed(r) for r in raw)


def profile_row_map(temperature: str) -> dict[str, V4ProfileRow]:
  return {r.row_key: r for r in all_profile_rows(temperature)}


@cache
def all_peak_cases() -> tuple[V4PeakCase, ...]:
  cases: list[V4PeakCase] = []
  for launch_policy in ("peak_p", "peak_q"):
    for target, inst in PEAK_INSTANCES:
      n = TARGET_TO_N[target]
      for mode, (m, tn, tk, mtag, _acc) in PEAK_MODES.items():
        gate = peak_peer_gate(inst, launch_policy)
        if inst == 0:
          prog = f"v4_peak_s1_{mtag}_n{n}"
          probe_w = WaveSpec("probe", 0, "A", _peak_case(f"{prog}_vme0", 1, m, tn, tk, "probe"))
          cases.append(V4PeakCase(target, inst, mode, launch_policy, gate, (prog,), (probe_w,), 0, 0, 1, 0))
        elif inst == 1:
          prog = f"v4_peak_s1_{mtag}_n{n}"
          peer_w = WaveSpec("peer", 0, "A", _peak_case(f"{prog}_peer1", 1, m, tn, tk, "peer"))
          probe_w = WaveSpec("probe", 1, "A", _peak_case(f"{prog}_vme1", 1, m, tn, tk, "probe"))
          cases.append(
            V4PeakCase(target, inst, mode, launch_policy, gate, (prog,), (peer_w, probe_w), 0, 0, 1, 1)
          )
        elif inst == 2:
          peer_prog = f"v4_peak_s2_peer_{mtag}_n{n}"
          probe_prog = f"v4_peak_s1_{mtag}_n{n}"
          peer_w = WaveSpec("peer", 0, "A", _peak_case(f"{peer_prog}_peer2", 2, m, tn, tk, "peer"))
          probe_w = WaveSpec("probe", 1, "B", _peak_case(f"{probe_prog}_vme2", 1, m, tn, tk, "probe"))
          cases.append(
            V4PeakCase(
              target,
              inst,
              mode,
              launch_policy,
              gate,
              (peer_prog, probe_prog),
              (peer_w, probe_w),
              0,
              0,
              1,
              2,
            )
          )
        else:
          assert inst == 3 and n == 4
          peer_prog = f"v4_peak_s2_peer_{mtag}_n4"
          probe_prog = f"v4_peak_vme3_{mtag}_n4"
          peer_w = WaveSpec("peer", 0, "A", _peak_case(f"{peer_prog}_peer3", 2, m, tn, tk, "peer"))
          probe_w = WaveSpec("probe", 1, "B", _peak_case(f"{probe_prog}_vme3", 2, m, tn, tk, "probe"))
          cases.append(
            V4PeakCase(
              target,
              inst,
              mode,
              launch_policy,
              gate,
              (peer_prog, probe_prog),
              (peer_w, probe_w),
              0,
              1,
              2,
              2,
            )
          )
  return tuple(cases)


def peak_case_map() -> dict[str, V4PeakCase]:
  return {c.name: c for c in all_peak_cases()}


# ---------------------------------------------------------------------------
# Deterministic MLIR + Assembly + Binding Generators for all V4-26 Kernels
# ---------------------------------------------------------------------------


def _mlir_2in_1out(
  symbol: str,
  ctx_name: str,
  a_shape: tuple[int, ...],
  b_shape: tuple[int, ...],
  y_shape: tuple[int, ...],
  *,
  in_names: tuple[str, str] = ("A", "B"),
  in_handles: tuple[str, str] = ("a", "b"),
  extra_allocs: Sequence[tuple[str, str, str, int]] = (),
  l1_bytes: int,
  l2_bytes: int,
) -> str:
  def _kind(shape: tuple[int, ...]) -> str:
    return "x".join((*map(str, shape), "bf16"))

  def _ext(shape: tuple[int, ...]) -> str:
    return "[" + ", ".join(map(str, shape)) + "]"

  def _zeros(shape: tuple[int, ...]) -> str:
    return "[" + ", ".join(["0"] * len(shape)) + "]"

  def _ones(shape: tuple[int, ...]) -> str:
    return "[" + ", ".join(["1"] * len(shape)) + "]"

  ak, bk, yk = _kind(a_shape), _kind(b_shape), _kind(y_shape)
  ae, be, ye = _ext(a_shape), _ext(b_shape), _ext(y_shape)
  az, bz, yz = _zeros(a_shape), _zeros(b_shape), _zeros(y_shape)
  ao, bo, yo = _ones(a_shape), _ones(b_shape), _ones(y_shape)
  h0, h1 = in_handles
  n0, n1 = in_names
  extras = [
    f'    %{aname} = tile.alloc shape = {aext} dtype = "{adtype}" '
    f"alignment = {aalign} : !tile.l1_buffer<{akind}>"
    for aname, aext, adtype, aalign in extra_allocs
    for akind in (aext.strip("[]").replace(", ", "x") + "x" + adtype,)
  ]
  lines = [
    "builtin.module {",
    f"  tile.program @{symbol}(%task : !nest.task, %p0 : !nest.l2_buffer<{ak}>,",
    f"      %p1 : !nest.l2_buffer<{bk}>, %py : !nest.l2_buffer<{yk}>)",
    "      resource_contract = #tile.resources<allowed_profiles = [0],",
    f"        tile_l1_spm_bytes_per_context = {l1_bytes}> {{",
    f"    %v0 = tile.subview %p0 offsets = {az} sizes = {ae} strides = {ao} : !nest.l2_view<{ak}>",
    f"    %v1 = tile.subview %p1 offsets = {bz} sizes = {be} strides = {bo} : !nest.l2_view<{bk}>",
    f"    %vy = tile.subview %py offsets = {yz} sizes = {ye} strides = {yo} : !nest.l2_view<{yk}>",
    f'    %l0 = tile.alloc shape = {ae} dtype = "bf16" alignment = 32 : !tile.l1_buffer<{ak}>',
    f'    %l1 = tile.alloc shape = {be} dtype = "bf16" alignment = 32 : !tile.l1_buffer<{bk}>',
    f'    %ly = tile.alloc shape = {ye} dtype = "bf16" alignment = 32 : !tile.l1_buffer<{yk}>',
    *extras,
    '    %e0 = tile.load.async %v0 into %l0 : !tile.event<"load_0">',
    "    tile.await %e0",
    '    %e1 = tile.load.async %v1 into %l1 : !tile.event<"load_1">',
    "    tile.await %e1",
    "    tile.signal input_released(%task)",
    '    %ey = tile.store.async %ly into %vy : !tile.event<"store_y">',
    "    tile.await %ey",
    "    tile.signal output_ready(%task)",
    "    tile.return",
    "  }",
    f"  nest.context @{ctx_name}(%{n0} : !nest.global_memref<{ak}>,",
    f"      %{n1} : !nest.global_memref<{bk}>, %Y : !nest.global_memref<{yk}>) placement = 1",
    "      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],",
    f"        logical_tasks = 1, l2_spm_bytes = {l2_bytes}, requested_contexts_per_tile = 1> {{",
    f"    %g0 = nest.subview %{n0} offsets = {az} sizes = {ae} strides = {ao} : !nest.global_view<{ak}>",
    f"    %g1 = nest.subview %{n1} offsets = {bz} sizes = {be} strides = {bo} : !nest.global_view<{bk}>",
    f"    %gy = nest.subview %Y offsets = {yz} sizes = {ye} strides = {yo} : !nest.global_view<{yk}>",
    f'    %b0 = nest.alloc slot = "{h0}" role = "in" shape = {ae} '
    f'dtype = "bf16" alignment = 256 : !nest.l2_buffer<{ak}>',
    f'    %b1 = nest.alloc slot = "{h1}" role = "in" shape = {be} '
    f'dtype = "bf16" alignment = 256 : !nest.l2_buffer<{bk}>',
    f'    %by = nest.alloc slot = "y" role = "out" shape = {ye} '
    f'dtype = "bf16" alignment = 256 : !nest.l2_buffer<{yk}>',
    '    %p0 = nest.dma.prefetch.async %g0 into %b0 : !nest.event<"prefetch_0">',
    '    %p1 = nest.dma.prefetch.async %g1 into %b1 : !nest.event<"prefetch_1">',
    "    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range",
    f"    %done, %released, %ready = nest.dispatch.tasks.async @{symbol} l1_mode = 0",
    "      tasks(%tasks) globals() bindings(%b0, %b1, %by) ins(%b0, %b1) outs(%by)",
    "      signal_policy { input_released = #nest.aggregate<all_tasks>,",
    "        output_ready = #nest.aggregate<all_tasks> }",
    '      depends_on(%p0, %p1) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)',
    "    nest.release %b0 depends_on(%p0, %released)",
    "    nest.release %b1 depends_on(%p1, %released)",
    '    %stored = nest.dma.store.async %by into %gy depends_on(%ready) : !nest.event<"stored">',
    "    nest.release %by depends_on(%stored)",
    "    nest.await %stored, %done",
    "    nest.return",
    "  }",
    "}",
  ]
  return "\n".join((*lines, ""))


def _v4_io_views(
  a_shape: Sequence[int],
  b_shape: Sequence[int],
  y_shape: Sequence[int],
  *,
  in_names: tuple[str, str] = ("A", "B"),
  in_handles: tuple[str, str] = ("a", "b"),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  ins = [
    {
      "handle": in_handles[0],
      "external": in_names[0],
      "actual_view": "l1:0",
      "shape": list(a_shape),
      "dtype": "bf16",
      "layout": "contiguous",
      "permission": "r",
      "alias": None,
    },
    {
      "handle": in_handles[1],
      "external": in_names[1],
      "actual_view": "l1:1",
      "shape": list(b_shape),
      "dtype": "bf16",
      "layout": "contiguous",
      "permission": "r",
      "alias": None,
    },
  ]
  outs = [
    {
      "handle": "y",
      "external": "Y",
      "actual_view": "l1:2",
      "shape": list(y_shape),
      "dtype": "bf16",
      "layout": "contiguous",
      "permission": "w",
      "alias": None,
    }
  ]
  return ins, outs


def _op_mark(use_sel: bool, idx: int, kind: str) -> str:
  if use_sel:
    return ""
  sym = f"__cn_op_{kind}_{idx}"
  return f"  .globl {sym}\n{sym}:\n"


def _sel_line(use_sel: bool, op_idx: int) -> str:
  return f"  CU_V4_SELECT {op_idx}\n" if use_sel else ""


def _gen_dense_s2(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  asm = (H / "kernels/library/cu/cu_n4_matmul_kloop.S").read_text(encoding="utf-8")
  asm = asm.replace("CU_V4_ENTRY cu_n4_matmul_kloop", f"CU_V4_ENTRY {name}")
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (256, 16), (512, 16), (32, 16), l1_bytes=25600, l2_bytes=28672)
  ins, outs = _v4_io_views([256, 16], [512, 16], [32, 16])
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 2,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 8192,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 8192,
            "byte_length": 16384,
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
            "frame_offset": 24576,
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
          {"offset": 0, "byte_length": 8192, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 16384, "readable": True, "writable": True},
          {"offset": 24576, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 256,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_ref": 0,
            "b_ref": 1,
            "a_offset": 0,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
          },
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 256,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_ref": 0,
            "b_ref": 1,
            "a_offset": 0,
            "b_offset": 8192,
            "a_stride": 32,
            "b_stride": 32,
          },
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 8192,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "narrow_rne", "in": [4]},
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
  return asm, mlir, binding


def _gen_dense_s1(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  """1-VME uniform PRELOAD (slice_k=32) 2-block 16x16x256 kernel for N=1, N=2, N=3."""
  n = TARGET_TO_N[target]
  use_sel = n >= 2

  def _chain_body(c: int, b_off: int, y_off: int, seed_op: int, mac_op: int, drain_op: int) -> str:
    return (
      ("  CU_V4_SUBMIT 3\n" if c == 0 else "") + "  CU_V4_ACC_MODE\n"
      f"{_op_mark(use_sel, seed_op, 'begin')}"
      f"{_sel_line(use_sel, seed_op)}"
      "  VTZERO 0\n"
      f"{_op_mark(use_sel, seed_op, 'end')}"
      "  CU_V4_TK2_MODE 16\n"
      "  CU_V4_ADD_A0 t0,0\n"
      f"  CU_V4_ADD_A0 t1,{b_off}\n"
      "  li t3,42\n"
      f"  .globl __cn_load_a_begin_{c}\n"
      f"__cn_load_a_begin_{c}:\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      f".Lk_s1_{c}:\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      f"  .globl __cn_load_a_end_{c}\n"
      f"__cn_load_a_end_{c}:\n"
      f"  .globl __cn_load_b_begin_{c}\n"
      f"__cn_load_b_begin_{c}:\n"
      f"{_op_mark(use_sel, mac_op, 'begin')}"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      f"{_sel_line(use_sel, mac_op)}"
      "  VTFMM_ALT 0,8,16\n"
      f"{_sel_line(use_sel, mac_op)}"
      "  VTFMM_ALT 0,8,16\n"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      f"{_sel_line(use_sel, mac_op)}"
      "  VTFMM_ALT 0,8,16\n"
      "  addi t3,t3,-1\n"
      f"  bne t3,x0,.Lk_s1_{c}\n"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      f"  .globl __cn_load_b_end_{c}\n"
      f"__cn_load_b_end_{c}:\n"
      f"{_sel_line(use_sel, mac_op)}"
      "  VTFMM_ALT 0,8,16\n"
      f"{_sel_line(use_sel, mac_op)}"
      "  VTFMM_ALT 0,8,16\n"
      f"{_op_mark(use_sel, mac_op, 'end')}"
      + ("  CN_SIGNAL_PHASE 0\n" if c == 1 else "")
      + f"  CU_V4_ADD_A0 t1,{y_off}\n"
      "  li t0,0\n"
      "  li t3,16\n"
      f".Ldr_s1_{c}:\n"
      "  CU_V4_ACC_MODE\n"
      f"{_op_mark(use_sel, drain_op, 'begin')}"
      f"{_sel_line(use_sel, drain_op)}"
      "  VTMV_V_T 4,RX_T0\n"
      f"{_op_mark(use_sel, drain_op, 'end')}"
      "  CN_VSET_E16_M2 16\n"
      "  vfncvtbf16.f.f.w v24,v4\n"
      "  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n"
      "  addi t0,t0,1\n"
      "  addi t3,t3,-1\n"
      f"  bne t3,x0,.Ldr_s1_{c}\n" + ("  CU_V4_SUBMIT 4\n" if c == 0 else "") + f"  CU_V4_CHAIN_END {c}\n"
      f"  CN_WAIT {3 + c}\n"
    )

  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CU_V4_SUBMIT 2\n"
    "  CN_WAIT 2\n"
    + _chain_body(0, 8192, 24576, 0, 1, 2)
    + _chain_body(1, 16384, 25088, 3, 4, 5)
    + "  CU_V4_FINISH 5\n"
  )
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (256, 16), (512, 16), (32, 16), l1_bytes=25600, l2_bytes=28672)
  ins, outs = _v4_io_views([256, 16], [512, 16], [32, 16])
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 8192,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 8192,
            "byte_length": 16384,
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
            "frame_offset": 24576,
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
          {"offset": 0, "byte_length": 8192, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 16384, "readable": True, "writable": True},
          {"offset": 24576, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 256,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_ref": 0,
            "b_ref": 1,
            "a_offset": 0,
            "b_offset": 0,
            "a_stride": 32,
            "b_stride": 32,
          },
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 256,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "b_view": 1,
            "a_ref": 0,
            "b_ref": 1,
            "a_offset": 0,
            "b_offset": 8192,
            "a_stride": 32,
            "b_stride": 32,
          },
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 8192,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "narrow_rne", "in": [4]},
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
  return asm, mlir, binding


def _gen_short_tail(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  n = TARGET_TO_N[target]
  use_sel = n >= 2
  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CU_V4_SUBMIT 2\n"
    "  CN_WAIT 2\n"
    "  CU_V4_SUBMIT 3\n"
    "  CN_VSET_E16_M2 0\n"
    "  li t4,VME_MTYPE_FP32_TAIL\n"
    "  li t5,VME_VTYPE_FP32_TAIL\n"
    "  MSETMTYPE t4,t5\n"
    "  li t2,16\n"
    "  MSETTN x0,t2\n"
    f"{_sel_line(use_sel, 0)}"
    "  VTZERO 0\n"
    "  mv t0,a0\n"
    "  CU_V4_ADD_A0 t1,1024\n"
    "  li t3,5\n"
    ".Lmac_tail:\n"
    "  CN_VSET_E16_M2 12\n"
    "  vle16.v v8,(t0)\n"
    "  CN_VSET_E16_M2 11\n"
    "  vle16.v v16,(t1)\n"
    "  CN_VSET_E16_M2 0\n"
    "  li t4,VME_MTYPE_BF16_TAIL\n"
    "  li t5,VME_VTYPE_BF16_TAIL\n"
    "  MSETMTYPE t4,t5\n"
    "  li t2,11\n"
    "  MSETTN x0,t2\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,8,16\n"
    "  addi t0,t0,24\n"
    "  addi t1,t1,22\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmac_tail\n"
    "  CN_SIGNAL_PHASE 0\n"
    "  CU_V4_ADD_A0 t1,2048\n"
    "  li t0,0\n"
    "  li t3,12\n"
    ".Ldrain_tail:\n"
    "  CN_VSET_E16_M2 0\n"
    "  li t4,VME_MTYPE_FP32_TAIL\n"
    "  li t5,VME_VTYPE_FP32_TAIL\n"
    "  MSETMTYPE t4,t5\n"
    "  li t2,16\n"
    "  MSETTN x0,t2\n"
    f"{_sel_line(use_sel, 2)}"
    "  VTMV_V_T 4,RX_T0\n"
    "  CN_VSET_E16_M2 11\n"
    "  vfncvtbf16.f.f.w v24,v4\n"
    "  vse16.v v24,(t1)\n"
    "  addi t1,t1,22\n"
    "  addi t0,t0,1\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Ldrain_tail\n"
    "  CU_V4_CHAIN_END 0\n"
    "  CN_WAIT 3\n"
    "  CU_V4_FINISH 4\n"
  )
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (5, 12), (5, 11), (12, 11), l1_bytes=3072, l2_bytes=4096)
  ins, outs = _v4_io_views([5, 12], [5, 11], [12, 11])
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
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
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "c048_tm12",
            "m": 12,
            "n": 11,
            "k": 5,
            "m_mask": 4095,
            "n_mask": 2047,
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
  return asm, mlir, binding


def _gen_fused3(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  """3-block 16x16x32 BF16 matmul + in-Frame RVV ReLU under v4 (zero C L2 traffic)."""
  n = TARGET_TO_N[target]
  use_sel = n >= 2
  blocks_asm: list[str] = []
  for c in range(3):
    a_off = c * 1024
    b_off = 3072 + c * 1024
    c_off = 8192 + c * 512
    s_op, m_op, d_op = 3 * c, 3 * c + 1, 3 * c + 2
    blocks_asm.append(
      ("  CU_V4_SUBMIT 3\n" if c == 0 else "") + "  CU_V4_ACC_MODE\n"
      f"{_op_mark(use_sel, s_op, 'begin')}"
      f"{_sel_line(use_sel, s_op)}"
      "  VTZERO 0\n"
      f"{_op_mark(use_sel, s_op, 'end')}"
      "  CU_V4_TK2_MODE 16\n"
      f"  CU_V4_ADD_A0 t0,{a_off}\n"
      f"  CU_V4_ADD_A0 t1,{b_off}\n"
      "  li t3,16\n"
      f".Lf3m_{c}:\n"
      "  CN_VSET_E16_M2 16\n"
      "  CU_V4_LOAD_TK2 t0,v8,v12\n"
      "  CU_V4_LOAD_TK2 t1,v16,v20\n"
      "  CU_V4_TK2_MODE 16\n"
      f"{_op_mark(use_sel, m_op, 'begin')}"
      f"{_sel_line(use_sel, m_op)}"
      "  VTFMM_ALT 0,8,16\n"
      f"{_op_mark(use_sel, m_op, 'end')}"
      "  addi t3,t3,-1\n"
      f"  bne t3,x0,.Lf3m_{c}\n"
      + ("  CN_SIGNAL_PHASE 0\n" if c == 2 else "")
      + f"  CU_V4_ADD_A0 t1,{c_off}\n"
      "  li t0,0\n"
      "  li t3,16\n"
      f".Lf3d_{c}:\n"
      "  CU_V4_ACC_MODE\n"
      f"{_op_mark(use_sel, d_op, 'begin')}"
      f"{_sel_line(use_sel, d_op)}"
      "  VTMV_V_T 4,RX_T0\n"
      f"{_op_mark(use_sel, d_op, 'end')}"
      "  CN_VSET_E16_M2 16\n"
      "  vfncvtbf16.f.f.w v24,v4\n"
      "  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n"
      "  addi t0,t0,1\n"
      "  addi t3,t3,-1\n"
      f"  bne t3,x0,.Lf3d_{c}\n"
      + (f"  CU_V4_SUBMIT {4 + c}\n" if c < 2 else "")
      + f"  CU_V4_CHAIN_END {c}\n"
      f"  CN_WAIT {3 + c}\n"
    )
  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CU_V4_SUBMIT 2\n"
    "  CN_WAIT 2\n" + "".join(blocks_asm) + "  CU_V4_ADD_A0 t2,10240\n"
    "  CN_ZERO_SCRATCH_32 t2\n"
    "  vsetivli zero,8,e32,m2,ta,ma\n"
    "  vle32.v v30,(t2)\n"
    "  CU_V4_ADD_A0 t0,8192\n"
    "  CU_V4_ADD_A0 t1,6144\n"
    "  li t3,96\n"
    ".Lf3_relu:\n"
    "  vsetivli zero,8,e16,m1,ta,ma\n"
    "  vle16.v v4,(t0)\n"
    "  vsetivli zero,8,e32,m2,ta,ma\n"
    "  vzext.vf2 v8,v4\n"
    "  vsll.vi v8,v8,16\n"
    "  vfmax.vv v12,v8,v30\n"
    "  vsetivli zero,8,e16,m1,ta,ma\n"
    "  vfncvtbf16.f.f.w v16,v12\n"
    "  vse16.v v16,(t1)\n"
    "  addi t0,t0,16\n"
    "  addi t1,t1,16\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lf3_relu\n"
    "  CU_V4_FINISH 6\n"
  )
  mlir = _mlir_2in_1out(
    name,
    f"ctx_{name}",
    (96, 16),
    (96, 16),
    (48, 16),
    extra_allocs=(("c_buf", "[48, 16]", "bf16", 32), ("zero_buf", "[8]", "i32", 32)),
    l1_bytes=11264,
    l2_bytes=12288,
  )
  ins, outs = _v4_io_views([96, 16], [96, 16], [48, 16])
  values: list[dict[str, Any]] = []
  for c in range(3):
    values.append(
      {
        "op": "binding_in",
        "binding": 0,
        "offset": c * 1024,
        "byte_length": 1024,
        "dtype": "bf16",
        "shape": [32, 16],
        "layout": "k_major",
      }
    )
    values.append(
      {
        "op": "binding_in",
        "binding": 1,
        "offset": c * 1024,
        "byte_length": 1024,
        "dtype": "bf16",
        "shape": [32, 16],
        "layout": "k_major",
      }
    )
  # ids 0..5 = A0,B0,A1,B1,A2,B2; 6..8 = acc 0..2; 9..11 = narrow C; 12..14 = widen C; 15 = const 0;
  # 16..18 = fmax; 19..21 = narrow Y
  for c in range(3):
    values.append({"op": "chain_acc", "chain": c, "occurrence": 0})
  for c in range(3):
    values.append({"op": "narrow_rne", "in": [6 + c]})
  for c in range(3):
    values.append({"op": "widen_bf16_fp32", "in": [9 + c]})
  values.append({"op": "const_fp32", "bits": 0})
  for c in range(3):
    values.append({"op": "fmax", "in": [12 + c, 15]})
  for c in range(3):
    values.append({"op": "narrow_rne", "in": [16 + c]})
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 3072,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 3072,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 6144,
            "byte_length": 1536,
            "event": 6,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": [2]},
          {"after": [2, 3]},
          {"after": [3, 4, 5]},
        ],
        "operations": [
          {"chain": c, "step": step, "mode": mode}
          for c in range(3)
          for step, mode in (("seed", "FP32-MAC"), ("mac", "BF16-MAC-TK2"), ("drain", "FP32-MAC"))
        ],
        "views": [
          {"offset": 0, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1536, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 1536, "readable": True, "writable": True},
          {"offset": 10240, "byte_length": 32, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
          }
          for _ in range(3)
        ],
        "values": values,
        "chain_inputs": [
          {"a": 2 * c, "b": 2 * c + 1, "a_src": "external", "b_src": "external"} for c in range(3)
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": c * 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 19 + c,
          }
          for c in range(3)
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }
  return asm, mlir, binding


def _gen_rvv_fadd_4096(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  """Pure-RVV 4096-element independent BF16 add under v4 (task_pairs=0, original RVV)."""
  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CN_SIGNAL_PHASE 0\n"
    "  CU_V4_ADD_A0 t0,0\n"
    "  CU_V4_ADD_A0 t1,8192\n"
    "  CU_V4_ADD_A0 t2,16384\n"
    "  li t3,512\n"
    ".Lrvv_4k:\n"
    "  vsetivli zero,8,e16,m1,ta,ma\n"
    "  vle16.v v4,(t0)\n"
    "  vle16.v v5,(t1)\n"
    "  vsetivli zero,8,e32,m2,ta,ma\n"
    "  vzext.vf2 v8,v4\n"
    "  vsll.vi v8,v8,16\n"
    "  vzext.vf2 v12,v5\n"
    "  vsll.vi v12,v12,16\n"
    "  vfadd.vv v16,v8,v12\n"
    "  vsetivli zero,8,e16,m1,ta,ma\n"
    "  vfncvtbf16.f.f.w v20,v16\n"
    "  vse16.v v20,(t2)\n"
    "  addi t0,t0,16\n"
    "  addi t1,t1,16\n"
    "  addi t2,t2,16\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lrvv_4k\n"
    "  CU_V4_FINISH 2\n"
  )
  mlir = _mlir_2in_1out(
    name,
    f"ctx_{name}",
    (4096,),
    (4096,),
    (4096,),
    in_names=("X", "B"),
    in_handles=("x", "b"),
    l1_bytes=24576,
    l2_bytes=28672,
  )
  ins, outs = _v4_io_views([4096], [4096], [4096], in_names=("X", "B"), in_handles=("x", "b"))
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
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
            "byte_length": 8192,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 8192,
            "byte_length": 8192,
            "event": 1,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 16384,
            "byte_length": 8192,
            "event": 2,
          },
        ],
        "events": [{"after": []}, {"after": []}, {"after": [0, 1]}],
        "operations": [],
        "views": [
          {"offset": 0, "byte_length": 8192, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 8192, "readable": True, "writable": True},
          {"offset": 16384, "byte_length": 8192, "readable": True, "writable": True},
        ],
        "chains": [],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [4096],
            "layout": "vector_1d",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [4096],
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
            "byte_length": 8192,
            "dtype": "bf16",
            "layout": "vector_1d",
            "shape": [4096],
            "value_id": 5,
          }
        ],
        "last_use": {"mode": "none"},
      },
    },
  }
  return asm, mlir, binding


def _gen_matmul_pure(name: str, target: str) -> tuple[str, str, dict[str, Any]]:
  """1-block 16x16x32 BF16 matmul (8,192 MACs) under v4 for dual_contention."""
  n = TARGET_TO_N[target]
  use_sel = n >= 2
  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CU_V4_SUBMIT 2\n"
    "  CN_WAIT 2\n"
    "  CU_V4_SUBMIT 3\n"
    "  CU_V4_ACC_MODE\n"
    f"{_sel_line(use_sel, 0)}"
    "  VTZERO 0\n"
    "  mv t0,a0\n"
    "  CU_V4_ADD_A0 t1,1024\n"
    "  li t3,16\n"
    ".Lmp_k:\n"
    "  CN_VSET_E16_M2 16\n"
    "  CU_V4_LOAD_TK2 t0,v8,v12\n"
    "  CU_V4_LOAD_TK2 t1,v16,v20\n"
    "  CU_V4_TK2_MODE 16\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,8,16\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmp_k\n"
    "  CN_SIGNAL_PHASE 0\n"
    "  CU_V4_ADD_A0 t1,2048\n"
    "  li t0,0\n"
    "  li t3,16\n"
    ".Lmp_d:\n"
    "  CU_V4_ACC_MODE\n"
    f"{_sel_line(use_sel, 2)}"
    "  VTMV_V_T 4,RX_T0\n"
    "  CN_VSET_E16_M2 16\n"
    "  vfncvtbf16.f.f.w v24,v4\n"
    "  vse16.v v24,(t1)\n"
    "  addi t1,t1,32\n"
    "  addi t0,t0,1\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmp_d\n"
    "  CU_V4_CHAIN_END 0\n"
    "  CN_WAIT 3\n"
    "  CU_V4_FINISH 4\n"
  )
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (32, 16), (32, 16), (16, 16), l1_bytes=3072, l2_bytes=4096)
  ins, outs = _v4_io_views([32, 16], [32, 16], [16, 16])
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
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
            "byte_length": 1024,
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
          {"offset": 0, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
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
        "chain_inputs": [{"a": 0, "b": 1, "a_src": "external", "b_src": "external"}],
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
  return asm, mlir, binding


def _gen_ablation(cell: str) -> tuple[str, str, dict[str, Any]]:
  """Fixed N=3, task_pairs=1, 3-block 16x16x32 PRELOAD ablation cell (24,576 MACs)."""
  name = {
    "serial": "v4_ablation_serial_n3",
    "operand_double_only": "v4_ablation_op_double_n3",
    "am_double_only": "v4_ablation_am_double_n3",
    "both_double": "v4_ablation_both_double_n3",
  }[cell]
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (96, 16), (96, 16), (48, 16), l1_bytes=8192, l2_bytes=10240)
  ins, outs = _v4_io_views([96, 16], [96, 16], [48, 16])

  if cell == "both_double":
    # Reuse proven V4-22 3-block rotating PRELOAD pipeline (`cu_v4_pipe3_s1.S`), renamed entry!
    raw_asm = (H / "kernels/library/cu/cu_v4_pipe3_s1.S").read_text(encoding="utf-8")
    asm = raw_asm.replace("CU_P3_ENTRY cu_v4_pipe3_s1", f"CU_P3_ENTRY {name}")
    ref_b = yaml.safe_load((H / "kernels/bindings/cu_v4_pipe3_s1_n3.yaml").read_text(encoding="utf-8"))
    ref_b["kernel"] = name
    ref_b["manifest_kernel"]["kernel_id"] = f"K-{name.upper().replace('_', '-')}"
    ref_b["manifest_kernel"]["source_node"] = name
    ref_b["manifest_kernel"]["setup_policy"]["last_use"] = {"mode": "whole_task"}
    return asm, mlir, ref_b

  # Common flat 3-block Frame layout for serial / operand_double_only / am_double_only:
  # A: 0:3072 (A0@0, A1@1024, A2@2048), B: 3072:3072 (B0@3072, B1@4096, B2@5120), Y: 6144:1536
  banks = (0, 1, 0)
  fgroups = (0, 1, 0) if cell == "operand_double_only" else (0, 0, 0)
  chain_after = ([2], [2], [2, 3])

  if cell == "serial":
    parts: list[str] = []
    for c in range(3):
      ao, bo, yo = c * 1024, 3072 + c * 1024, 6144 + c * 512
      parts.append(
        ("  CU_V4_SUBMIT 3\n" if c == 0 else "") + "  CU_V4_ACC_MODE\n"
        f"  CU_V4_SELECT {3 * c}\n"
        "  VTZERO 0\n"
        f"  CU_V4_ADD_A0 s0,{ao}\n"
        f"  CU_V4_ADD_A0 s1,{bo}\n"
        "  CN_VSET_E16_M2 16\n"
        "  li t3,16\n"
        f".Lser_l{c}:\n"
        f"  .globl __cn_load_a_begin_{c}\n__cn_load_a_begin_{c}:\n"
        "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
        f"  .globl __cn_load_a_end_{c}\n__cn_load_a_end_{c}:\n"
        "  addi s0,s0,32\n"
        f"  .globl __cn_load_b_begin_{c}\n__cn_load_b_begin_{c}:\n"
        "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
        f"  .globl __cn_load_b_end_{c}\n__cn_load_b_end_{c}:\n"
        "  addi s1,s1,32\n  addi t3,t3,-1\n"
        f"  bne t3,x0,.Lser_l{c}\n"
        "  CU_V4_TK2_MODE 16\n"
        "  li t3,16\n"
        f".Lser_m{c}:\n"
        f"  CU_V4_SELECT {3 * c + 1}\n"
        "  VTFMM_ALT 0,8,16\n"
        "  addi t3,t3,-1\n"
        f"  bne t3,x0,.Lser_m{c}\n"
        + ("  CN_SIGNAL_PHASE 0\n" if c == 2 else "")
        + f"  CU_V4_ADD_A0 t1,{yo}\n"
        "  li t0,0\n  li t3,16\n"
        f".Lser_d{c}:\n"
        "  CU_V4_ACC_MODE\n"
        f"  CU_V4_SELECT {3 * c + 2}\n"
        "  VTMV_V_T 4,RX_T0\n"
        "  CN_VSET_E16_M2 16\n"
        "  vfncvtbf16.f.f.w v24,v4\n"
        "  vse16.v v24,(t1)\n"
        "  addi t1,t1,32\n  addi t0,t0,1\n  addi t3,t3,-1\n"
        f"  bne t3,x0,.Lser_d{c}\n"
        + (f"  CU_V4_SUBMIT {4 + c}\n" if c < 2 else "")
        + f"  CU_V4_CHAIN_END {c}\n"
        f"  CN_WAIT {3 + c}\n"
      )
    asm = (
      '#include "cu_n4_common.inc"\n\n'
      f"CU_V4_ENTRY {name}\n"
      "  CU_V4_MOVE_SYNC 0\n"
      "  CU_V4_MOVE_SYNC 1\n"
      "  CU_V4_SUBMIT 2\n"
      "  CN_WAIT 2\n" + "".join(parts) + "  CU_V4_FINISH 6\n"
    )
  elif cell == "operand_double_only":
    # Single AM bank (0,0,0), dual operand groups (0,1,0):
    # Preload C0 into g0 -> interleave L(C1->g1) with M(C0 from g0) -> drain C0 + END 0 + WAIT 3 ->
    # Open C1 (bank 0) -> interleave L(C2->g0) with M(C1 from g1) -> drain C1 + END 1 + WAIT 4 ->
    # Open C2 (bank 0) -> run M(C2 from g0) -> drain C2 + END 2 + WAIT 5.
    asm = (
      '#include "cu_n4_common.inc"\n\n'
      f"CU_V4_ENTRY {name}\n"
      "  CU_V4_MOVE_SYNC 0\n"
      "  CU_V4_MOVE_SYNC 1\n"
      "  CN_SIGNAL_PHASE 0\n"
      "  CU_V4_SUBMIT 2\n"
      "  CN_WAIT 2\n"
      "  CU_V4_SUBMIT 3\n"
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 0\n"
      "  VTZERO 0\n"
      # Preload C0 into g0
      "  CU_V4_ADD_A0 s0,0\n"
      "  CU_V4_ADD_A0 s1,3072\n"
      "  CN_VSET_E16_M2 16\n"
      "  li t3,16\n"
      ".Lop_l0:\n"
      "  .globl __cn_load_a_begin_0\n__cn_load_a_begin_0:\n"
      "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
      "  .globl __cn_load_a_end_0\n__cn_load_a_end_0:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_0\n__cn_load_b_begin_0:\n"
      "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
      "  .globl __cn_load_b_end_0\n__cn_load_b_end_0:\n"
      "  addi s1,s1,32\n  addi t3,t3,-1\n"
      "  bne t3,x0,.Lop_l0\n"
      # Interleave L(C1->g1) with M(C0 from g0) — NO config op between load and MAC
      "  CU_V4_ADD_A0 s0,1024\n"
      "  CU_V4_ADD_A0 s1,4096\n"
      "  CN_VSET_E16_M2 16\n"
      "  CU_V4_TK2_MODE 16\n"
      "  li t3,16\n"
      ".Lop_lm01:\n"
      "  .globl __cn_load_a_begin_1\n__cn_load_a_begin_1:\n"
      "  vle16.v v0,(s0)\n  addi s0,s0,32\n  vle16.v v4,(s0)\n"
      "  .globl __cn_load_a_end_1\n__cn_load_a_end_1:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_1\n__cn_load_b_begin_1:\n"
      "  vle16.v v24,(s1)\n  addi s1,s1,32\n  vle16.v v28,(s1)\n"
      "  .globl __cn_load_b_end_1\n__cn_load_b_end_1:\n"
      "  addi s1,s1,32\n"
      "  CU_V4_SELECT 1\n"
      "  VTFMM_ALT 0,8,16\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lop_lm01\n"
      # Fully drain C0, keep phase alive by opening C1 BEFORE CHAIN_END 0 + WAIT 3!
      "  CU_V4_ADD_A0 t1,6144\n"
      "  li t0,0\n  li t3,16\n"
      ".Lop_d0:\n"
      "  CU_V4_ACC_MODE\n  CU_V4_SELECT 2\n  VTMV_V_T 4,RX_T0\n"
      "  CN_VSET_E16_M2 16\n  vfncvtbf16.f.f.w v24,v4\n  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n  addi t0,t0,1\n  addi t3,t3,-1\n  bne t3,x0,.Lop_d0\n"
      "  CU_V4_SUBMIT 4\n"
      "  CU_V4_CHAIN_END 0\n"
      "  CN_WAIT 3\n"
      # Seed C1 (bank 0) strictly after C0 WAIT, then interleave L(C2->g0) with M(C1 from g1)
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 3\n"
      "  VTZERO 0\n"
      "  CU_V4_ADD_A0 s0,2048\n"
      "  CU_V4_ADD_A0 s1,5120\n"
      "  CN_VSET_E16_M2 16\n"
      "  CU_V4_TK2_MODE 16\n"
      "  li t3,16\n"
      ".Lop_lm12:\n"
      "  .globl __cn_load_a_begin_2\n__cn_load_a_begin_2:\n"
      "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
      "  .globl __cn_load_a_end_2\n__cn_load_a_end_2:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_2\n__cn_load_b_begin_2:\n"
      "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
      "  .globl __cn_load_b_end_2\n__cn_load_b_end_2:\n"
      "  addi s1,s1,32\n"
      "  CU_V4_SELECT 4\n"
      "  VTFMM_ALT 0,0,24\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lop_lm12\n"
      "  CU_V4_ADD_A0 t1,6656\n"
      "  li t0,0\n  li t3,16\n"
      ".Lop_d1:\n"
      "  CU_V4_ACC_MODE\n  CU_V4_SELECT 5\n  VTMV_V_T 4,RX_T0\n"
      "  CN_VSET_E16_M2 16\n  vfncvtbf16.f.f.w v24,v4\n  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n  addi t0,t0,1\n  addi t3,t3,-1\n  bne t3,x0,.Lop_d1\n"
      "  CU_V4_SUBMIT 5\n"
      "  CU_V4_CHAIN_END 1\n"
      "  CN_WAIT 4\n"
      # Seed C2 (bank 0) strictly after C1 WAIT, run M(C2 from g0), drain C2 + WAIT 5
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 6\n"
      "  VTZERO 0\n"
      "  CU_V4_TK2_MODE 16\n"
      "  li t3,16\n"
      ".Lop_m2:\n"
      "  CU_V4_SELECT 7\n"
      "  VTFMM_ALT 0,8,16\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lop_m2\n"
      "  CU_V4_DRAIN_CHAIN 2,8,7168\n"
      "  CN_WAIT 5\n"
      "  CU_V4_FINISH 6\n"
    )
  else:
    # am_double_only: dual AM banks (0,1,0), single operand group (0,0,0):
    # Preload C0 -> finish ALL M(C0) (so g0 frees cleanly, zero L/M!) -> open C1 (bank 1) & seed ->
    # preload C1 into g0 (may overlap D0? Wait: do it BEFORE D0 or during D0 — doing it BEFORE D0
    # guarantees zero L/M AND zero L/D, then interleave M(C1) with D(C0) for pure M/D!).
    asm = (
      '#include "cu_n4_common.inc"\n\n'
      f"CU_V4_ENTRY {name}\n"
      "  CU_V4_MOVE_SYNC 0\n"
      "  CU_V4_MOVE_SYNC 1\n"
      "  CN_SIGNAL_PHASE 0\n"
      "  CU_V4_SUBMIT 2\n"
      "  CN_WAIT 2\n"
      "  CU_V4_SUBMIT 3\n"
      "  CU_V4_SUBMIT 4\n"
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 0\n"
      "  VTZERO 0\n"
      "  CU_V4_SELECT 3\n"
      "  VTZERO 0\n"
      # Preload C0 (g0) then finish all 16 M(C0)
      "  CU_V4_ADD_A0 s0,0\n"
      "  CU_V4_ADD_A0 s1,3072\n"
      "  CN_VSET_E16_M2 16\n"
      "  li t3,16\n"
      ".Lam_l0:\n"
      "  .globl __cn_load_a_begin_0\n__cn_load_a_begin_0:\n"
      "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
      "  .globl __cn_load_a_end_0\n__cn_load_a_end_0:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_0\n__cn_load_b_begin_0:\n"
      "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
      "  .globl __cn_load_b_end_0\n__cn_load_b_end_0:\n"
      "  addi s1,s1,32\n  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_l0\n"
      "  CU_V4_TK2_MODE 16\n"
      "  li t3,16\n"
      ".Lam_m0:\n"
      "  CU_V4_SELECT 1\n"
      "  VTFMM_ALT 0,8,16\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_m0\n"
      # Preload C1 into freed g0 AFTER all M(C0) retire (g0 is released after C0's last MAC)
      "  CU_V4_ADD_A0 s0,1024\n"
      "  CU_V4_ADD_A0 s1,4096\n"
      "  CN_VSET_E16_M2 16\n"
      "  li t3,16\n"
      ".Lam_l1:\n"
      "  .globl __cn_load_a_begin_1\n__cn_load_a_begin_1:\n"
      "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
      "  .globl __cn_load_a_end_1\n__cn_load_a_end_1:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_1\n__cn_load_b_begin_1:\n"
      "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
      "  .globl __cn_load_b_end_1\n__cn_load_b_end_1:\n"
      "  addi s1,s1,32\n  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_l1\n"
      # Interleave D(C0, bank 0) directly with M(C1, bank 1) -> pure M/D overlap!
      "  CU_V4_ADD_A0 t1,6144\n"
      "  li t0,0\n"
      "  li t3,16\n"
      ".Lam_md01:\n"
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 2\n"
      "  VTMV_V_T 4,RX_T0\n"
      "  CU_V4_TK2_MODE 16\n"
      "  CU_V4_SELECT 4\n"
      "  VTFMM_ALT 0,8,16\n"
      "  CN_VSET_E16_M2 16\n"
      "  vfncvtbf16.f.f.w v24,v4\n"
      "  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n"
      "  addi t0,t0,1\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_md01\n"
      "  CU_V4_CHAIN_END 0\n"
      "  CN_WAIT 3\n"
      # Open C2 on freed bank 0, preload C2 into freed g0, then interleave D(C1, bank 1) with M(C2, bank 0)!
      "  CU_V4_SUBMIT 5\n"
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 6\n"
      "  VTZERO 0\n"
      "  CU_V4_ADD_A0 s0,2048\n"
      "  CU_V4_ADD_A0 s1,5120\n"
      "  CN_VSET_E16_M2 16\n"
      "  li t3,16\n"
      ".Lam_l2:\n"
      "  .globl __cn_load_a_begin_2\n__cn_load_a_begin_2:\n"
      "  vle16.v v8,(s0)\n  addi s0,s0,32\n  vle16.v v12,(s0)\n"
      "  .globl __cn_load_a_end_2\n__cn_load_a_end_2:\n"
      "  addi s0,s0,32\n"
      "  .globl __cn_load_b_begin_2\n__cn_load_b_begin_2:\n"
      "  vle16.v v16,(s1)\n  addi s1,s1,32\n  vle16.v v20,(s1)\n"
      "  .globl __cn_load_b_end_2\n__cn_load_b_end_2:\n"
      "  addi s1,s1,32\n  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_l2\n"
      "  CU_V4_ADD_A0 t1,6656\n"
      "  li t0,0\n"
      "  li t3,16\n"
      ".Lam_md12:\n"
      "  CU_V4_ACC_MODE\n"
      "  CU_V4_SELECT 5\n"
      "  VTMV_V_T 4,RX_T0\n"
      "  CU_V4_TK2_MODE 16\n"
      "  CU_V4_SELECT 7\n"
      "  VTFMM_ALT 0,8,16\n"
      "  CN_VSET_E16_M2 16\n"
      "  vfncvtbf16.f.f.w v24,v4\n"
      "  vse16.v v24,(t1)\n"
      "  addi t1,t1,32\n"
      "  addi t0,t0,1\n"
      "  addi t3,t3,-1\n"
      "  bne t3,x0,.Lam_md12\n"
      "  CU_V4_CHAIN_END 1\n"
      "  CN_WAIT 4\n"
      "  CU_V4_DRAIN_CHAIN 2,8,7168\n"
      "  CN_WAIT 5\n"
      "  CU_V4_FINISH 6\n"
    )

  values: list[dict[str, Any]] = []
  for c in range(3):
    values.append(
      {
        "op": "binding_in",
        "binding": 0,
        "offset": c * 1024,
        "byte_length": 1024,
        "dtype": "bf16",
        "shape": [32, 16],
        "layout": "k_major",
      }
    )
    values.append(
      {
        "op": "binding_in",
        "binding": 1,
        "offset": c * 1024,
        "byte_length": 1024,
        "dtype": "bf16",
        "shape": [32, 16],
        "layout": "k_major",
      }
    )
  for c in range(3):
    values.append({"op": "chain_acc", "chain": c, "occurrence": 0})
  for c in range(3):
    values.append({"op": "narrow_rne", "in": [6 + c]})

  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n3",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 3072,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 3072,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": banks[0], "event": 3},
          {"kind": "chain", "logical_slot": 0, "bank": banks[1], "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": banks[2], "event": 5},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 6144,
            "byte_length": 1536,
            "event": 6,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": chain_after[0]},
          {"after": chain_after[1]},
          {"after": chain_after[2]},
          {"after": [3, 4, 5]},
        ],
        "operations": [
          {"chain": c, "step": step, "mode": mode}
          for c in range(3)
          for step, mode in (("seed", "FP32-MAC"), ("mac", "BF16-MAC-TK2"), ("drain", "FP32-MAC"))
        ],
        "views": [
          {"offset": 0, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1536, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
            "slice_k": 32,
            "first_group": fgroups[c],
            "a_view": 0,
            "b_view": 1,
            "a_ref": 0,
            "b_ref": 1,
            "a_offset": c * 1024,
            "b_offset": c * 1024,
            "a_stride": 32,
            "b_stride": 32,
          }
          for c in range(3)
        ],
        "values": values,
        "chain_inputs": [
          {"a": 2 * c, "b": 2 * c + 1, "a_src": "external", "b_src": "external"} for c in range(3)
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": c * 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 9 + c,
          }
          for c in range(3)
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }
  return asm, mlir, binding


def _gen_mfe_prefetch(name: str, target: str, *, prefetched: bool) -> tuple[str, str, dict[str, Any]]:
  """Row 7 matched MFE prefetch control (`serial` vs `prefetched`) via exact 2-site nop<->SUBMIT swap."""
  n = TARGET_TO_N[target]
  use_sel = n >= 2
  site1 = "  CU_V4_SUBMIT 4\n" if prefetched else "  nop\n"
  site2 = "  nop\n" if prefetched else "  CU_V4_SUBMIT 4\n"
  asm = (
    '#include "cu_n4_common.inc"\n\n'
    f"CU_V4_ENTRY {name}\n"
    "  CU_V4_MOVE_SYNC 0\n"
    "  CU_V4_MOVE_SYNC 1\n"
    "  CU_V4_SUBMIT 2\n"
    "  CN_WAIT 2\n"
    "  CU_V4_SUBMIT 3\n"
    "  CU_V4_ACC_MODE\n"
    f"{_op_mark(use_sel, 0, 'begin')}"
    f"{_sel_line(use_sel, 0)}"
    "  VTZERO 0\n"
    f"{_op_mark(use_sel, 0, 'end')}"
    "  mv t0,a0\n"
    "  CU_V4_ADD_A0 t1,8192\n"
    # First 16 TK2 pairs of block 0
    "  li t3,16\n"
    f"{_op_mark(use_sel, 1, 'begin')}"
    ".Lmfe_b0a:\n"
    "  CN_VSET_E16_M2 16\n"
    "  CU_V4_LOAD_TK2 t0,v8,v12\n"
    "  CU_V4_LOAD_TK2 t1,v16,v20\n"
    "  CU_V4_TK2_MODE 16\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,8,16\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmfe_b0a\n"
    # SITE 1: exact 1-word swap (outside all op_markers on N=1 too? Keep inside op1? No: nop has no VME op!)
    f"{site1}"
    # 4x unrolled TK2 loop (28 x 4 = 112 pairs): 4 back-to-back MAC parents keep PE active
    # for 18 edges (> MFE's 17-cycle gap between 19-cycle frame_write beats) for overlap.
    "  li t3,28\n"
    ".Lmfe_b0b:\n"
    "  CN_VSET_E16_M2 16\n"
    "  CU_V4_LOAD_TK2 t0,v0,v4\n"
    "  CU_V4_LOAD_TK2 t1,v16,v20\n"
    "  CU_V4_LOAD_TK2 t0,v2,v6\n"
    "  CU_V4_LOAD_TK2 t1,v18,v22\n"
    "  CU_V4_LOAD_TK2 t0,v8,v12\n"
    "  CU_V4_LOAD_TK2 t1,v24,v28\n"
    "  CU_V4_LOAD_TK2 t0,v10,v14\n"
    "  CU_V4_LOAD_TK2 t1,v26,v30\n"
    "  CU_V4_TK2_MODE 16\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,0,16\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,2,18\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,8,24\n"
    f"{_sel_line(use_sel, 1)}"
    "  VTFMM_ALT 0,10,26\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmfe_b0b\n"
    f"{_op_mark(use_sel, 1, 'end')}"
    # Drain block 0 -> Y0@24576
    "  CU_V4_ADD_A0 t1,24576\n"
    "  li t0,0\n"
    "  li t3,16\n"
    ".Lmfe_d0:\n"
    "  CU_V4_ACC_MODE\n"
    f"{_op_mark(use_sel, 2, 'begin')}"
    f"{_sel_line(use_sel, 2)}"
    "  VTMV_V_T 4,RX_T0\n"
    f"{_op_mark(use_sel, 2, 'end')}"
    "  CN_VSET_E16_M2 16\n"
    "  vfncvtbf16.f.f.w v24,v4\n"
    "  vse16.v v24,(t1)\n"
    "  addi t1,t1,32\n"
    "  addi t0,t0,1\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmfe_d0\n"
    # SITE 2: exact 1-word swap (after block 0 drains, before WAIT 4 and chain-1 keepalive open)
    f"{site2}"
    "  CN_WAIT 4\n"
    "  CN_SIGNAL_PHASE 0\n"
    "  CU_V4_SUBMIT 5\n"
    "  CU_V4_CHAIN_END 0\n"
    "  CN_WAIT 3\n"
    # Block 1 on B1@16384
    "  CU_V4_ACC_MODE\n"
    f"{_op_mark(use_sel, 3, 'begin')}"
    f"{_sel_line(use_sel, 3)}"
    "  VTZERO 0\n"
    f"{_op_mark(use_sel, 3, 'end')}"
    "  mv t0,a0\n"
    "  CU_V4_ADD_A0 t1,16384\n"
    "  li t3,128\n"
    ".Lmfe_b1:\n"
    "  CN_VSET_E16_M2 16\n"
    "  CU_V4_LOAD_TK2 t0,v8,v12\n"
    "  CU_V4_LOAD_TK2 t1,v16,v20\n"
    "  CU_V4_TK2_MODE 16\n"
    f"{_op_mark(use_sel, 4, 'begin')}"
    f"{_sel_line(use_sel, 4)}"
    "  VTFMM_ALT 0,8,16\n"
    f"{_op_mark(use_sel, 4, 'end')}"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmfe_b1\n"
    "  CU_V4_ADD_A0 t1,25088\n"
    "  li t0,0\n"
    "  li t3,16\n"
    ".Lmfe_d1:\n"
    "  CU_V4_ACC_MODE\n"
    f"{_op_mark(use_sel, 5, 'begin')}"
    f"{_sel_line(use_sel, 5)}"
    "  VTMV_V_T 4,RX_T0\n"
    f"{_op_mark(use_sel, 5, 'end')}"
    "  CN_VSET_E16_M2 16\n"
    "  vfncvtbf16.f.f.w v24,v4\n"
    "  vse16.v v24,(t1)\n"
    "  addi t1,t1,32\n"
    "  addi t0,t0,1\n"
    "  addi t3,t3,-1\n"
    "  bne t3,x0,.Lmfe_d1\n"
    "  CU_V4_CHAIN_END 1\n"
    "  CN_WAIT 5\n"
    "  CU_V4_FINISH 6\n"
  )
  mlir = _mlir_2in_1out(name, f"ctx_{name}", (256, 16), (512, 16), (32, 16), l1_bytes=25600, l2_bytes=28672)
  ins, outs = _v4_io_views([256, 16], [512, 16], [32, 16])
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 8192,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 8192,
            "byte_length": 8192,
            "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 8192,
            "frame_offset": 16384,
            "byte_length": 8192,
            "event": 4,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 5},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 24576,
            "byte_length": 1024,
            "event": 6,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": []},
          {"after": [2, 4]},
          {"after": [3, 5]},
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
          {"offset": 0, "byte_length": 8192, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 16384, "readable": True, "writable": True},
          {"offset": 24576, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 256,
            "m_mask": 65535,
            "n_mask": 65535,
          }
          for _ in range(2)
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 8192,
            "byte_length": 8192,
            "dtype": "bf16",
            "shape": [256, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [3]},
          {"op": "narrow_rne", "in": [4]},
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
  return asm, mlir, binding


def _gen_last_use(name: str, target: str, *, reclaim: bool) -> tuple[str, str, dict[str, Any]]:
  """Row 8 matched W1 last-use control: byte-identical .text, differing ONLY in policy.last_use."""
  asm = (H / "kernels/library/cu/cu_n4_matmul_relu.S").read_text(encoding="utf-8")
  asm = asm.replace("CU_V4_ENTRY cu_n4_matmul_relu", f"CU_V4_ENTRY {name}")
  mlir = (H / "kernels/library/cu/cu_n4_matmul_relu.mlir").read_text(encoding="utf-8")
  mlir = mlir.replace("@cu_n4_matmul_relu", f"@{name}")
  ref = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_relu.yaml").read_text(encoding="utf-8"))
  ref["kernel"] = name
  ref["target"] = target
  ref["manifest_kernel"]["kernel_id"] = f"K-{name.upper().replace('_', '-')}"
  ref["manifest_kernel"]["source_node"] = name
  ref["manifest_kernel"]["setup_policy"]["last_use"] = (
    {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3, 4]}
    if reclaim
    else {"mode": "whole_task"}
  )
  return asm, mlir, ref


def _peak_load_and_mac_asm(use_sel: bool, mac_op: int, a_off: int, b_off: int, m: int, tk: int) -> str:
  lines: list[str] = []
  # Exact cu_peak.inc sequence: preload all 4 parents' A/B into VRF (youngest K first), then 4 MACs.
  lines.append(f"  CU_V4_ADD_A0 t0,{a_off + 3 * tk * 2 * m}")
  lines.append(f"  CU_V4_ADD_A0 t1,{b_off + 3 * tk * 32}")
  lines.append("  CN_VSET_E16_M2 16")
  if tk == 2:
    lines.append("  addi t3,t0,32")
    lines.append("  addi a3,t1,32")
    for alo, ahi, blo, bhi, step in (
      ("v10", "v14", "v26", "v30", True),
      ("v8", "v12", "v24", "v28", True),
      ("v2", "v6", "v18", "v22", True),
      ("v0", "v4", "v16", "v20", False),
    ):
      lines.extend(
        [f"  vle16.v {alo},(t0)", f"  vle16.v {ahi},(t3)", f"  vle16.v {blo},(t1)", f"  vle16.v {bhi},(a3)"]
      )
      if step:
        lines.extend(["  addi t0,t0,-64", "  addi t3,t3,-64", "  addi t1,t1,-64", "  addi a3,a3,-64"])
  else:
    for reg in ("v26", "v24", "v18"):
      lines.append(f"  vle16.v {reg},(t1)")
      lines.append("  addi t1,t1,-32")
    lines.append("  vle16.v v16,(t1)")
    if m != 16:
      lines.append(f"  CN_VSET_E16_M2 {m}")
    for reg in ("v10", "v8", "v2"):
      lines.append(f"  vle16.v {reg},(t0)")
      lines.append(f"  addi t0,t0,{-2 * m}")
    lines.append("  vle16.v v0,(t0)")
  lines.append("  MSETMTYPE a1,a2")
  lines.append("  MSETTN x0,t2")
  if not use_sel:
    lines.append(f"  .globl __cn_op_begin_{mac_op}\n__cn_op_begin_{mac_op}:")
  for vs2, vs1 in ((0, 16), (2, 18), (8, 24), (10, 26)):
    if use_sel:
      lines.append(f"  CU_V4_SELECT {mac_op}")
    lines.append(f"  VTFMM_ALT 0,{vs2},{vs1}")
  if not use_sel:
    lines.append(f"  .globl __cn_op_end_{mac_op}\n__cn_op_end_{mac_op}:")
  return "\n".join(lines) + "\n"


def _peak_drain_asm(use_sel: bool, drain_op: int, m: int, y_off: int) -> str:
  lines = [f"  CU_V4_ADD_A0 t1,{y_off}", "  CN_VSET_E16_M2 0"]
  if not use_sel:
    lines.append(f"  .globl __cn_op_begin_{drain_op}\n__cn_op_begin_{drain_op}:")
  for base in (0, 4, 8, 12):
    if base >= m:
      continue
    lines.extend(["  MSETMTYPE t4,t5", "  MSETTN x0,t2"])
    for vd in (4, 8, 12, 16):
      lines.append(f"  li t0,{base + vd // 4 - 1}")
      if use_sel:
        lines.append(f"  CU_V4_SELECT {drain_op}")
      lines.append(f"  VTMV_V_T {vd},RX_T0")
    lines.append("  CN_VSET_E16_M2 16")
    for src in ("v4", "v8", "v12", "v16"):
      lines.extend([f"  vfncvtbf16.f.f.w v24,{src}", "  vse16.v v24,(t1)", "  addi t1,t1,32"])
  if not use_sel:
    lines.append(f"  .globl __cn_op_end_{drain_op}\n__cn_op_end_{drain_op}:")
  return "\n".join(lines) + "\n"


def _peak_mode_regs_asm(m: int, tk: int) -> str:
  mtype_acc = "VME_MTYPE_FP32_MAC" if m == 16 else "VME_MTYPE_FP32_TAIL"
  vtype_acc = "VME_VTYPE_FP32_MAC" if m == 16 else "VME_VTYPE_FP32_TAIL"
  if tk == 2:
    mtype_mac, vtype_mac = "VME_MTYPE_BF16_TK2", "VME_VTYPE_BF16_TK2"
  elif m == 16:
    mtype_mac, vtype_mac = "VME_MTYPE_BF16_TK1", "VME_VTYPE_BF16_TK1"
  else:
    mtype_mac, vtype_mac = "VME_MTYPE_BF16_TAIL", "VME_VTYPE_BF16_TAIL"
  return f"  li t4,{mtype_acc}\n  li t5,{vtype_acc}\n  li t2,16\n  li a1,{mtype_mac}\n  li a2,{vtype_mac}\n"


def _gen_peak_standard(name: str, target: str, chains: int, mode: str) -> tuple[str, str, dict[str, Any]]:
  """1-chain probe/peer or 2-chain peer peak microkernel under v4 (matches cu_peak.inc order)."""
  n = TARGET_TO_N[target]
  use_sel = n >= 2
  m, tn, tk, _mtag, acc = PEAK_MODES[mode]
  k = PEAK_PARENTS * tk
  a_block, b_block, y_block = 2 * k * m, 2 * k * tn, 2 * m * tn
  a_bytes, b_bytes, y_bytes = chains * a_block, chains * b_block, chains * y_block
  a_shape, b_shape, y_shape = (chains * k, m), (chains * k, tn), (chains * m, tn)

  # Action order matches cu_peak.inc: 0=A in, 1=B in, 2=phase(chains), 3..=chains, out=Y out
  # Submitted: phase FIRST (2), then A (0), B (1), wait 0/1, then chains!
  lines = [
    '#include "cu_n4_common.inc"\n',
    f"CU_V4_ENTRY {name}",
    "  CU_V4_SUBMIT 2",
    "  CN_WAIT 2",
    "  CU_V4_SUBMIT 0",
    "  CU_V4_SUBMIT 1",
    "  CN_WAIT 0",
    "  CN_WAIT 1",
    "  CU_V4_SUBMIT 3",
  ]
  if chains == 2:
    lines.append("  CU_V4_SUBMIT 4")
  lines.append(_peak_mode_regs_asm(m, tk).rstrip())
  lines.extend(["  CN_VSET_E16_M2 0", "  MSETMTYPE t4,t5", "  MSETTN x0,t2"])
  for c in range(chains):
    if not use_sel:
      lines.append(f"  .globl __cn_op_begin_{c}\n__cn_op_begin_{c}:")
    else:
      lines.append(f"  CU_V4_SELECT {c}")
    lines.append("  VTZERO 0")
    if not use_sel:
      lines.append(f"  .globl __cn_op_end_{c}\n__cn_op_end_{c}:")
  for c in range(chains):
    lines.append(
      _peak_load_and_mac_asm(use_sel, chains + c, c * a_block, 1024 + c * b_block, m, tk).rstrip()
    )
  # Exact cu_peak.inc:171 placement: INPUT_RELEASED after peer's MAC burst, BEFORE drain!
  lines.append("  CN_SIGNAL_PHASE 0")
  for c in range(chains):
    lines.append(_peak_drain_asm(use_sel, 2 * chains + c, m, 2048 + c * y_block).rstrip())
    lines.append(f"  CU_V4_CHAIN_END {c}")
  for c in range(chains):
    lines.append(f"  CN_WAIT {3 + c}")
  lines.append(f"  CU_V4_FINISH {3 + chains}")
  asm = "\n".join(lines) + "\n"

  mlir = _mlir_2in_1out(name, f"ctx_{name}", a_shape, b_shape, y_shape, l1_bytes=3072, l2_bytes=4096)
  ins, outs = _v4_io_views(a_shape, b_shape, y_shape)
  family = "c048_tm12" if mode == "BF16-TAIL" else "reference"
  values: list[dict[str, Any]] = []
  for c in range(chains):
    values.append(
      {
        "op": "binding_in",
        "binding": 0,
        "offset": c * a_block,
        "byte_length": a_block,
        "dtype": "bf16",
        "shape": [k, m],
        "layout": "k_major",
      }
    )
    values.append(
      {
        "op": "binding_in",
        "binding": 1,
        "offset": c * b_block,
        "byte_length": b_block,
        "dtype": "bf16",
        "shape": [k, tn],
        "layout": "k_major",
      }
    )
  for c in range(chains):
    values.append({"op": "chain_acc", "chain": c, "occurrence": 0})
  for c in range(chains):
    values.append({"op": "narrow_rne", "in": [2 * chains + c]})
  out_act = 3 + chains
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": target,
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": chains,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": a_bytes,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 1024,
            "byte_length": b_bytes,
            "event": 1,
          },
          {"kind": "phase", "instances": chains, "event": 2},
          *({"kind": "chain", "logical_slot": c, "bank": 0, "event": 3 + c} for c in range(chains)),
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": y_bytes,
            "event": out_act,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": []},
          *({"after": [0, 1, 2]} for _ in range(chains)),
          {"after": [3 + c for c in range(chains)]},
        ],
        "operations": [
          {"chain": c, "step": step, "mode": omode}
          for step, omode in (("seed", acc), ("mac", mode), ("drain", acc))
          for c in range(chains)
        ],
        "views": [
          {"offset": 0, "byte_length": a_bytes, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": b_bytes, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": y_bytes, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": family,
            "m": m,
            "n": tn,
            "k": k,
            "m_mask": (1 << m) - 1,
            "n_mask": (1 << tn) - 1,
          }
          for _ in range(chains)
        ],
        "values": values,
        "chain_inputs": [
          {"a": 2 * c, "b": 2 * c + 1, "a_src": "external", "b_src": "external"} for c in range(chains)
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": c * y_block,
            "byte_length": y_block,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [m, tn],
            "value_id": 3 * chains + c,
          }
          for c in range(chains)
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }
  return asm, mlir, binding


def _gen_peak_vme3(name: str, mode: str) -> tuple[str, str, dict[str, Any]]:
  """probe_vme3 on cu_c2_n4/vme3: phase(2) first, vme3 (slot=1) sub-range moves + burst + drain,
  THEN deferred companion vme2 (slot=0) sub-range moves + work (BLOCKER-2 + CONCERN-3.5)."""
  m, tn, tk, _mtag, acc = PEAK_MODES[mode]
  k = PEAK_PARENTS * tk
  a_half, b_half, y_half = 2 * k * m, 2 * k * tn, 2 * m * tn
  a_bytes, b_bytes, y_bytes = 2 * a_half, 2 * b_half, 2 * y_half
  a_shape, b_shape, y_shape = (2 * k, m), (2 * k, tn), (2 * m, tn)

  # Actions:
  #   0: phase(instances=2) -> slot0=vme2, slot1=vme3
  #   1: move in A[0:a_half] -> frame 0 (vme3 A ONLY!)
  #   2: move in B[0:b_half] -> frame 1024 (vme3 B ONLY!)
  #   3: chain 0 (logical_slot=1 = vme3, bank=0, after=[0, 1, 2])
  #   4: move in A[a_half:2*a_half] -> frame a_half (deferred vme2 A, after=[3])
  #   5: move in B[b_half:2*b_half] -> frame 1024+b_half (deferred vme2 B, after=[3])
  #   6: chain 1 (logical_slot=0 = vme2, bank=0, after=[0, 4, 5])
  #   7: move out Y[0:2*y_half] (after=[3, 6])
  # Operations: 0=seed(c0), 1=mac(c0), 2=drain(c0), 3=seed(c1), 4=mac(c1), 5=drain(c1)
  lines = [
    '#include "cu_n4_common.inc"\n',
    f"CU_V4_ENTRY {name}",
    "  CU_V4_SUBMIT 0",
    "  CN_WAIT 0",
    "  CU_V4_SUBMIT 1",
    "  CU_V4_SUBMIT 2",
    "  CN_WAIT 1",
    "  CN_WAIT 2",
    "  CU_V4_SUBMIT 3",
    _peak_mode_regs_asm(m, tk).rstrip(),
    "  CN_VSET_E16_M2 0",
    "  MSETMTYPE t4,t5",
    "  MSETTN x0,t2",
    "  CU_V4_SELECT 0",
    "  VTZERO 0",
    _peak_load_and_mac_asm(True, 1, 0, 1024, m, tk).rstrip(),
    _peak_drain_asm(True, 2, m, 2048).rstrip(),
    "  CU_V4_CHAIN_END 0",
    "  CN_WAIT 3",
    # Companion vme2 inbound moves & work strictly AFTER vme3 completes & drains!
    "  CU_V4_SUBMIT 4",
    "  CU_V4_SUBMIT 5",
    "  CN_WAIT 4",
    "  CN_WAIT 5",
    "  CN_SIGNAL_PHASE 0",
    "  CU_V4_SUBMIT 6",
    "  CN_VSET_E16_M2 0",
    "  MSETMTYPE t4,t5",
    "  MSETTN x0,t2",
    "  CU_V4_SELECT 3",
    "  VTZERO 0",
    _peak_load_and_mac_asm(True, 4, a_half, 1024 + b_half, m, tk).rstrip(),
    _peak_drain_asm(True, 5, m, 2048 + y_half).rstrip(),
    "  CU_V4_CHAIN_END 1",
    "  CN_WAIT 6",
    "  CU_V4_FINISH 7",
  ]
  asm = "\n".join(lines) + "\n"

  mlir = _mlir_2in_1out(name, f"ctx_{name}", a_shape, b_shape, y_shape, l1_bytes=3072, l2_bytes=4096)
  ins, outs = _v4_io_views(a_shape, b_shape, y_shape)
  family = "c048_tm12" if mode == "BF16-TAIL" else "reference"
  binding = {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-{name.upper().replace('_', '-')}",
      "kernel_version": 1,
      "source_node": name,
      "ins": ins,
      "outs": outs,
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 2,
        "actions": [
          {"kind": "phase", "instances": 2, "event": 0},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": a_half,
            "event": 1,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 1024,
            "byte_length": b_half,
            "event": 2,
          },
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 3},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": a_half,
            "frame_offset": a_half,
            "byte_length": a_half,
            "event": 4,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": b_half,
            "frame_offset": 1024 + b_half,
            "byte_length": b_half,
            "event": 5,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 6},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": y_bytes,
            "event": 7,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": [0, 1, 2]},
          {"after": [3]},
          {"after": [3]},
          {"after": [0, 4, 5]},
          {"after": [3, 6]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": acc},
          {"chain": 0, "step": "mac", "mode": mode},
          {"chain": 0, "step": "drain", "mode": acc},
          {"chain": 1, "step": "seed", "mode": acc},
          {"chain": 1, "step": "mac", "mode": mode},
          {"chain": 1, "step": "drain", "mode": acc},
        ],
        "views": [
          {"offset": 0, "byte_length": a_bytes, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": b_bytes, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": y_bytes, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": family,
            "m": m,
            "n": tn,
            "k": k,
            "m_mask": (1 << m) - 1,
            "n_mask": (1 << tn) - 1,
          }
          for _ in range(2)
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": a_half,
            "dtype": "bf16",
            "shape": [k, m],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": b_half,
            "dtype": "bf16",
            "shape": [k, tn],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 0,
            "offset": a_half,
            "byte_length": a_half,
            "dtype": "bf16",
            "shape": [k, m],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": b_half,
            "byte_length": b_half,
            "dtype": "bf16",
            "shape": [k, tn],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [4]},
          {"op": "narrow_rne", "in": [5]},
        ],
        "chain_inputs": [
          {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
          {"a": 2, "b": 3, "a_src": "external", "b_src": "external"},
        ],
        "outputs": [
          {
            "binding": 2,
            "l2_offset": 0,
            "byte_length": y_half,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [m, tn],
            "value_id": 6,
          },
          {
            "binding": 2,
            "l2_offset": y_half,
            "byte_length": y_half,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [m, tn],
            "value_id": 7,
          },
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }
  return asm, mlir, binding


def v4_program_spec(config: str, program: str) -> tuple[str, str, dict[str, Any]]:
  """Pure deterministic generator returning (asm, mlir, binding_dict) for any V4-26 CU program."""
  if program == "v4_dense_s2_n3":
    return _gen_dense_s2(program, "cu_c2_n3")
  if program == "v4_dense_s2_n4":
    return _gen_dense_s2(program, "cu_c2_n4")
  if program in ("v4_dense_s1_n1", "v4_dense_s1_n2", "v4_dense_s1_n3"):
    return _gen_dense_s1(program, config)
  if program in ("v4_short_tail_n1", "v4_short_tail_n3", "v4_short_tail_n4"):
    return _gen_short_tail(program, config)
  if program in ("v4_fused3_n1", "v4_fused3_n3", "v4_fused3_n4"):
    return _gen_fused3(program, config)
  if program in ("v4_rvv_fadd_4096_n3", "v4_rvv_fadd_4096_n4"):
    return _gen_rvv_fadd_4096(program, config)
  if program in ("v4_matmul_pure_n1", "v4_matmul_pure_n2", "v4_matmul_pure_n3", "v4_matmul_pure_n4"):
    return _gen_matmul_pure(program, config)
  if program == "v4_ablation_serial_n3":
    return _gen_ablation("serial")
  if program == "v4_ablation_op_double_n3":
    return _gen_ablation("operand_double_only")
  if program == "v4_ablation_am_double_n3":
    return _gen_ablation("am_double_only")
  if program == "v4_ablation_both_double_n3":
    return _gen_ablation("both_double")
  if program == "v4_mfe_serial_n1":
    return _gen_mfe_prefetch(program, "cu_c2_n1", prefetched=False)
  if program == "v4_mfe_prefetched_n1":
    return _gen_mfe_prefetch(program, "cu_c2_n1", prefetched=True)
  if program == "v4_mfe_serial_n3":
    return _gen_mfe_prefetch(program, "cu_c2_n3", prefetched=False)
  if program == "v4_mfe_prefetched_n3":
    return _gen_mfe_prefetch(program, "cu_c2_n3", prefetched=True)
  if program == "v4_last_use_whole_n3":
    return _gen_last_use(program, "cu_c2_n3", reclaim=False)
  if program == "v4_last_use_reclaim_n3":
    return _gen_last_use(program, "cu_c2_n3", reclaim=True)
  if program == "v4_last_use_whole_n4":
    return _gen_last_use(program, "cu_c2_n4", reclaim=False)
  if program == "v4_last_use_reclaim_n4":
    return _gen_last_use(program, "cu_c2_n4", reclaim=True)
  for mode, (_m, _tn, _tk, mtag, _acc) in PEAK_MODES.items():
    for n in (1, 2, 3, 4):
      if program == f"v4_peak_s1_{mtag}_n{n}":
        return _gen_peak_standard(program, f"cu_c2_n{n}", 1, mode)
    for n in (3, 4):
      if program == f"v4_peak_s2_peer_{mtag}_n{n}":
        return _gen_peak_standard(program, f"cu_c2_n{n}", 2, mode)
    if program == f"v4_peak_vme3_{mtag}_n4":
      return _gen_peak_vme3(program, mode)
  raise CaptureError("input_error", f"unknown V4-26 program {config}/{program}")


def required_program_pairs() -> tuple[tuple[str, str], ...]:
  """Sorted deduplicated (config, program) pairs required by all 55 measurement + 60 peak rows."""
  seen: set[tuple[str, str]] = set()
  for row in all_profile_rows("cold"):
    for p in row.programs:
      seen.add((row.config, p))
  for pc in all_peak_cases():
    for p in pc.programs:
      seen.add((pc.target, p))
  return tuple(sorted(seen))


def build_package(config_name: str, program: str, out_dir: Path) -> Path:
  """Build one V4-26 package (legacy cs1_c2 via cn.sh package, or V4 via cu_kernel_build.build)."""
  if (out_dir / "release.yaml").is_file() and (out_dir / "slot_freeze.json").is_file():
    return out_dir
  if out_dir.exists():
    shutil.rmtree(out_dir)
  out_dir.parent.mkdir(parents=True, exist_ok=True)
  if config_name == "cs1_c2":
    binding_path = H / "kernels/bindings" / f"{program}.yaml"
    cfg_path = H / "configs/cs1_c2.yaml"
    cmd = [
      "bash",
      str(CN_SH),
      "package",
      "--binding",
      str(binding_path),
      "--config",
      str(cfg_path),
      "--out",
      str(out_dir),
    ]
    res = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
    if res.returncode != 0:
      raise RuntimeError(f"cn package failed for cs1_c2/{program}: {res.stdout}\n{res.stderr}")
    return out_dir

  if str(SCRIPTS_LIB) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_LIB))
  import cu_kernel_build as ckb

  asm, mlir, binding = v4_program_spec(config_name, program)
  cfg = yaml.safe_load((H / f"configs/{config_name}.yaml").read_bytes())
  orig_lib = ckb.LIB
  with tempfile.TemporaryDirectory(prefix="cn-v4-pkg-") as td:
    tmp_lib = Path(td)
    cu_dir = tmp_lib / "cu"
    cu_dir.mkdir(parents=True)
    for item in (orig_lib / "vme_zvt.inc", orig_lib / "c049_rvv.inc"):
      (tmp_lib / item.name).write_bytes(item.read_bytes())
    for item in (orig_lib / "cu").iterdir():
      if item.suffix in (".inc", ".ld"):
        (cu_dir / item.name).write_bytes(item.read_bytes())
    (cu_dir / f"{program}.S").write_text(asm, encoding="utf-8")
    (cu_dir / f"{program}.mlir").write_text(mlir, encoding="utf-8")
    ckb.LIB = tmp_lib
    try:
      ckb.build(binding, cfg, out_dir)
    finally:
      ckb.LIB = orig_lib
  return out_dir


def build_all_packages(
  packages_root: Path, *, only_pairs: Iterable[tuple[str, str]] | None = None
) -> dict[str, dict[str, str]]:
  """Build all (or selected) V4-26 packages and return SHA-256 inventory per `<config>/<program>`."""
  pairs = tuple(sorted(set(only_pairs))) if only_pairs is not None else required_program_pairs()
  inventory: dict[str, dict[str, str]] = {}
  for cfg_name, prog in pairs:
    out_dir = packages_root / cfg_name / prog
    build_package(cfg_name, prog, out_dir)
    key = f"{cfg_name}/{prog}"
    inventory[key] = {
      name: hashlib.sha256((out_dir / name).read_bytes()).hexdigest()
      for name in ("release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf")
    }
  return inventory
