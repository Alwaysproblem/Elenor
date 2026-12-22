"""V4-18: Standard logical <-> physical BF16 layout adapter for cn_cu_setup_policy/v4 workloads.

Implements Plan §5.1:
- User-facing inputs and outputs are contiguous row-major BF16.
- Adapter packs before execution and unpacks after real DUT output, saving logical and physical
  bytes + SHA-256, logical/physical shapes, strides, dtype, mapping version, explicit per-segment
  mapping descriptors, processed/copied bytes, zero-copy identity flag, and host time (explicitly
  marked `counts_toward_dut_cycles = False` and never converted to DUT cycles).
- Supports zero-copy `identity`, `a_k_major` (`A_pack[k, m] = A[m, k]`), `b_col_blocks_k_major`
  (`B_pack[b*K + k, n] = B[k, 16*b + n]`, `W_pack[b*32 + k, n] = W[k, 16*b + n]`), and
  `row_blocks_16x16` (`D_pack[b*16 + m, n] = D[m, 16*b + n]`, `Y[m, 16*b + n] = Y_pack[b*16 + m, n]`)
  with general `m_eff`/`n_eff` and explicit `m_mask` / per-block `n_masks` tail-mask support.
- Provides full 4-way + segmented DAG layout consistency verification across MLIR, binding, Frame,
  MOVE, and `setup_policy.{values,chains,chain_inputs,outputs}` (rejecting swapped halves, wrong
  axis, wrong stride, declaration mismatches, and tail-mask mismatches even when total byte counts
  are identical).
"""

from __future__ import annotations

import hashlib
import struct
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

ADAPTER_MAPPING_VERSION = "cn_cu_v4_layout_adapter/v1"
TILE_DIM = 16
BF16_BYTES = 2
TILE_ROW_STRIDE_BYTES = TILE_DIM * BF16_BYTES  # 32 B
TILE_BYTES = TILE_DIM * TILE_ROW_STRIDE_BYTES  # 512 B


class AdapterLayoutError(ValueError):
  """Coded layout-adapter or 4-way declaration consistency refusal."""

  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class LayoutSegment:
  """One physical tile/segment in a segmented logical <-> physical mapping."""

  segment_index: int
  block_index: int
  logical_origin: tuple[int, ...]
  physical_byte_offset: int
  byte_length: int
  rows: int
  cols: int
  physical_row_stride_bytes: int
  axis_order: str
  active_mask: tuple[int, int] | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "segment_index": self.segment_index,
      "block_index": self.block_index,
      "logical_origin": list(self.logical_origin),
      "physical_byte_offset": self.physical_byte_offset,
      "byte_length": self.byte_length,
      "rows": self.rows,
      "cols": self.cols,
      "physical_row_stride_bytes": self.physical_row_stride_bytes,
      "axis_order": self.axis_order,
      "active_mask": list(self.active_mask) if self.active_mask is not None else None,
    }


@dataclass(frozen=True)
class AdapterArtifact:
  """Complete auditable record of one logical <-> physical pack or unpack operation."""

  tensor_name: str
  direction: Literal["pack", "unpack"]
  transform: str
  mapping_version: str
  dtype: str
  logical_shape: tuple[int, ...]
  physical_shape: tuple[int, ...]
  logical_row_stride_bytes: int
  physical_row_stride_bytes: int
  block_shape: tuple[int, int] | None
  num_blocks: int
  m_mask: int | None
  n_masks: tuple[int, ...] | None
  segments: tuple[LayoutSegment, ...]
  logical_bytes: bytes
  physical_bytes: bytes
  logical_sha256: str
  physical_sha256: str
  processed_bytes: int
  copied_bytes: int
  zero_copy: bool
  host_time_ns: int
  counts_toward_dut_cycles: bool = False

  def to_metadata_dict(self) -> dict[str, Any]:
    return {
      "tensor_name": self.tensor_name,
      "direction": self.direction,
      "transform": self.transform,
      "mapping_version": self.mapping_version,
      "dtype": self.dtype,
      "logical_shape": list(self.logical_shape),
      "physical_shape": list(self.physical_shape),
      "logical_row_stride_bytes": self.logical_row_stride_bytes,
      "physical_row_stride_bytes": self.physical_row_stride_bytes,
      "block_shape": list(self.block_shape) if self.block_shape is not None else None,
      "num_blocks": self.num_blocks,
      "m_mask": self.m_mask,
      "n_masks": list(self.n_masks) if self.n_masks is not None else None,
      "segments": [s.to_dict() for s in self.segments],
      "logical_byte_length": len(self.logical_bytes),
      "physical_byte_length": len(self.physical_bytes),
      "logical_sha256": self.logical_sha256,
      "physical_sha256": self.physical_sha256,
      "processed_bytes": self.processed_bytes,
      "copied_bytes": self.copied_bytes,
      "zero_copy": self.zero_copy,
      "host_time_ns": self.host_time_ns,
      "counts_toward_dut_cycles": self.counts_toward_dut_cycles,
    }


@dataclass(frozen=True)
class SegmentExpectation:
  """Expected physical segment declaration inside setup_policy.{values,outputs}."""

  block_index: int
  l2_offset: int
  byte_length: int
  shape: tuple[int, ...]
  layout: str
  physical_row_stride_bytes: int
  chain_index: int | None = None
  chain_side: Literal["a", "b", "out"] | None = None
  shared_chains: tuple[int, ...] = ()


@dataclass(frozen=True)
class TensorLayoutContract:
  """Authoritative adapter layout contract for one binding, checked across MLIR/binding/Frame/MOVE/DAG."""

  external_name: str
  handle: str
  permission: Literal["r", "w"]
  transform: str
  logical_shape: tuple[int, ...]
  physical_shape: tuple[int, ...]
  frame_offset: int
  dtype: str = "bf16"
  m_mask: int | None = None
  n_masks: tuple[int, ...] | None = None
  segments: tuple[SegmentExpectation, ...] = ()

  @property
  def physical_byte_length(self) -> int:
    prod = 1
    for d in self.physical_shape:
      prod *= d
    return prod * BF16_BYTES


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _check_u16(val: int, label: str) -> int:
  if type(val) is not int or not (0 <= val <= 0xFFFF):
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{label}: expected uint16, got {val!r}")
  return val


