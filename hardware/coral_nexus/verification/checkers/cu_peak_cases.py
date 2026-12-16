"""T043-P diagnostic roster rows and static acceptance of the sealed saturation programs.

Reference data comes from the original C047 bitwise oracle. The measured owner receives
ordinary finite samples; its peer receives exact two-sided integers whose VME and RVV ledgers
stay clear, so a swapped or merged owner reproduces neither output nor flags. Acceptance reads
only the sealed text, its policy and the Loader proof: no DUT clock, count report or candidate.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_peak_plan import (
  EXPERIMENTS,
  PARENTS,
  PROGRAMS,
  Experiment,
  Program,
)
from hardware.coral_nexus.verification.checkers.cu_peak_sources import program_policy
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
from hardware.coral_nexus.verification.checkers.cu_workloads_check import WorkloadCase, _ensure_oracle_path
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.package.cu_policy_contract import SCHEMA
from pipeline_validator.package.cu_progress import _form
from pipeline_validator.package.loader import _freeze

_VARIANTS = {1: "B", 2: "pool_control", 3: "C"}
_ROLES = ("probe", "peer")
_MAC = "vtfmm.alt.tvv"
_SELECT = "nexus.cu.chain.select"


@dataclass(frozen=True, slots=True)
class PeakRow(WorkloadRow):
  """A closed diagnostic row. Only the R5 BF16 modes leave the target's own executor."""

  provider_name: str = field(kw_only=True)

  @property
  def provider(self) -> str:
    return self.provider_name


def make_row(case: Experiment) -> WorkloadRow:
  """Cold peer-then-probe waves for one physical VME; instance 0 runs its probe alone on ctx0."""
  if case not in EXPERIMENTS:
    raise CaptureError("input_error", "not a closed T043-P experiment; candidates are not supported")
  p = case.program
  if case.instance == 0:
    waves: tuple[WaveSpec, ...] = (WaveSpec("probe", 0, "A", _case(p, "probe")),)
  else:
    peer = case.programs[0]
    waves = (
      WaveSpec("peer", 0, "A", _case(peer, "peer")),
      WaveSpec("probe", 1, "B" if case.instance == 2 else "A", _case(p, "probe")),
    )
    rival, owner = (w.case for w in waves)
    if rival.outputs["Y"] == owner.outputs["Y"] or any(
      rival.inputs[s] == owner.inputs[s] for s in ("A", "B")
    ):
      fail(f"{case.name}: the peer and the measured owner must keep different operands and Y")
  return PeakRow(
    "peak",
    case.name,
    _VARIANTS[p.n],
    "cold",
    tuple(q.name for q in case.programs),
    waves,
    provider_name=p.provider,
  )


def accumulators(program: Program, *, peer: bool) -> tuple[tuple[int, ...], ...]:
  """Per chain, the m x 16 FP32 words after the last K step and before any narrowing, row-major."""
  if type(peer) is not bool:
    raise CaptureError("input_error", "peer must select either the probe or the peer data")
  return tuple(block.acc for block in _blocks(program, _ROLES[peer]))


def _seed(program: Program, side: str) -> int:
  return int.from_bytes(
    hashlib.sha256(f"cn_cu_peak_probe/v1:{program.name}:{side}".encode()).digest()[:8], "little"
  )


def _integer(value: int) -> int:
  """BF16 bits of a nonzero integer below 256 in magnitude."""
  magnitude = abs(value)
  exponent = magnitude.bit_length() - 1
  return (
    (0x8000 if value < 0 else 0) | (127 + exponent) << 7 | (magnitude - (1 << exponent)) << (7 - exponent)
  )


def _exact(program: Program) -> tuple[list[int], list[int]]:
  """Two-sided integer operands: every cell of every block is an exact, nonzero BF16 integer."""
  a: list[int] = []
  b: list[int] = []
  for chain in range(program.chains):
    gain = chain + 1
    for step in range(program.k):
      a.extend(
        _integer((1 if 2 * r < program.m else -1) * (1 + gain * ((r >> step) & 1)))
        for r in range(program.m)
      )
      b.extend(
        _integer((1 if 2 * c < program.tn else -1) * (1 + gain * ((c >> (step + 1)) & 1)))
        for c in range(program.tn)
      )
  return a, b


@cache
def _inputs(program: Program, role: str) -> tuple[Sequence[int], Sequence[int]]:
  """Private operands of one role: LCG samples for the probe, exact integers for the peer."""
  _ensure_oracle_path()
  import vme_kernel_scenarios as vme

  if role == "probe":
    return (
      vme.generate_bf16_tensor(_seed(program, "A"), program.chains * program.k * program.m),
      vme.generate_bf16_tensor(_seed(program, "B"), program.chains * program.k * program.tn),
    )
  return _exact(program)


