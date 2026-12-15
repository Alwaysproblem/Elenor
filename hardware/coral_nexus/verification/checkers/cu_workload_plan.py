"""Immutable T040 comparison rows. Selection never chooses a new hardware capability."""

from __future__ import annotations

from dataclasses import dataclass, replace

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  WorkloadCase,
  dense_steady_pair_cases,
  dual_contention_cases,
  fused3_full_case,
  rvv_relu_256_oracle,
  rvv_steady_4k_case,
  short_tail_legacy_case,
)

_TARGETS = {"A": "cs1_c2", "B": "cu_c2_n1", "pool_control": "cu_c2_n2", "C": "cu_c2_n3"}


@dataclass(frozen=True, slots=True)
class WorkloadRow:
  workload: str
  name: str
  variant: str
  temperature: str
  programs: tuple[str, ...]  # selected A, then optional independent B; each release has both slots
  waves: tuple[WaveSpec, ...]
  prefetch: tuple[str, ...] = ()

  @property
  def target(self) -> str:
    return _TARGETS[self.variant]

  @property
  def cu(self) -> bool:
    return self.variant != "A" and self.workload != "rvv_steady"

  @property
  def config(self) -> str:
    return self.target if self.cu else "cs1_c2"

  @property
  def provider(self) -> str:
    if self.cu and self.workload == "short_tail":
      return self.target.replace("cu_c2_", "cu_exec_r5_")
    return self.target

  @property
  def measured(self) -> tuple[WaveSpec, ...]:
    return tuple(w for w in self.waves if not w.warmup)


def _primed(row: WorkloadRow) -> WorkloadRow:
  """Prime each distinct slot in this session, then fence every measured admission behind it."""
  if row.temperature == "cold":
    return row
  first: dict[str, WaveSpec] = {}
  for w in row.waves:
    first.setdefault(w.slot, w)
  prefix = []
  previous = None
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


def _dense(temperature: str) -> list[WorkloadRow]:
  cases = dense_steady_pair_cases()
  serial = tuple(
    WaveSpec(f"p{i}", 0, "A", case, f"p{i - 1}" if i else None) for i, case in enumerate(cases)
  )
  rows = [
    WorkloadRow("dense_steady", name, variant, temperature, (program,), serial)
    for name, variant, program in (
      ("B_serial", "B", "cu_dense_k256_n1"),
      ("C_same_task_pair", "C", "cu_dense_k256_pair_n3"),
    )
  ]
  # Every dual row uses the same paired dispatch order, owners and warm-up barrier.
  # Only prefetch order changes; p0/p1 and p6/p7 delimit steady work.
  for variant, programs in (
    ("B", ("cu_dense_k256_n1",)),
    ("pool_control", ("cu_dense_k256_n2",)),
    ("C", ("cu_dense_k256_pair_n3", "cu_dense_k256_n3")),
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
      for i, case in enumerate(cases)
    )
    for order, ids in (("grouped", (0, 2, 4, 6, 1, 3, 5, 7)), ("interleaved", tuple(range(8)))):
      rows.append(
        WorkloadRow(
          "dense_steady",
          f"{variant}_dual_{order}",
          variant,
          temperature,
          programs,
          waves,
          tuple(f"p{i}" for i in ids),
        )
      )
  return rows


def _short(temperature: str) -> list[WorkloadRow]:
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
    WorkloadRow("short_tail", f"{variant}_{scope}", variant, temperature, (program,), waves[:count])
    for variant, program in (
      ("A", "matmul_kblock_tail"),
      ("B", "cu_short_tail_n1_v3"),
      ("C", "cu_short_tail_n3_v3"),
    )
    for scope, count in (("single", 1), ("batch", 2))
  ]


def _fused(temperature: str) -> list[WorkloadRow]:
  case = fused3_full_case()
  waves: list[WaveSpec] = []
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
    waves.append(WaveSpec(matrix.name, 0, "A", matrix, waves[-1].wave_id if waves else None))
  for i in range(3):
    # Expected C contributes only to the oracle. No HBM binding, initialization or host copy for X.
    y, rf = rvv_relu_256_oracle(case.per_block_c[i])
    if y != case.per_block_y[i]:
      raise CaptureError("input_error", "independent epilogue disagrees with fused oracle")
    relu = WorkloadCase(f"relu{i}", {}, {"Y": y}, 0, rf, 0, 1)
    waves.append(WaveSpec(relu.name, 0, "B", relu, waves[-1].wave_id, input_from=f"matrix{i}"))
  return [
    WorkloadRow("fused", "A_nonfused", "A", temperature, ("matmul_kblock", "rvv_relu_256"), tuple(waves)),
    *(
      WorkloadRow(
        "fused",
        f"{variant}_fused",
        variant,
        temperature,
        (f"cu_fused3_full_n{n}",),
        (WaveSpec("fused", 0, "A", case),),
      )
      for variant, n in (("B", 1), ("C", 3))
    ),
  ]


def _dual(temperature: str) -> list[WorkloadRow]:
  cases = dual_contention_cases()
  return [
    WorkloadRow(
      "dual_contention",
      f"{variant}_{mode}",
      variant,
      temperature,
      (program,),
      tuple(WaveSpec(f"ctx{ctx}", ctx, "A", cases[ctx]) for ctx in pins),
    )
    for variant, program in (
      ("A", "matmul_kblock"),
      ("B", "cu_matmul_pure_n1"),
      ("pool_control", "cu_matmul_pure_n2"),
      ("C", "cu_matmul_pure_n3"),
    )
    for mode, pins in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1)))
  ]


def _rvv(temperature: str) -> list[WorkloadRow]:
  waves = []
  for ctx in range(2):
    ref = rvv_steady_4k_case(ctx)
    c = WorkloadCase(
      ref.name, ref.input_bytes, {"Y": ref.expected_output_bytes}, 0, ref.rvv_flags_delta, 0, 1
    )
    waves.append(WaveSpec(f"ctx{ctx}", ctx, "A", c))
  return [
    WorkloadRow("rvv_steady", f"C_{mode}", "C", temperature, ("rvv_fadd_4096",), tuple(waves[:n]))
    for mode, n in (("single", 1), ("dual", 2))
  ]


def workload_rows(suite: str, temperature: str) -> tuple[WorkloadRow, ...]:
  builders = {
    "dense_steady": _dense,
    "short_tail": _short,
    "fused": _fused,
    "dual_contention": _dual,
    "rvv_steady": _rvv,
  }
  if suite not in builders or temperature not in ("cold", "warm"):
    raise CaptureError("input_error", "unregistered workload or residency policy")
  return tuple(_primed(r) for r in builders[suite](temperature))