def _validate_mask_16(mask: int | None, eff_dim: int, label: str) -> tuple[int, tuple[int, ...]]:
  if not (1 <= eff_dim <= TILE_DIM):
    raise AdapterLayoutError("ADAPTER_TAIL_MASK_MISMATCH", f"{label}: effective dim {eff_dim} not in 1..16")
  if mask is None:
    resolved = (1 << eff_dim) - 1
  else:
    if type(mask) is not int or not (0 < mask <= 0xFFFF):
      raise AdapterLayoutError(
        "ADAPTER_TAIL_MASK_MISMATCH", f"{label}: mask {mask!r} must be nonzero uint16"
      )
    resolved = mask
  active = tuple(i for i in range(TILE_DIM) if (resolved >> i) & 1)
  if len(active) != eff_dim:
    raise AdapterLayoutError(
      "ADAPTER_TAIL_MASK_MISMATCH",
      f"{label}: mask 0x{resolved:04x} has {len(active)} active bits != effective dim {eff_dim}",
    )
  return resolved, active


def _validate_block_n_masks(
  n_masks: Sequence[int] | None, n_eff: int, num_blocks: int, label: str
) -> tuple[tuple[int, ...], tuple[tuple[int, ...], ...]]:
  if num_blocks < 1:
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{label}: num_blocks must be >= 1")
  if not (1 <= n_eff <= TILE_DIM * num_blocks):
    raise AdapterLayoutError(
      "ADAPTER_TAIL_MASK_MISMATCH", f"{label}: n_eff={n_eff} outside 1..{TILE_DIM * num_blocks}"
    )
  if n_masks is None:
    resolved_list: list[int] = []
    cols_list: list[tuple[int, ...]] = []
    rem = n_eff
    for _b in range(num_blocks):
      cnt = min(TILE_DIM, rem)
      if cnt <= 0:
        raise AdapterLayoutError(
          "ADAPTER_TAIL_MASK_MISMATCH",
          f"{label}: num_blocks={num_blocks} leaves empty trailing block for n_eff={n_eff}",
        )
      resolved_list.append((1 << cnt) - 1)
      cols_list.append(tuple(range(cnt)))
      rem -= cnt
    return tuple(resolved_list), tuple(cols_list)

  if len(n_masks) != num_blocks:
    raise AdapterLayoutError(
      "ADAPTER_TAIL_MASK_MISMATCH", f"{label}: len(n_masks)={len(n_masks)} != num_blocks={num_blocks}"
    )
  resolved_list = []
  cols_list = []
  total = 0
  for b, raw in enumerate(n_masks):
    if type(raw) is not int or not (0 < raw <= 0xFFFF):
      raise AdapterLayoutError(
        "ADAPTER_TAIL_MASK_MISMATCH", f"{label}[{b}]: mask {raw!r} must be nonzero uint16"
      )
    cols = tuple(j for j in range(TILE_DIM) if (raw >> j) & 1)
    resolved_list.append(raw)
    cols_list.append(cols)
    total += len(cols)
  if total != n_eff:
    raise AdapterLayoutError(
      "ADAPTER_TAIL_MASK_MISMATCH",
      f"{label}: total active columns across n_masks ({total}) != n_eff ({n_eff})",
    )
  return tuple(resolved_list), tuple(cols_list)


def _check_bf16_bytes(data: bytes, expected_elems: int, label: str) -> None:
  if not isinstance(data, bytes):
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{label}: expected bytes, got {type(data).__name__}")
  if len(data) != expected_elems * BF16_BYTES:
    raise AdapterLayoutError(
      "ADAPTER_INVALID_INPUT", f"{label}: byte length {len(data)} != expected {expected_elems * BF16_BYTES}"
    )


def pack_identity(
  logical_bytes: bytes, *, shape: tuple[int, ...], tensor_name: str = "X"
) -> AdapterArtifact:
  """Zero-copy identity view when logical and physical layouts are identical (Plan §5.1)."""
  if not shape or any(type(d) is not int or d < 1 for d in shape):
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{tensor_name}: invalid shape {shape!r}")
  elems = 1
  for d in shape:
    elems *= d
  _check_bf16_bytes(logical_bytes, elems, tensor_name)
  t0 = time.perf_counter_ns()
  # Zero-copy: preserve exact bytes object identity without allocating a duplicate payload.
  physical_bytes = logical_bytes
  dt = time.perf_counter_ns() - t0
  digest = _sha256(logical_bytes)
  row_stride = shape[-1] * BF16_BYTES
  rows = 1 if len(shape) == 1 else shape[0]
  cols = shape[-1]
  seg = LayoutSegment(
    segment_index=0,
    block_index=0,
    logical_origin=(0,) * len(shape),
    physical_byte_offset=0,
    byte_length=len(logical_bytes),
    rows=rows,
    cols=cols,
    physical_row_stride_bytes=row_stride,
    axis_order="vector_1d" if len(shape) == 1 else "contiguous_row_major",
    active_mask=None,
  )
  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="pack",
    transform="identity",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=shape,
    physical_shape=shape,
    logical_row_stride_bytes=row_stride,
    physical_row_stride_bytes=row_stride,
    block_shape=None,
    num_blocks=1,
    m_mask=None,
    n_masks=None,
    segments=(seg,),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=digest,
    physical_sha256=digest,
    processed_bytes=len(logical_bytes),
    copied_bytes=0,
    zero_copy=physical_bytes is logical_bytes,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def unpack_identity(
  physical_bytes: bytes, *, shape: tuple[int, ...], tensor_name: str = "Y"
) -> AdapterArtifact:
  """Zero-copy identity unpack returning the exact input bytes object."""
  art = pack_identity(physical_bytes, shape=shape, tensor_name=tensor_name)
  return AdapterArtifact(
    tensor_name=art.tensor_name,
    direction="unpack",
    transform=art.transform,
    mapping_version=art.mapping_version,
    dtype=art.dtype,
    logical_shape=art.logical_shape,
    physical_shape=art.physical_shape,
    logical_row_stride_bytes=art.logical_row_stride_bytes,
    physical_row_stride_bytes=art.physical_row_stride_bytes,
    block_shape=art.block_shape,
    num_blocks=art.num_blocks,
    m_mask=art.m_mask,
    n_masks=art.n_masks,
    segments=art.segments,
    logical_bytes=physical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=art.logical_sha256,
    physical_sha256=art.physical_sha256,
    processed_bytes=art.processed_bytes,
    copied_bytes=0,
    zero_copy=True,
    host_time_ns=art.host_time_ns,
    counts_toward_dut_cycles=False,
  )