@dataclass(frozen=True, slots=True)
class _Block:
  acc: tuple[int, ...]  # m x TN FP32 words after the last K step, before narrowing
  c: bytes
  y: bytes
  vme_flags: int
  drain_flags: int
  rvv_flags: int


def _block(program: Program, a: Sequence[int], b: Sequence[int]) -> _Block:
  """One block: four ascending K steps from the zero seed, the RNE drain, then the planned post."""
  import bitwise_rvv_fp32 as rvv
  import bitwise_vme_matmul as matrix
  import vme_kernel_scenarios as vme
  from bitwise_scalar import FRM_RNE

  m, tk, tn = program.m, program.tk, work._TE
  acc = ((0,) * tn,) * tn
  vme_flags = 0
  for step in range(PARENTS):
    base = step * tk
    rows = [tuple(a[(base + j) * m + r] for j in range(tk)) if r < m else (0,) * tk for r in range(tn)]
    cols = [tuple(b[(base + j) * tn + c] for j in range(tk)) for c in range(tn)]
    result = matrix.vtfmm_tile(acc, rows, cols, tm=m, tn=tn, tk=tk, frm=FRM_RNE)
    acc = result.tile
    vme_flags |= result.fflags_delta
  words = tuple(v for row in acc[:m] for v in row)
  drain = rvv.vfncvtbf16_f_f_w(words, frm=FRM_RNE)
  c = vme.bf16_bytes(drain.lanes)
  y, rvv_flags = c, drain.fflags_delta
  if not program.r5 and program.n >= 2:
    maximum = rvv.vfmax_vv([v << 16 for v in drain.lanes], [0] * (m * tn))
    out = rvv.vfncvtbf16_f_f_w(maximum.lanes, frm=FRM_RNE)
    y = vme.bf16_bytes(out.lanes)
    rvv_flags |= maximum.fflags_delta | out.fflags_delta
  return _Block(words, c, y, vme_flags, drain.fflags_delta, rvv_flags)


@cache
def _blocks(program: Program, role: str) -> tuple[_Block, ...]:
  """The only matrix multiply for one closed program and role; every case and view shares it."""
  if role not in _ROLES or program not in PROGRAMS:
    raise CaptureError("input_error", "not a closed T043-P program or role")
  a, b = _inputs(program, role)
  m, tn, k = program.m, program.tn, program.k
  if any({v >> 15 for v in side} != {0, 1} for side in (a, b)):
    fail(f"{program.name} {role}: both operands must carry positive and negative samples")
  relu = not program.r5 and program.n >= 2
  blocks = tuple(
    _block(program, a[c * k * m : (c + 1) * k * m], b[c * k * tn : (c + 1) * k * tn])
    for c in range(program.chains)
  )
  for index, block in enumerate(blocks):
    values = struct.unpack(f"<{m * tn}H", block.c)
    if {v >> 15 for v in values} != {0, 1} or any(v & 0x7FFF >= 0x7F80 for v in values):
      fail(f"{program.name} {role} block {index}: pre-processing C must be finite and two-sided")
    if relu:
      outputs = struct.unpack(f"<{m * tn}H", block.y)
      if any(v >> 15 for v in outputs) or 0 not in outputs:
        fail(f"{program.name} {role} block {index}: ReLU must keep positives and clear negatives")
  clear = not any(block.vme_flags | block.rvv_flags for block in blocks)
  if (role == "peer") != clear:
    fail(f"{program.name} {role}: the peer must keep clear ledgers and the probe must not")
  return blocks


@cache
def _case(program: Program, role: str) -> WorkloadCase:
  """One closed program in one role: private inputs, outputs, ledgers and work from _blocks."""
  blocks = _blocks(program, role)
  a, b = _inputs(program, role)
  import vme_kernel_scenarios as vme

  vme_flags = rvv_flags = 0
  for block in blocks:
    vme_flags |= block.vme_flags
    rvv_flags |= block.rvv_flags
  return WorkloadCase(
    name=f"{program.name}_{role}",
    inputs={"A": vme.bf16_bytes(a), "B": vme.bf16_bytes(b)},
    outputs={"Y": b"".join(block.y for block in blocks)},
    vme_flags=vme_flags,
    rvv_flags=rvv_flags,
    useful_macs=program.chains * program.m * program.tn * program.k,
    blocks=program.chains,
    per_block_c=tuple(block.c for block in blocks),
    per_block_y=tuple(block.y for block in blocks),
    per_block_vme_flags=tuple(block.vme_flags for block in blocks),
    per_block_rvv_flags=tuple(block.rvv_flags for block in blocks),
    per_block_drain_rvv_flags=tuple(block.drain_flags for block in blocks),
  )


