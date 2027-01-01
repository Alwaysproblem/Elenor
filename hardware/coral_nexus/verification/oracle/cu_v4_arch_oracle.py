"""Independent pure-integer input builders and bitwise oracle for V4-25 architecture workloads.

Covers the four BLOCKER-1 architecture groups plus `pipe_controls` (which reuses the N=1/N=4
`triple_lmd` programs and inputs):
- `triple_lmd_n1..4` (`cu_v4_pipe3_s1/s2_*`: 3 or 6 independent 16x16x32 BF16 matmul blocks)
- `repair_p1_04_n1_dual_am_no_selector` (`cu_v4_pipe3_s1_n1`: 3 independent 16x16x32 blocks)
- `four_mac_n4_2plus2` (`cu_v4_mac_s2_n4`: shared-A dual-chain 16x16x128 matmul per context)
- `at01_v4_single_ctx_multi_vme` (`cu_v4_mac_s1/s2_n1..4`: 1 or 2 shared-A 16x16x128 chains)
- `pipe_controls` (`n1` & `n4`: same 3/6 independent 16x16x32 blocks as `triple_lmd_n1`/`n4`)

Design invariants:
- Strictly pure Python integers and `fractions.Fraction` ONLY (delegates arithmetic 100% to
  `cu_v4_oracle.py`; zero `float`, zero `struct.pack("<f", ...)`, zero numpy/scipy).
- Strict separation of concerns:
  * `build_*_flat_inputs(...)` generates ONLY raw input byte buffers (zero expected outputs or
    flags) and is safe for pre-capture registration and collector persistence.
  * `eval_*` evaluates expected output bytes and per-owner `(vme_flags, rvv_flags)` strictly from
    verified raw input bytes + explicit mathematical geometry, never reading `case_index.json`,
    `expected/`, or DUT outputs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_HALF,
  BF16_MAX,
  BF16_ONE,
  BF16_POS_ZERO,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  eval_rvv_narrow,
  eval_vme_matmul_fp32,
)

# Exact pure-integer BF16 bit constants (zero float literals).
_BF16_NEG_HALF = 0xBF00  # -0.5
_BF16_2M8 = 0x3B80  # 2^-8: 1.0 + 2^-8 exact in FP32, inexact RNE narrow to BF16 -> FLAG_NX
_BF16_2P127 = 0x7F00  # 2^127: 2^127 * 2^127 overflows FP32 -> FLAG_OF

_TRIPLE_LMD_INPUT_SPECS: dict[str, tuple[int, tuple[tuple[int, int, int, bool, bool], ...]]] = {
  # row_id -> (n_instances, ((ctx, blocks, ctx_seed, inject_of, inject_nx), ...))
  "triple_lmd_n1": (1, ((0, 3, 12, True, False),)),
  "triple_lmd_n2_1plus1": (2, ((0, 3, 13, True, False), (1, 3, 31, False, True))),
  "triple_lmd_n3_2plus1": (3, ((0, 6, 14, True, False), (1, 3, 32, False, True))),
  "triple_lmd_n4_2plus2": (4, ((0, 6, 15, True, False), (1, 6, 33, False, True))),
}

_AT01_INPUT_SPECS: dict[int, tuple[tuple[int, ...], int, bool, bool]] = {
  # n -> (k_chains, ctx_seed, inject_of, inject_nx)
  1: ((128,), 61, True, False),
  2: ((128,), 62, False, True),
  3: ((128, 128), 63, True, False),
  4: ((128, 128), 64, False, True),
}


# ---------------------------------------------------------------------------
# 1. Pre-Capture Pure-Integer Input Builders (ZERO oracle math)
# ---------------------------------------------------------------------------


def make_pipe3_block_ab(
  block_idx: int, *, ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> tuple[bytes, bytes]:
  """Pure-integer K-major 32x16 BF16 pair (1,024 B each) with pairwise-distinct asymmetric values."""
  a_lanes = [0] * (32 * 16)
  b_lanes = [0] * (32 * 16)
  for k in range(32):
    for rc in range(16):
      va = 2 if ((k * 3 + rc * 5 + block_idx * 7 + ctx_seed * 11) % 3 == 0) else -2
      vb = 4 if ((k * 5 + rc * 3 + block_idx * 13 + ctx_seed * 17) % 4 == 0) else -2
      if (k + rc + block_idx) % 5 == 0:
        va = 0
      a_lanes[k * 16 + rc] = bf16_from_int_quarter(va)
      b_lanes[k * 16 + rc] = bf16_from_int_quarter(vb)
  if inject_of:
    for k in range(32):
      a_lanes[k * 16] = BF16_POS_ZERO
      b_lanes[k * 16] = BF16_POS_ZERO
    a_lanes[0] = BF16_MAX
    b_lanes[0] = BF16_MAX
  if inject_nx:
    for k in range(32):
      a_lanes[k * 16 + 1] = BF16_POS_ZERO
      b_lanes[k * 16 + 1] = BF16_POS_ZERO
    a_lanes[1] = BF16_ONE
    b_lanes[1] = BF16_ONE
    a_lanes[16 + 1] = _BF16_2M8
    b_lanes[16 + 1] = BF16_ONE
  return bf16_pack(a_lanes), bf16_pack(b_lanes)


def build_pipe3_inputs(
  blocks: int, *, ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> dict[str, bytes]:
  """Build concatenated K-major `A` and `B` raw inputs for `blocks` independent 16x16x32 blocks."""
  if blocks < 1:
    raise ValueError(f"blocks must be >= 1, got {blocks}")
  a_parts: list[bytes] = []
  b_parts: list[bytes] = []
  for bi in range(blocks):
    ab, bb = make_pipe3_block_ab(
      bi, ctx_seed=ctx_seed, inject_of=(inject_of and bi == 0), inject_nx=(inject_nx and bi == 0)
    )
    a_parts.append(ab)
    b_parts.append(bb)
  return {"A": b"".join(a_parts), "B": b"".join(b_parts)}


def _make_lcg_k_major_matrix(k: int, n_cols: int, *, seed: int) -> list[int]:
  """Exact pure-integer {-0.5, 0.0, +0.5} K-major BF16 matrix via deterministic 32-bit LCG."""
  vals = (_BF16_NEG_HALF, BF16_POS_ZERO, BF16_HALF)
  out: list[int] = []
  x = (seed * 2654435761 + 17) & 0xFFFFFFFF
  for _ in range(k * n_cols):
    x = (1664525 * x + 1013904223) & 0xFFFFFFFF
    out.append(vals[(x >> 20) % 3])
  return out


def build_mac_inputs(
  *, k_chains: Sequence[int], ctx_seed: int, inject_of: bool = False, inject_nx: bool = False
) -> dict[str, bytes]:
  """Build shared-A (`max(k_chains) x 16`) + concatenated B (`sum(k_chains) x 16`) raw inputs."""
  if not k_chains or any(kv < 2 or (kv % 2) != 0 for kv in k_chains):
    raise ValueError(f"k_chains must be non-empty even integers >= 2, got {k_chains!r}")
  k_max = max(k_chains)
  a_u16 = _make_lcg_k_major_matrix(k_max, 16, seed=ctx_seed * 13 + 3)
  b_blocks = [
    _make_lcg_k_major_matrix(kv, 16, seed=ctx_seed * 31 + ci * 7 + 5)
    for ci, kv in enumerate(k_chains)
  ]

  if inject_of:
    a_u16[0] = _BF16_2P127
    b_blocks[0][0] = _BF16_2P127
    for kk in range(1, k_chains[0]):
      a_u16[kk * 16] = BF16_POS_ZERO
      b_blocks[0][kk * 16] = BF16_POS_ZERO
  elif inject_nx:
    for kk in range(k_chains[0]):
      a_u16[kk * 16] = BF16_POS_ZERO
      b_blocks[0][kk * 16] = BF16_POS_ZERO
    a_u16[0] = BF16_ONE
    b_blocks[0][0] = BF16_ONE
    a_u16[16] = _BF16_2M8
    b_blocks[0][16] = BF16_ONE

  b_all: list[int] = []
  for blk in b_blocks:
    b_all.extend(blk)
  return {"A": bf16_pack(a_u16), "B": bf16_pack(b_all)}


def build_triple_lmd_flat_inputs(row_id: str) -> dict[str, bytes]:
  """Authoritative pre-capture flat inputs (`A`, `B`, optional `ctx1_A`, `ctx1_B`) for `triple_lmd_*`."""
  spec = _TRIPLE_LMD_INPUT_SPECS.get(row_id)
  if spec is None:
    raise ValueError(f"unknown triple_lmd row_id: {row_id!r}")
  _n, ctx_specs = spec
  flat: dict[str, bytes] = {}
  for ctx, blocks, seed, inj_of, inj_nx in ctx_specs:
    inp = build_pipe3_inputs(blocks, ctx_seed=seed, inject_of=inj_of, inject_nx=inj_nx)
    pref = "" if ctx == 0 else f"ctx{ctx}_"
    flat[f"{pref}A"] = inp["A"]
    flat[f"{pref}B"] = inp["B"]
  return flat


def build_four_mac_flat_inputs() -> dict[str, bytes]:
  """Authoritative pre-capture flat inputs for `four_mac_n4_2plus2`."""
  inp0 = build_mac_inputs(k_chains=(128, 128), ctx_seed=31, inject_of=True)
  inp1 = build_mac_inputs(k_chains=(128, 128), ctx_seed=47, inject_nx=True)
  return {"A": inp0["A"], "B": inp0["B"], "ctx1_A": inp1["A"], "ctx1_B": inp1["B"]}


def build_repair_p1_04_flat_inputs() -> dict[str, bytes]:
  """Authoritative pre-capture flat inputs for `repair_p1_04_n1_dual_am_no_selector`."""
  return build_pipe3_inputs(3, ctx_seed=88, inject_of=True)


def build_at01_flat_inputs(n: int) -> dict[str, bytes]:
  """Authoritative pre-capture flat inputs for `at01_v4_single_ctx_multi_vme/n{1..4}`."""
  spec = _AT01_INPUT_SPECS.get(n)
  if spec is None:
    raise ValueError(f"unsupported AT-01 instance count n={n!r}")
  k_chains, seed, inj_of, inj_nx = spec
  return build_mac_inputs(k_chains=k_chains, ctx_seed=seed, inject_of=inj_of, inject_nx=inj_nx)


def build_pipe_control_flat_inputs(n: int) -> dict[str, bytes]:
  """Authoritative pre-capture flat inputs for `pipe_controls` (`n=1` or `n=4`, matching baselines)."""
  if n == 1:
    return build_triple_lmd_flat_inputs("triple_lmd_n1")
  if n == 4:
    return build_triple_lmd_flat_inputs("triple_lmd_n4_2plus2")
  raise ValueError(f"unsupported pipe_controls instance count n={n!r}")


def build_authoritative_arch_flat_inputs(row_id: str, sub_id: str | None = None) -> dict[str, bytes]:
  """Dispatch authoritative source input builder ONLY for certified historical r3 readonly fallback."""
  if row_id in _TRIPLE_LMD_INPUT_SPECS:
    return build_triple_lmd_flat_inputs(row_id)
  if row_id == "four_mac_n4_2plus2":
    return build_four_mac_flat_inputs()
  if row_id == "repair_p1_04_n1_dual_am_no_selector":
    return build_repair_p1_04_flat_inputs()
  if row_id == "at01_v4_single_ctx_multi_vme":
    if sub_id not in ("n1", "n2", "n3", "n4"):
      raise ValueError(f"unknown AT-01 target {sub_id!r}")
    return build_at01_flat_inputs(int(sub_id[1:]))
  if row_id == "pipe_controls":
    if sub_id not in ("n1", "n4"):
      raise ValueError(f"unknown pipe_controls group {sub_id!r}")
    return build_pipe_control_flat_inputs(int(sub_id[1:]))
  raise ValueError(f"no authoritative arch input builder for ({row_id!r}, {sub_id!r})")


# ---------------------------------------------------------------------------
# 2. Independent Pure-Integer Bitwise Oracle Evaluators (Zero Policy/Expected Trust)
# ---------------------------------------------------------------------------


def eval_independent_blocks_matmul_bf16(
  a_bytes: bytes,
  b_bytes: bytes,
  *,
  blocks: int,
  m: int = 16,
  n: int = 16,
  k: int = 32,
  tk_step: int = 2,
) -> CuExpected:
  """Pure-integer oracle for `blocks` independent K-major `[k, m] @ [k, n] -> [m, n]` BF16 blocks."""
  if blocks < 1 or not (1 <= m <= 16) or not (1 <= n <= 16) or k < 1:
    raise ValueError(f"invalid block matmul geometry: blocks={blocks} m={m} n={n} k={k}")
  if tk_step not in (1, 2) or (k % tk_step) != 0:
    raise ValueError(f"invalid tk_step={tk_step} for k={k}")
  a_stride = 2 * m
  b_stride = 2 * n
  a_blk_len = k * a_stride
  b_blk_len = k * b_stride
  if len(a_bytes) != blocks * a_blk_len:
    raise ValueError(f"A byte length {len(a_bytes)} != {blocks} * {a_blk_len}")
  if len(b_bytes) != blocks * b_blk_len:
    raise ValueError(f"B byte length {len(b_bytes)} != {blocks} * {b_blk_len}")

  ledger = OracleLedger()
  tk_sched = (tk_step,) * (k // tk_step)
  y_out = bytearray()
  for bi in range(blocks):
    a_blk = a_bytes[bi * a_blk_len : (bi + 1) * a_blk_len]
    b_blk = b_bytes[bi * b_blk_len : (bi + 1) * b_blk_len]
    acc = eval_vme_matmul_fp32(
      a_blk,
      b_blk,
      m=m,
      n=n,
      k=k,
      a_stride=a_stride,
      b_stride=b_stride,
      tk_schedule=tk_sched,
      ledger=ledger,
    )
    for r in range(m):
      y_out.extend(bf16_pack(eval_rvv_narrow(acc[r][:n], ledger)))
  return CuExpected(outputs={"Y": bytes(y_out)}, vme_flags=ledger.vme_flags, rvv_flags=ledger.rvv_flags)


def eval_shared_a_multi_chain_matmul_bf16(
  a_bytes: bytes,
  b_bytes: bytes,
  *,
  k_chains: Sequence[int],
  m: int = 16,
  n: int = 16,
  tk_step: int = 2,
) -> CuExpected:
  """Pure-integer oracle for shared-A (`max(k_chains)`) + concatenated per-chain B BF16 matmul."""
  if not k_chains or any(kv < 1 for kv in k_chains):
    raise ValueError(f"invalid k_chains: {k_chains!r}")
  if not (1 <= m <= 16) or not (1 <= n <= 16):
    raise ValueError(f"invalid tile shape m={m} n={n}")
  if tk_step not in (1, 2) or any((kv % tk_step) != 0 for kv in k_chains):
    raise ValueError(f"invalid tk_step={tk_step} for k_chains={k_chains!r}")
  a_stride = 2 * m
  b_stride = 2 * n
  k_max = max(k_chains)
  if len(a_bytes) != k_max * a_stride:
    raise ValueError(f"shared A byte length {len(a_bytes)} != {k_max * a_stride}")
  want_b_len = sum(k_chains) * b_stride
  if len(b_bytes) != want_b_len:
    raise ValueError(f"concatenated B byte length {len(b_bytes)} != {want_b_len}")

  ledger = OracleLedger()
  y_out = bytearray()
  b_off = 0
  for kv in k_chains:
    a_slice = a_bytes[: kv * a_stride]
    b_len = kv * b_stride
    b_slice = b_bytes[b_off : b_off + b_len]
    b_off += b_len
    acc = eval_vme_matmul_fp32(
      a_slice,
      b_slice,
      m=m,
      n=n,
      k=kv,
      a_stride=a_stride,
      b_stride=b_stride,
      tk_schedule=(tk_step,) * (kv // tk_step),
      ledger=ledger,
    )
    for r in range(m):
      y_out.extend(bf16_pack(eval_rvv_narrow(acc[r][:n], ledger)))
  return CuExpected(outputs={"Y": bytes(y_out)}, vme_flags=ledger.vme_flags, rvv_flags=ledger.rvv_flags)


def eval_arch_workload_oracle(
  oracle_kind: str,
  flat_inputs: Mapping[str, bytes],
  *,
  blocks_by_ctx: Mapping[int, int] | None = None,
  k_chains_by_ctx: Mapping[int, Sequence[int]] | None = None,
  m: int = 16,
  n: int = 16,
  k: int = 32,
  tk_step: int = 2,
) -> dict[int, CuExpected]:
  """Independently compute per-context expected `Y` bytes and `(vme_flags, rvv_flags)` from raw inputs."""
  out: dict[int, CuExpected] = {}
  if oracle_kind == "pipe3_independent_blocks":
    if not blocks_by_ctx:
      raise ValueError("pipe3_independent_blocks requires non-empty blocks_by_ctx")
    for ctx, blocks in sorted((int(c), int(b)) for c, b in blocks_by_ctx.items()):
      pref = "" if ctx == 0 else f"ctx{ctx}_"
      a_key, b_key = f"{pref}A", f"{pref}B"
      if a_key not in flat_inputs or b_key not in flat_inputs:
        raise ValueError(f"missing raw input(s) for ctx{ctx}: need {a_key}, {b_key}")
      out[ctx] = eval_independent_blocks_matmul_bf16(
        flat_inputs[a_key], flat_inputs[b_key], blocks=blocks, m=m, n=n, k=k, tk_step=tk_step
      )
    return out
  if oracle_kind == "shared_a_multi_chain":
    if not k_chains_by_ctx:
      raise ValueError("shared_a_multi_chain requires non-empty k_chains_by_ctx")
    for ctx, k_chains in sorted((int(c), tuple(int(x) for x in ks)) for c, ks in k_chains_by_ctx.items()):
      pref = "" if ctx == 0 else f"ctx{ctx}_"
      a_key, b_key = f"{pref}A", f"{pref}B"
      if a_key not in flat_inputs or b_key not in flat_inputs:
        raise ValueError(f"missing raw input(s) for ctx{ctx}: need {a_key}, {b_key}")
      out[ctx] = eval_shared_a_multi_chain_matmul_bf16(
        flat_inputs[a_key], flat_inputs[b_key], k_chains=k_chains, m=m, n=n, tk_step=tk_step
      )
    return out
  raise ValueError(f"unsupported arch oracle_kind: {oracle_kind!r}")