def pack_a(
  logical_bytes: bytes,
  *,
  m: int,
  k: int,
  m_mask: int | None = None,
  pad_value: int = 0x0000,
  tensor_name: str = "A",
) -> AdapterArtifact:
  """Pack logical row-major `A[m, k]` into physical K-major `A_pack[k, 16]` (`A_pack[k, m] = A[m, k]`)."""
  if k < 1:
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{tensor_name}: k must be >= 1, got {k}")
  pad_u16 = _check_u16(pad_value, f"{tensor_name}.pad_value")
  resolved_m_mask, active_rows = _validate_mask_16(m_mask, m, f"{tensor_name}.m_mask")
  _check_bf16_bytes(logical_bytes, m * k, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{m * k}H", logical_bytes)
  dst = [pad_u16] * (k * TILE_DIM)
  for r_log, r_phys in enumerate(active_rows):
    row_base = r_log * k
    for kk in range(k):
      dst[kk * TILE_DIM + r_phys] = src[row_base + kk]
  physical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  seg = LayoutSegment(
    segment_index=0,
    block_index=0,
    logical_origin=(0, 0),
    physical_byte_offset=0,
    byte_length=len(physical_bytes),
    rows=k,
    cols=TILE_DIM,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    axis_order="k_major",
    active_mask=(resolved_m_mask, 0xFFFF),
  )
  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="pack",
    transform="a_k_major",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(m, k),
    physical_shape=(k, TILE_DIM),
    logical_row_stride_bytes=k * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(k, TILE_DIM),
    num_blocks=1,
    m_mask=resolved_m_mask,
    n_masks=None,
    segments=(seg,),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(logical_bytes),
    copied_bytes=len(physical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def unpack_a(
  physical_bytes: bytes, *, m: int, k: int, m_mask: int | None = None, tensor_name: str = "A"
) -> AdapterArtifact:
  """Unpack physical K-major `A_pack[k, 16]` back to logical row-major `A[m, k]`, isolating tail lanes."""
  if k < 1:
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{tensor_name}: k must be >= 1, got {k}")
  resolved_m_mask, active_rows = _validate_mask_16(m_mask, m, f"{tensor_name}.m_mask")
  _check_bf16_bytes(physical_bytes, k * TILE_DIM, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{k * TILE_DIM}H", physical_bytes)
  dst = [0] * (m * k)
  for r_log, r_phys in enumerate(active_rows):
    row_base = r_log * k
    for kk in range(k):
      dst[row_base + kk] = src[kk * TILE_DIM + r_phys]
  logical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  seg = LayoutSegment(
    segment_index=0,
    block_index=0,
    logical_origin=(0, 0),
    physical_byte_offset=0,
    byte_length=len(physical_bytes),
    rows=k,
    cols=TILE_DIM,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    axis_order="k_major",
    active_mask=(resolved_m_mask, 0xFFFF),
  )
  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="unpack",
    transform="a_k_major",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(m, k),
    physical_shape=(k, TILE_DIM),
    logical_row_stride_bytes=k * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(k, TILE_DIM),
    num_blocks=1,
    m_mask=resolved_m_mask,
    n_masks=None,
    segments=(seg,),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(physical_bytes),
    copied_bytes=len(logical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def pack_b(
  logical_bytes: bytes,
  *,
  k: int,
  n: int,
  num_blocks: int | None = None,
  n_masks: Sequence[int] | None = None,
  pad_value: int = 0x0000,
  tensor_name: str = "B",
) -> AdapterArtifact:
  """Pack logical `B[k, n]` into physical `B_pack[num_blocks*k, 16]` (`B_pack[b*K+k, n]=B[k, 16*b+n]`)."""
  if k < 1:
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{tensor_name}: k must be >= 1, got {k}")
  pad_u16 = _check_u16(pad_value, f"{tensor_name}.pad_value")
  blocks = (n + TILE_DIM - 1) // TILE_DIM if num_blocks is None else num_blocks
  resolved_masks, block_cols = _validate_block_n_masks(n_masks, n, blocks, f"{tensor_name}.n_masks")
  _check_bf16_bytes(logical_bytes, k * n, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{k * n}H", logical_bytes)
  dst = [pad_u16] * (blocks * k * TILE_DIM)
  col_base = 0
  segments: list[LayoutSegment] = []
  block_bytes = k * TILE_ROW_STRIDE_BYTES
  for b in range(blocks):
    cols = block_cols[b]
    b_row_base = b * k
    for kk in range(k):
      src_row = kk * n + col_base
      dst_row = (b_row_base + kk) * TILE_DIM
      for c_off, c_phys in enumerate(cols):
        dst[dst_row + c_phys] = src[src_row + c_off]
    segments.append(
      LayoutSegment(
        segment_index=b,
        block_index=b,
        logical_origin=(0, col_base),
        physical_byte_offset=b * block_bytes,
        byte_length=block_bytes,
        rows=k,
        cols=TILE_DIM,
        physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
        axis_order="k_major",
        active_mask=(0xFFFF, resolved_masks[b]),
      )
    )
    col_base += len(cols)
  physical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="pack",
    transform="b_col_blocks_k_major",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(k, n),
    physical_shape=(blocks * k, TILE_DIM),
    logical_row_stride_bytes=n * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(k, TILE_DIM),
    num_blocks=blocks,
    m_mask=None,
    n_masks=resolved_masks,
    segments=tuple(segments),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(logical_bytes),
    copied_bytes=len(physical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def unpack_b(
  physical_bytes: bytes,
  *,
  k: int,
  n: int,
  num_blocks: int | None = None,
  n_masks: Sequence[int] | None = None,
  tensor_name: str = "B",
) -> AdapterArtifact:
  """Unpack physical `B_pack[num_blocks*k, 16]` back to logical `B[k, n]`, isolating tail lanes."""
  if k < 1:
    raise AdapterLayoutError("ADAPTER_INVALID_INPUT", f"{tensor_name}: k must be >= 1, got {k}")
  blocks = (n + TILE_DIM - 1) // TILE_DIM if num_blocks is None else num_blocks
  resolved_masks, block_cols = _validate_block_n_masks(n_masks, n, blocks, f"{tensor_name}.n_masks")
  _check_bf16_bytes(physical_bytes, blocks * k * TILE_DIM, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{blocks * k * TILE_DIM}H", physical_bytes)
  dst = [0] * (k * n)
  col_base = 0
  segments: list[LayoutSegment] = []
  block_bytes = k * TILE_ROW_STRIDE_BYTES
  for b in range(blocks):
    cols = block_cols[b]
    b_row_base = b * k
    for kk in range(k):
      dst_row = kk * n + col_base
      src_row = (b_row_base + kk) * TILE_DIM
      for c_off, c_phys in enumerate(cols):
        dst[dst_row + c_off] = src[src_row + c_phys]
    segments.append(
      LayoutSegment(
        segment_index=b,
        block_index=b,
        logical_origin=(0, col_base),
        physical_byte_offset=b * block_bytes,
        byte_length=block_bytes,
        rows=k,
        cols=TILE_DIM,
        physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
        axis_order="k_major",
        active_mask=(0xFFFF, resolved_masks[b]),
      )
    )
    col_base += len(cols)
  logical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="unpack",
    transform="b_col_blocks_k_major",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(k, n),
    physical_shape=(blocks * k, TILE_DIM),
    logical_row_stride_bytes=n * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(k, TILE_DIM),
    num_blocks=blocks,
    m_mask=None,
    n_masks=resolved_masks,
    segments=tuple(segments),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(physical_bytes),
    copied_bytes=len(logical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def pack_w(
  logical_bytes: bytes,
  *,
  k: int = 32,
  n: int = 32,
  num_blocks: int | None = None,
  n_masks: Sequence[int] | None = None,
  pad_value: int = 0x0000,
  tensor_name: str = "W",
) -> AdapterArtifact:
  """Pack second-stage weights `W[k, n]` (`W_pack[b*k + kk, nn] = W[kk, 16*b + nn]`)."""
  return pack_b(
    logical_bytes,
    k=k,
    n=n,
    num_blocks=num_blocks,
    n_masks=n_masks,
    pad_value=pad_value,
    tensor_name=tensor_name,
  )


def unpack_w(
  physical_bytes: bytes,
  *,
  k: int = 32,
  n: int = 32,
  num_blocks: int | None = None,
  n_masks: Sequence[int] | None = None,
  tensor_name: str = "W",
) -> AdapterArtifact:
  """Unpack second-stage weights `W_pack[num_blocks*k, 16]` -> `W[k, n]`."""
  return unpack_b(physical_bytes, k=k, n=n, num_blocks=num_blocks, n_masks=n_masks, tensor_name=tensor_name)


def pack_row_blocks_16x16(
  logical_bytes: bytes,
  *,
  m: int,
  n: int,
  num_blocks: int | None = None,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  pad_value: int = 0x0000,
  tensor_name: str = "D",
) -> AdapterArtifact:
  """Pack logical row-major `[m, n]` into `[num_blocks*16, 16]` (`M_pack[b*16+r, c] = M[r, 16*b+c]`)."""
  pad_u16 = _check_u16(pad_value, f"{tensor_name}.pad_value")
  resolved_m_mask, active_rows = _validate_mask_16(m_mask, m, f"{tensor_name}.m_mask")
  blocks = (n + TILE_DIM - 1) // TILE_DIM if num_blocks is None else num_blocks
  resolved_n_masks, block_cols = _validate_block_n_masks(n_masks, n, blocks, f"{tensor_name}.n_masks")
  _check_bf16_bytes(logical_bytes, m * n, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{m * n}H", logical_bytes)
  dst = [pad_u16] * (blocks * TILE_DIM * TILE_DIM)
  col_base = 0
  segments: list[LayoutSegment] = []
  for b in range(blocks):
    cols = block_cols[b]
    b_row_base = b * TILE_DIM
    for r_log, r_phys in enumerate(active_rows):
      src_row = r_log * n + col_base
      dst_row = (b_row_base + r_phys) * TILE_DIM
      for c_off, c_phys in enumerate(cols):
        dst[dst_row + c_phys] = src[src_row + c_off]
    segments.append(
      LayoutSegment(
        segment_index=b,
        block_index=b,
        logical_origin=(0, col_base),
        physical_byte_offset=b * TILE_BYTES,
        byte_length=TILE_BYTES,
        rows=TILE_DIM,
        cols=TILE_DIM,
        physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
        axis_order="contiguous_row_major",
        active_mask=(resolved_m_mask, resolved_n_masks[b]),
      )
    )
    col_base += len(cols)
  physical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="pack",
    transform="row_blocks_16x16",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(m, n),
    physical_shape=(blocks * TILE_DIM, TILE_DIM),
    logical_row_stride_bytes=n * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(TILE_DIM, TILE_DIM),
    num_blocks=blocks,
    m_mask=resolved_m_mask,
    n_masks=resolved_n_masks,
    segments=tuple(segments),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(logical_bytes),
    copied_bytes=len(physical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


def unpack_row_blocks_16x16(
  physical_bytes: bytes,
  *,
  m: int,
  n: int,
  num_blocks: int | None = None,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  tensor_name: str = "Y",
) -> AdapterArtifact:
  """Unpack physical `[num_blocks*16, 16]` to logical row-major `[m, n]`, isolating inactive tail lanes."""
  resolved_m_mask, active_rows = _validate_mask_16(m_mask, m, f"{tensor_name}.m_mask")
  blocks = (n + TILE_DIM - 1) // TILE_DIM if num_blocks is None else num_blocks
  resolved_n_masks, block_cols = _validate_block_n_masks(n_masks, n, blocks, f"{tensor_name}.n_masks")
  _check_bf16_bytes(physical_bytes, blocks * TILE_DIM * TILE_DIM, tensor_name)

  t0 = time.perf_counter_ns()
  src = struct.unpack(f"<{blocks * TILE_DIM * TILE_DIM}H", physical_bytes)
  dst = [0] * (m * n)
  col_base = 0
  segments: list[LayoutSegment] = []
  for b in range(blocks):
    cols = block_cols[b]
    b_row_base = b * TILE_DIM
    for r_log, r_phys in enumerate(active_rows):
      dst_row = r_log * n + col_base
      src_row = (b_row_base + r_phys) * TILE_DIM
      for c_off, c_phys in enumerate(cols):
        dst[dst_row + c_off] = src[src_row + c_phys]
    segments.append(
      LayoutSegment(
        segment_index=b,
        block_index=b,
        logical_origin=(0, col_base),
        physical_byte_offset=b * TILE_BYTES,
        byte_length=TILE_BYTES,
        rows=TILE_DIM,
        cols=TILE_DIM,
        physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
        axis_order="contiguous_row_major",
        active_mask=(resolved_m_mask, resolved_n_masks[b]),
      )
    )
    col_base += len(cols)
  logical_bytes = struct.pack(f"<{len(dst)}H", *dst)
  dt = time.perf_counter_ns() - t0

  return AdapterArtifact(
    tensor_name=tensor_name,
    direction="unpack",
    transform="row_blocks_16x16",
    mapping_version=ADAPTER_MAPPING_VERSION,
    dtype="bf16",
    logical_shape=(m, n),
    physical_shape=(blocks * TILE_DIM, TILE_DIM),
    logical_row_stride_bytes=n * BF16_BYTES,
    physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
    block_shape=(TILE_DIM, TILE_DIM),
    num_blocks=blocks,
    m_mask=resolved_m_mask,
    n_masks=resolved_n_masks,
    segments=tuple(segments),
    logical_bytes=logical_bytes,
    physical_bytes=physical_bytes,
    logical_sha256=_sha256(logical_bytes),
    physical_sha256=_sha256(physical_bytes),
    processed_bytes=len(physical_bytes),
    copied_bytes=len(logical_bytes),
    zero_copy=False,
    host_time_ns=dt,
    counts_toward_dut_cycles=False,
  )


pack_d = pack_row_blocks_16x16
unpack_d = unpack_row_blocks_16x16


def pack_y(
  logical_bytes: bytes,
  *,
  m: int,
  n: int,
  num_blocks: int | None = None,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  pad_value: int = 0x0000,
  tensor_name: str = "Y",
) -> AdapterArtifact:
  return pack_row_blocks_16x16(
    logical_bytes,
    m=m,
    n=n,
    num_blocks=num_blocks,
    m_mask=m_mask,
    n_masks=n_masks,
    pad_value=pad_value,
    tensor_name=tensor_name,
  )


def unpack_y(
  physical_bytes: bytes,
  *,
  m: int,
  n: int,
  num_blocks: int | None = None,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  tensor_name: str = "Y",
) -> AdapterArtifact:
  return unpack_row_blocks_16x16(
    physical_bytes, m=m, n=n, num_blocks=num_blocks, m_mask=m_mask, n_masks=n_masks, tensor_name=tensor_name
  )


def _classify_shape_mismatch(
  expected: tuple[int, ...], actual: tuple[int, ...], *, transform: str, where: str
) -> AdapterLayoutError:
  if expected == actual:
    raise AssertionError("called with equal shapes")
  exp_prod = 1
  for d in expected:
    exp_prod *= d
  act_prod = 1
  for d in actual:
    act_prod *= d
  if len(expected) == 2 and len(actual) == 2 and exp_prod == act_prod:
    if actual == (expected[1], expected[0]):
      return AdapterLayoutError(
        "ADAPTER_WRONG_AXIS",
        f"{where}: transposed shape {list(actual)} != expected {list(expected)} (same byte length)",
      )
    if transform != "identity" and actual[1] != TILE_DIM:
      return AdapterLayoutError(
        "ADAPTER_WRONG_STRIDE",
        f"{where}: row stride {actual[1] * BF16_BYTES}B (shape {list(actual)}) != "
        f"expected {expected[1] * BF16_BYTES}B (shape {list(expected)})",
      )
    return AdapterLayoutError(
      "ADAPTER_WRONG_AXIS", f"{where}: shape {list(actual)} != expected {list(expected)} (same byte length)"
    )
  return AdapterLayoutError(
    "ADAPTER_DECLARATION_MISMATCH", f"{where}: shape {list(actual)} != expected {list(expected)}"
  )


def _unwrap_value_root(values: Sequence[Mapping[str, Any]], vid: int) -> Mapping[str, Any]:
  cur = vid
  seen: set[int] = set()
  while cur not in seen:
    seen.add(cur)
    node = values[cur]
    if node.get("op") in ("copy", "layout_map"):
      cur = int(node["in"][0])
      continue
    return node
  raise AdapterLayoutError("ADAPTER_DECLARATION_MISMATCH", f"cycle while resolving values[{vid}]")


def _trace_output_chain(values: Sequence[Mapping[str, Any]], vid: int) -> int | None:
  stack = [vid]
  seen: set[int] = set()
  found: set[int] = set()
  while stack:
    cur = stack.pop()
    if cur in seen:
      continue
    seen.add(cur)
    node = values[cur]
    if node.get("op") == "chain_acc":
      found.add(int(node["chain"]))
    else:
      for child in node.get("in", ()):
        stack.append(int(child))
  if len(found) == 1:
    return next(iter(found))
  return None


def verify_adapter_package_consistency(
  contracts: Sequence[TensorLayoutContract],
  *,
  binding_doc: Mapping[str, Any],
  task: Any,
  package_view: Mapping[str, Any],
) -> dict[str, Any]:
  """Verify full 4-way + segmented DAG consistency across MLIR, binding, Frame, MOVE, and values/outputs.

  Rejects swapped halves, wrong axis, wrong stride, declaration mismatches, and tail-mask
  mismatches even when total byte counts are identical.
  """
  if not contracts:
    raise AdapterLayoutError("ADAPTER_DECLARATION_MISMATCH", "contracts must be nonempty")

  mk = binding_doc["manifest_kernel"]
  pkg_kernel = package_view["binding_manifest"]["kernels"][0]
  policy = pkg_kernel["setup_policy"]
  frame_env = pkg_kernel["frame_envelope"]

  # 1. MLIR global_inputs, l2_buffers, and compiled tile Frame layout
  role = next(iter(task.role_bindings.values()))
  mlir_globals = {g.name: g for g in task.global_inputs}
  mlir_l2 = {b.slot: b for b in task.l2_buffers}
  mlir_frame = {b.buffer_id: b for b in role.tile_program.layout.buffer_layouts}

  authored_views: dict[str, Mapping[str, Any]] = {}
  for side_key in ("ins", "outs"):
    for v in mk[side_key]:
      authored_views[str(v["external"])] = v

  policy_bindings = list(policy["bindings"])
  binding_index_by_name = {str(b["name"]): idx for idx, b in enumerate(policy_bindings)}
  if set(binding_index_by_name) != {c.external_name for c in contracts}:
    raise AdapterLayoutError(
      "ADAPTER_DECLARATION_MISMATCH",
      f"policy bindings {sorted(binding_index_by_name)} != contract bindings "
      f"{sorted(c.external_name for c in contracts)}",
    )

  frame_regions_by_off = {int(r["offset"]): r for r in frame_env["regions"]}
  policy_views_by_off = {int(v["offset"]): v for v in policy["views"]}
  actions = list(policy["actions"])
  chains = list(policy["chains"])
  values = list(policy["values"])
  chain_inputs = list(policy["chain_inputs"])
  outputs = list(policy["outputs"])

  checked_bindings: list[str] = []
  checked_segments = 0

  for c in contracts:
    exp_bytes = c.physical_byte_length
    # 1a. MLIR global + L2 + Frame buffer
    if c.external_name not in mlir_globals:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"MLIR missing global_input {c.external_name!r}"
      )
    mg = mlir_globals[c.external_name]
    if mg.dtype != c.dtype:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"MLIR global {c.external_name}: dtype {mg.dtype!r} != {c.dtype!r}"
      )
    if tuple(mg.dims) != c.physical_shape:
      raise _classify_shape_mismatch(
        c.physical_shape, tuple(mg.dims), transform=c.transform, where=f"MLIR global {c.external_name}"
      )
    if mg.size_bytes != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"MLIR global {c.external_name}: size_bytes {mg.size_bytes} != {exp_bytes}",
      )

    if c.handle not in mlir_l2:
      raise AdapterLayoutError("ADAPTER_DECLARATION_MISMATCH", f"MLIR missing L2 slot {c.handle!r}")
    ml2 = mlir_l2[c.handle]
    if tuple(ml2.dims) != c.physical_shape or ml2.dtype != c.dtype:
      if tuple(ml2.dims) != c.physical_shape:
        raise _classify_shape_mismatch(
          c.physical_shape, tuple(ml2.dims), transform=c.transform, where=f"MLIR l2_buffer {c.handle}"
        )
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"MLIR l2_buffer {c.handle}: dtype {ml2.dtype!r} != {c.dtype!r}"
      )

    # 2. Binding YAML manifest_kernel view
    av = authored_views.get(c.external_name)
    if av is None:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"binding missing external view {c.external_name!r}"
      )
    if av["handle"] != c.handle or av["permission"] != c.permission or av["dtype"] != c.dtype:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"binding view {c.external_name} metadata mismatch"
      )
    if tuple(av["shape"]) != c.physical_shape:
      raise _classify_shape_mismatch(
        c.physical_shape, tuple(av["shape"]), transform=c.transform, where=f"binding {c.external_name}"
      )
    actual_view_id = str(av["actual_view"])
    if actual_view_id not in mlir_frame:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"MLIR Frame missing buffer {actual_view_id!r} referenced by binding {c.external_name!r}",
      )
    mf = mlir_frame[actual_view_id]
    if mf.arena_offset != c.frame_offset or mf.logical_bytes != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"MLIR Frame {actual_view_id}: ({mf.arena_offset}, {mf.logical_bytes}) != "
        f"({c.frame_offset}, {exp_bytes})",
      )

    # 3. Frame envelope & setup_policy.views
    freg = frame_regions_by_off.get(c.frame_offset)
    if freg is None or int(freg["size_bytes"]) != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"frame_envelope at offset {c.frame_offset} does not match {c.external_name} ({exp_bytes}B)",
      )
    pview = policy_views_by_off.get(c.frame_offset)
    if pview is None or int(pview["byte_length"]) != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"setup_policy.views at offset {c.frame_offset} does not match {c.external_name} ({exp_bytes}B)",
      )

    # 4. MOVE actions exact span & direction
    b_idx = binding_index_by_name[c.external_name]
    exp_dir = "l2_to_frame" if c.permission == "r" else "frame_to_l2"
    moves = [a for a in actions if a.get("kind") == "move" and int(a["binding"]) == b_idx]
    if not moves:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH", f"setup_policy.actions has no MOVE for {c.external_name}"
      )
    covered = sorted(
      (int(m["l2_offset"]), int(m["l2_offset"]) + int(m["byte_length"]), int(m["frame_offset"]))
      for m in moves
    )
    cursor = 0
    for m in moves:
      if m["direction"] != exp_dir:
        raise AdapterLayoutError(
          "ADAPTER_DECLARATION_MISMATCH",
          f"MOVE for {c.external_name}: direction {m['direction']!r} != {exp_dir!r}",
        )
    for lo, hi, foff in covered:
      if lo != cursor or foff != c.frame_offset + lo:
        raise AdapterLayoutError(
          "ADAPTER_DECLARATION_MISMATCH",
          f"MOVE span [{lo},{hi}) -> frame {foff} inconsistent with {c.external_name} "
          f"at frame_offset {c.frame_offset}",
        )
      cursor = hi
    if cursor != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"MOVE total bytes {cursor} != expected {exp_bytes} for {c.external_name}",
      )

    # 5. Segmented values + chain_inputs + outputs + tail masks
    seg_bytes_sum = 0
    for seg in c.segments:
      checked_segments += 1
      seg_bytes_sum += seg.byte_length
      if c.transform != "identity" and seg.physical_row_stride_bytes != TILE_ROW_STRIDE_BYTES:
        raise AdapterLayoutError(
          "ADAPTER_WRONG_STRIDE",
          f"{c.external_name} segment {seg.block_index}: stride {seg.physical_row_stride_bytes}B != 32B",
        )
      if seg.chain_side in ("a", "b"):
        target_chains = (
          seg.shared_chains
          if seg.shared_chains
          else ((seg.chain_index,) if seg.chain_index is not None else ())
        )
        if not target_chains:
          raise AdapterLayoutError(
            "ADAPTER_DECLARATION_MISMATCH",
            f"{c.external_name} segment {seg.block_index}: missing target chain index",
          )
        for ch_idx in target_chains:
          if not (0 <= ch_idx < len(chain_inputs)):
            raise AdapterLayoutError(
              "ADAPTER_DECLARATION_MISMATCH",
              f"{c.external_name} segment {seg.block_index}: chain {ch_idx} out of range",
            )
          vid = int(chain_inputs[ch_idx][seg.chain_side])
          leaf = _unwrap_value_root(values, vid)
          if leaf.get("op") != "binding_in" or int(leaf["binding"]) != b_idx:
            raise AdapterLayoutError(
              "ADAPTER_DECLARATION_MISMATCH",
              f"chain_inputs[{ch_idx}].{seg.chain_side} does not originate from binding {c.external_name}",
            )
          if int(leaf["byte_length"]) != seg.byte_length:
            raise AdapterLayoutError(
              "ADAPTER_DECLARATION_MISMATCH",
              f"chain_inputs[{ch_idx}].{seg.chain_side}: "
              f"byte_length {leaf['byte_length']} != {seg.byte_length}",
            )
          if int(leaf["offset"]) != seg.l2_offset:
            raise AdapterLayoutError(
              "ADAPTER_SWAPPED_HALVES",
              f"chain_inputs[{ch_idx}].{seg.chain_side}: l2 offset {leaf['offset']} != "
              f"expected block {seg.block_index} offset {seg.l2_offset}",
            )
          actual_shape = tuple(int(d) for d in leaf["shape"])
          if actual_shape != seg.shape:
            raise _classify_shape_mismatch(
              seg.shape,
              actual_shape,
              transform=c.transform,
              where=f"chain_inputs[{ch_idx}].{seg.chain_side}",
            )
          if str(leaf["layout"]) != seg.layout:
            raise AdapterLayoutError(
              "ADAPTER_WRONG_AXIS",
              f"chain_inputs[{ch_idx}].{seg.chain_side}: layout {leaf['layout']!r} != {seg.layout!r}",
            )
          ch_spec = chains[ch_idx]
          if seg.chain_side == "a" and c.m_mask is not None and int(ch_spec["m_mask"]) != c.m_mask:
            raise AdapterLayoutError(
              "ADAPTER_TAIL_MASK_MISMATCH",
              f"chains[{ch_idx}].m_mask 0x{int(ch_spec['m_mask']):04x} != expected 0x{c.m_mask:04x}",
            )
          if seg.chain_side == "b" and c.n_masks is not None:
            want_nmask = c.n_masks[seg.block_index]
            if int(ch_spec["n_mask"]) != want_nmask:
              raise AdapterLayoutError(
                "ADAPTER_TAIL_MASK_MISMATCH",
                f"chains[{ch_idx}].n_mask 0x{int(ch_spec['n_mask']):04x} != expected 0x{want_nmask:04x}",
              )
      elif seg.chain_side == "out":
        matching_outs = [
          o for o in outputs if int(o["binding"]) == b_idx and int(o["l2_offset"]) == seg.l2_offset
        ]
        if len(matching_outs) != 1:
          raise AdapterLayoutError(
            "ADAPTER_DECLARATION_MISMATCH",
            f"outputs missing unique segment at binding {c.external_name} l2_offset {seg.l2_offset}",
          )
        out_seg = matching_outs[0]
        if int(out_seg["byte_length"]) != seg.byte_length:
          raise AdapterLayoutError(
            "ADAPTER_DECLARATION_MISMATCH",
            f"output {c.external_name}@{seg.l2_offset}: "
            f"byte_length {out_seg['byte_length']} != {seg.byte_length}",
          )
        actual_shape = tuple(int(d) for d in out_seg["shape"])
        if actual_shape != seg.shape:
          raise _classify_shape_mismatch(
            seg.shape,
            actual_shape,
            transform=c.transform,
            where=f"outputs[{c.external_name}@{seg.l2_offset}]",
          )
        if str(out_seg["layout"]) != seg.layout:
          raise AdapterLayoutError(
            "ADAPTER_WRONG_AXIS",
            f"outputs[{c.external_name}@{seg.l2_offset}]: layout {out_seg['layout']!r} != {seg.layout!r}",
          )
        if seg.chain_index is not None:
          traced = _trace_output_chain(values, int(out_seg["value_id"]))
          if traced != seg.chain_index:
            raise AdapterLayoutError(
              "ADAPTER_SWAPPED_HALVES",
              f"outputs[{c.external_name}@{seg.l2_offset}] traces to chain {traced} "
              f"!= expected chain {seg.chain_index}",
            )
      else:
        # Pure-vector input binding_in check
        matching_ins = [
          v
          for v in values
          if v.get("op") == "binding_in"
          and int(v["binding"]) == b_idx
          and int(v["offset"]) == seg.l2_offset
        ]
        if len(matching_ins) != 1:
          raise AdapterLayoutError(
            "ADAPTER_DECLARATION_MISMATCH",
            f"values missing unique binding_in for {c.external_name}@{seg.l2_offset}",
          )
        vin = matching_ins[0]
        if int(vin["byte_length"]) != seg.byte_length:
          raise AdapterLayoutError(
            "ADAPTER_DECLARATION_MISMATCH",
            f"values[{c.external_name}@{seg.l2_offset}]: "
            f"byte_length {vin['byte_length']} != {seg.byte_length}",
          )
        actual_shape = tuple(int(d) for d in vin["shape"])
        if actual_shape != seg.shape:
          raise _classify_shape_mismatch(
            seg.shape, actual_shape, transform=c.transform, where=f"values[{c.external_name}]"
          )
        if str(vin["layout"]) != seg.layout:
          raise AdapterLayoutError(
            "ADAPTER_WRONG_AXIS", f"values[{c.external_name}]: layout {vin['layout']!r} != {seg.layout!r}"
          )

    if c.segments and seg_bytes_sum != exp_bytes:
      raise AdapterLayoutError(
        "ADAPTER_DECLARATION_MISMATCH",
        f"{c.external_name}: segment sum {seg_bytes_sum}B != physical bytes {exp_bytes}B",
      )
    checked_bindings.append(c.external_name)

  return {
    "mapping_version": ADAPTER_MAPPING_VERSION,
    "checked_bindings": checked_bindings,
    "checked_segments": checked_segments,
    "four_way_consistent": True,
  }