def _burst(p: Program, words: tuple[int, ...], audit: dict) -> None:
  """Check calibration restrictions on top of W5's verified instruction and memory proof.

  Correct workloads may share registers, interleave loads or repeat K. None is a calibration.
  """
  multi = p.n > 1
  forms = [_form(w, multi) for w in words]
  macs = [i for i, op in enumerate(forms) if op == _MAC]
  if len(macs) != PARENTS * p.chains:
    fail("wrong number of static calibration MACs")
  loops = audit["loops"]
  if loops and (multi or p.r5 or len(loops) != 1 or loops[0]["header_offset"] <= 4 * macs[-1]):
    fail("only the legacy N1 postpass may loop")
  counts = audit["effective_forms"]
  if (
    counts[_MAC] != len(macs)
    or counts["vtzero"] != p.chains
    or counts["vtmv.v.t"] != p.chains * p.m
    or max(i for i, f in enumerate(forms) if f == "vtzero") >= macs[0]
    or forms.index("vtmv.v.t") <= macs[-1]
    or any(r["tn"] != p.tn for r in audit.get("matrix_parents", ()))
  ):
    fail("expected a zero seed, full-TN MACs and complete drain on every chain")
  post = 0 if p.r5 else p.chains * p.m * p.tn // 8
  if (
    counts.get("vfadd.vv", 0) != (0 if multi else post)
    or counts.get("vfmax.vv", 0) != (post if multi else 0)
    or counts.get("vzext.vf2", 0) != (post if multi else 0)
    or audit["c_y_witness"] != {"matrix_drain_stores": p.chains * p.m, "final_output_stores": post}
  ):
    fail("wrong direct, identity or ReLU calibration postpass")
  spans = {s["pc"] // 4: s for s in audit["memory_spans"]}
  stride = 2 if multi else 1
  start = 0
  for chain in range(p.chains):
    burst = macs[chain * PARENTS : (chain + 1) * PARENTS]
    expected: dict[int, tuple[int, int]] = {}
    first: set[int] = set()
    for step, pc in enumerate(burst):
      if pc != burst[0] + stride * step or (
        multi and (forms[pc - 1] != _SELECT or (words[pc - 1] >> 15) & 31 != p.chains + chain)
      ):
        fail("MAC group is not consecutive or selects a different chain")
      for shift, base, extent in ((20, 0, p.m), (15, 1024, p.tn)):
        # rvv_backend_decode_unit_ari.sv: check_vme_vs{1,2}_align at EEW16
        # also applies to TK1, where base+4 is not a consumed input.
        source = (words[pc] >> shift) & 31
        if source & 0b101:
          fail("invalid EEW16 VME source base")
        for k in range(p.tk):
          reg = source + 4 * k
          if reg in expected:
            fail("aliased or invalid LMUL2 calibration operands")
          row = chain * p.k + step * p.tk + k
          offset = base + row * 2 * extent
          expected[reg] = offset, offset + 2 * extent
          if not step:
            first.add(reg)
    last = None
    for pc in range(start, burst[0]):
      if forms[pc] != "vle16.v":
        continue
      last = words[pc] >> 7 & 31
      span = spans[pc]
      if span["count"] != 1 or expected.pop(last, None) != (span["min"], span["end"]):
        fail("operand is not its unique K-major input row")
    if expected or last not in first:
      fail("missing preloads or first MAC does not consume the last load")
    start = burst[-1] + 1


def check_programs(case: Experiment, item: PreparedRow) -> None:
  """Apply diagnostic restrictions to the actual Loader-verified programs before P0."""
  programs = dict(zip("AB"[: len(case.programs)], case.programs, strict=True))
  if item.images.keys() != programs.keys() or item.row != make_row(case):
    raise CaptureError("input_error", "wrong peak release slots or schedule")
  for (_, _, role), wave in zip(collect_dispatches(item.entry), item.row.waves, strict=True):
    if role.tile_program.name != programs[wave.slot].name or role.context_id != wave.ctx:
      raise CaptureError("input_error", "wrong calibration dispatch or Context")
  for slot, p in programs.items():
    image = item.images[slot]
    (kernel,) = image.view["binding_manifest"]["kernels"]
    linked, policy = kernel["linked_slot"], kernel["setup_policy"]
    text = image.text
    if linked["slot"] != slot or not 0 < len(text) <= 4096 or len(text) % 4:
      raise CaptureError("input_error", "wrong linked calibration text")
    expected = program_policy(p)
    expected.setdefault("schema", SCHEMA)
    # W5 certified linked PC ranges and progress. Compare the original
    # policy rows against the loaded image, not just a kernel name.
    for key, rows in expected.items():
      actual = policy[key]
      if key in ("operations", "views"):
        actual = tuple({k: v for k, v in row.items() if k not in ("pc_begin", "pc_end")} for row in actual)
      if actual != _freeze(rows):
        raise CaptureError("input_error", f"{slot}: {key} differs from the calibration program")
    _burst(p, struct.unpack(f"<{len(text) // 4}I", text), item.progress[slot])