def ex1_pow_contracts() -> tuple[TensorLayoutContract, ...]:
  """Canonical Plan §5.1/§5.2 layout contracts for Ex1 (`cu_n4_pow`)."""
  return (
    TensorLayoutContract(
      external_name="X",
      handle="x",
      permission="r",
      transform="identity",
      logical_shape=(8,),
      physical_shape=(8,),
      frame_offset=0,
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=16,
          shape=(8,),
          layout="vector_1d",
          physical_row_stride_bytes=16,
          chain_index=None,
          chain_side=None,
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="Y",
      handle="y",
      permission="w",
      transform="identity",
      logical_shape=(8,),
      physical_shape=(8,),
      frame_offset=1024,
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=16,
          shape=(8,),
          layout="vector_1d",
          physical_row_stride_bytes=16,
          chain_index=None,
          chain_side="out",
        ),
      ),
    ),
  )


def ex2_matmul_contracts() -> tuple[TensorLayoutContract, ...]:
  """Canonical Plan §5.1/§5.2 layout contracts for Ex2 (`cu_n4_matmul`: A[16,32] @ B[32,32] -> Y[16,32])."""
  return (
    TensorLayoutContract(
      external_name="A",
      handle="a",
      permission="r",
      transform="a_k_major",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=0,
      m_mask=0xFFFF,
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_side="a",
          shared_chains=(0, 1),
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="B",
      handle="b",
      permission="r",
      transform="b_col_blocks_k_major",
      logical_shape=(32, 32),
      physical_shape=(64, 16),
      frame_offset=1024,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=0,
          chain_side="b",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=1024,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=1,
          chain_side="b",
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="Y",
      handle="y",
      permission="w",
      transform="row_blocks_16x16",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=3072,
      m_mask=0xFFFF,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=0,
          chain_side="out",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=512,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=1,
          chain_side="out",
        ),
      ),
    ),
  )


def ex3_matmul_kloop_contracts() -> tuple[TensorLayoutContract, ...]:
  """Canonical Plan §5.1/§5.2 layout contracts for Ex3 (`cu_n4_matmul_kloop`: A[16,256]@B[256,32])."""
  return (
    TensorLayoutContract(
      external_name="A",
      handle="a",
      permission="r",
      transform="a_k_major",
      logical_shape=(16, 256),
      physical_shape=(256, 16),
      frame_offset=0,
      m_mask=0xFFFF,
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=8192,
          shape=(256, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_side="a",
          shared_chains=(0, 1),
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="B",
      handle="b",
      permission="r",
      transform="b_col_blocks_k_major",
      logical_shape=(256, 32),
      physical_shape=(512, 16),
      frame_offset=8192,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=8192,
          shape=(256, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=0,
          chain_side="b",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=8192,
          byte_length=8192,
          shape=(256, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=1,
          chain_side="b",
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="Y",
      handle="y",
      permission="w",
      transform="row_blocks_16x16",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=24576,
      m_mask=0xFFFF,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=0,
          chain_side="out",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=512,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=1,
          chain_side="out",
        ),
      ),
    ),
  )


def ex4_matmul_relu_contracts() -> tuple[TensorLayoutContract, ...]:
  """Canonical Plan §5.1/§5.2 layout contracts for Ex4 (`cu_n4_matmul_relu`: A[16,32]@B[32,32]+ReLU).

  External L2 bindings (`A`, `B`, `Y`) match Ex2 identically; intermediate `C` (`4096:1024`) and
  `zero` (`5120:32`) are strictly internal L1 Frame scratch and never appear as L2 bindings.
  """
  return ex2_matmul_contracts()


def ex5_matmul_add_matmul_contracts() -> tuple[TensorLayoutContract, ...]:
  """Canonical Plan §5.1-§5.3 layout contracts for Ex5 (`cu_n4_matmul_add_matmul`).

  External bindings: A[16,32] (`0:1024`), B[32,32] (`1024:2048`), D[16,32] (`3072:1024`),
  W[32,32] (`4096:2048`), and Y[16,32] (`6144:1024`). Intermediates C/T/TK/wide stay L1-only.
  """
  return (
    TensorLayoutContract(
      external_name="A",
      handle="a",
      permission="r",
      transform="a_k_major",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=0,
      m_mask=0xFFFF,
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_side="a",
          shared_chains=(0, 1),
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="B",
      handle="b",
      permission="r",
      transform="b_col_blocks_k_major",
      logical_shape=(32, 32),
      physical_shape=(64, 16),
      frame_offset=1024,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=0,
          chain_side="b",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=1024,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=1,
          chain_side="b",
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="D",
      handle="d",
      permission="r",
      transform="row_blocks_16x16",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=3072,
      m_mask=0xFFFF,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=None,
          chain_side=None,
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=512,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=None,
          chain_side=None,
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="W",
      handle="w",
      permission="r",
      transform="b_col_blocks_k_major",
      logical_shape=(32, 32),
      physical_shape=(64, 16),
      frame_offset=4096,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=2,
          chain_side="b",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=1024,
          byte_length=1024,
          shape=(32, 16),
          layout="k_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=3,
          chain_side="b",
        ),
      ),
    ),
    TensorLayoutContract(
      external_name="Y",
      handle="y",
      permission="w",
      transform="row_blocks_16x16",
      logical_shape=(16, 32),
      physical_shape=(32, 16),
      frame_offset=6144,
      m_mask=0xFFFF,
      n_masks=(0xFFFF, 0xFFFF),
      segments=(
        SegmentExpectation(
          block_index=0,
          l2_offset=0,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=2,
          chain_side="out",
        ),
        SegmentExpectation(
          block_index=1,
          l2_offset=512,
          byte_length=512,
          shape=(16, 16),
          layout="contiguous_row_major",
          physical_row_stride_bytes=TILE_ROW_STRIDE_BYTES,
          chain_index=3,
          chain_side="out",
        ),
      ),
    ),
  )


__all__ = [
  "ADAPTER_MAPPING_VERSION",
  "BF16_BYTES",
  "TILE_BYTES",
  "TILE_DIM",
  "TILE_ROW_STRIDE_BYTES",
  "AdapterArtifact",
  "AdapterLayoutError",
  "LayoutSegment",
  "SegmentExpectation",
  "TensorLayoutContract",
  "ex1_pow_contracts",
  "ex2_matmul_contracts",
  "ex3_matmul_kloop_contracts",
  "ex4_matmul_relu_contracts",
  "ex5_matmul_add_matmul_contracts",
  "pack_a",
  "pack_b",
  "pack_d",
  "pack_identity",
  "pack_row_blocks_16x16",
  "pack_w",
  "pack_y",
  "unpack_a",
  "unpack_b",
  "unpack_d",
  "unpack_identity",
  "unpack_row_blocks_16x16",
  "unpack_w",
  "unpack_y",
  "verify_adapter_package_consistency",
]
