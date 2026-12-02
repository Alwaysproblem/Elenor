"""Pure-integer vector/matrix load, store, move, zero, and config truth model (C047 / W7-02b).

Covers:
  - Byte-exact little-endian vector loads & stores (`vle16`, `vse16`, `vle32`, `vse32`)
  - 16x16 FP32 matrix tile state operations (`vtzero`, `vtle32`, `vtse32`, `vtmv_v_t`, `vtmv_t_v`)
  - Matrix config instructions (`msetmtype`, `msettm`, `msettn`, `msettk`) with sealed VLEN=128 /
    TE=16 bounds (`tm <= 16`, `tn <= 16`, `tk <= 2` for BF16 `mtwiden=2`, `tk <= 1` for FP32
    `mtwiden=1`; `mtwiden=3` INT8 disabled).

Pure Python integer / bytes operations ONLY; zero `float`, `numpy`, or `scipy`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from bitwise_bf16_f32 import check_u16, check_u32
from bitwise_vme_matmul import VME_TE

MTWIDEN_FP32 = 1
MTWIDEN_BF16 = 2
MTWIDEN_INT8_DISABLED = 3

SEW16_ENC = 1
SEW32_ENC = 2


class BitwiseVleError(Exception):
  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class MatrixConfig:
  tm: int
  tn: int
  tk: int
  mtwiden: int
  mtype: int
  vtype: int
  sew: int


def encode_mtype(tm: int, tk: int, mtwiden: int) -> int:
  """Sealed mtype encoding: `(tm & 0x3FF) << 10 | (tk & 7) << 5 | (mtwiden & 3)`."""
  return ((tm & 0x3FF) << 10) | ((tk & 0x7) << 5) | (mtwiden & 0x3)


def decode_mtype(mtype: int) -> tuple[int, int, int]:
  """Decode `(tm, tk, mtwiden)` from raw `mtype` register bits."""
  tm = (mtype >> 10) & 0x3FF
  tk = (mtype >> 5) & 0x7
  mtwiden = mtype & 0x3
  return (tm, tk, mtwiden)


def derive_vtype_from_mtype(mtwiden: int, tk: int) -> int:
  """Sealed `vtype` derivation for legal VME modes (w3_vme_mode_tables_v1.json)."""
  if mtwiden == MTWIDEN_FP32:
    # FP32-MAC: vma=1, vta=1, vsew=SEW32 (010), vlmul=LMUL4 (010) -> 0xD2 = 210
    return 0b11_010_010
  if mtwiden == MTWIDEN_BF16:
    if tk not in (1, 2):
      raise BitwiseVleError("ILLEGAL_TK", f"BF16 tk must be 1 or 2, got {tk}")
    # BF16-MAC: altfmt=1 (bit 8), vma=1, vta=1, vsew=SEW16 (001), vlmul=LMUL2 (001) -> 0x1C9 = 457
    return 0b1_11_001_001
  if mtwiden == MTWIDEN_INT8_DISABLED:
    raise BitwiseVleError("DISABLED_MTWIDEN", "INT8 (mtwiden=3) is disabled in CS1")
  raise BitwiseVleError("ILLEGAL_MTWIDEN", f"mtwiden={mtwiden}")


def msetmtype(raw_mtype: int, *, tn: int = VME_TE) -> MatrixConfig:
  """Evaluate `msetmtype` with sealed TE=16 clamping and INT8 prohibition."""
  tm_raw, tk_raw, mtwiden = decode_mtype(raw_mtype)
  if mtwiden == MTWIDEN_INT8_DISABLED:
    raise BitwiseVleError("DISABLED_MTWIDEN", f"mtype={raw_mtype} selects disabled INT8")
  if mtwiden not in (MTWIDEN_FP32, MTWIDEN_BF16):
    raise BitwiseVleError("ILLEGAL_MTWIDEN", f"mtwiden={mtwiden}")
  max_tk = 1 if mtwiden == MTWIDEN_FP32 else 2
  tm = min(tm_raw, VME_TE)
  tk = min(tk_raw, max_tk)
  tn_clamped = min(max(tn, 0), VME_TE)
  if tm == 0 or tk == 0:
    raise BitwiseVleError("ZERO_TILE_DIM", f"tm={tm}, tk={tk}")
  vtype = derive_vtype_from_mtype(mtwiden, tk)
  sew = 32 if mtwiden == MTWIDEN_FP32 else 16
  return MatrixConfig(
    tm=tm,
    tn=tn_clamped,
    tk=tk,
    mtwiden=mtwiden,
    mtype=encode_mtype(tm, tk, mtwiden),
    vtype=vtype,
    sew=sew,
  )


def msettm(cfg: MatrixConfig, req_tm: int) -> MatrixConfig:
  if req_tm < 0:
    raise BitwiseVleError("NEGATIVE_DIM", f"tm={req_tm}")
  tm = min(req_tm, VME_TE)
  return MatrixConfig(
    tm=tm,
    tn=cfg.tn,
    tk=cfg.tk,
    mtwiden=cfg.mtwiden,
    mtype=encode_mtype(tm, cfg.tk, cfg.mtwiden),
    vtype=cfg.vtype,
    sew=cfg.sew,
  )


def msettn(cfg: MatrixConfig, req_tn: int) -> MatrixConfig:
  if req_tn < 0:
    raise BitwiseVleError("NEGATIVE_DIM", f"tn={req_tn}")
  tn = min(req_tn, VME_TE)
  return MatrixConfig(
    tm=cfg.tm,
    tn=tn,
    tk=cfg.tk,
    mtwiden=cfg.mtwiden,
    mtype=cfg.mtype,
    vtype=cfg.vtype,
    sew=cfg.sew,
  )


def msettk(cfg: MatrixConfig, req_tk: int) -> MatrixConfig:
  if req_tk < 0:
    raise BitwiseVleError("NEGATIVE_DIM", f"tk={req_tk}")
  max_tk = 1 if cfg.mtwiden == MTWIDEN_FP32 else 2
  tk = min(req_tk, max_tk)
  return MatrixConfig(
    tm=cfg.tm,
    tn=cfg.tn,
    tk=tk,
    mtwiden=cfg.mtwiden,
    mtype=encode_mtype(cfg.tm, tk, cfg.mtwiden),
    vtype=cfg.vtype,
    sew=cfg.sew,
  )


def vle16(mem: bytes | bytearray, base: int, count: int) -> tuple[int, ...]:
  """Little-endian `vle16.v`: read `count` u16 lanes from `mem[base:]`."""
  end = base + 2 * count
  if base < 0 or end > len(mem):
    raise BitwiseVleError("MEM_OOB", f"vle16 [{base}:{end}] outside {len(mem)}")
  return tuple(int.from_bytes(mem[base + 2 * i : base + 2 * i + 2], "little") for i in range(count))


def vse16(
  mem: bytearray,
  base: int,
  lanes: Sequence[int],
  *,
  vm_mask: Sequence[bool] | None = None,
) -> None:
  """Little-endian `vse16.v`: write u16 lanes into `mem[base:]`."""
  end = base + 2 * len(lanes)
  if base < 0 or end > len(mem):
    raise BitwiseVleError("MEM_OOB", f"vse16 [{base}:{end}] outside {len(mem)}")
  if vm_mask is not None and len(vm_mask) != len(lanes):
    raise BitwiseVleError("MASK_LEN", "vm_mask length mismatch")
  for i, val in enumerate(lanes):
    if vm_mask is not None and not vm_mask[i]:
      continue
    u = check_u16(val, f"vse16[{i}]")
    mem[base + 2 * i : base + 2 * i + 2] = u.to_bytes(2, "little")


def vle32(mem: bytes | bytearray, base: int, count: int) -> tuple[int, ...]:
  """Little-endian `vle32.v`: read `count` u32 lanes from `mem[base:]`."""
  end = base + 4 * count
  if base < 0 or end > len(mem):
    raise BitwiseVleError("MEM_OOB", f"vle32 [{base}:{end}] outside {len(mem)}")
  return tuple(int.from_bytes(mem[base + 4 * i : base + 4 * i + 4], "little") for i in range(count))


def vse32(
  mem: bytearray,
  base: int,
  lanes: Sequence[int],
  *,
  vm_mask: Sequence[bool] | None = None,
) -> None:
  """Little-endian `vse32.v`: write u32 lanes into `mem[base:]`."""
  end = base + 4 * len(lanes)
  if base < 0 or end > len(mem):
    raise BitwiseVleError("MEM_OOB", f"vse32 [{base}:{end}] outside {len(mem)}")
  if vm_mask is not None and len(vm_mask) != len(lanes):
    raise BitwiseVleError("MASK_LEN", "vm_mask length mismatch")
  for i, val in enumerate(lanes):
    if vm_mask is not None and not vm_mask[i]:
      continue
    u = check_u32(val, f"vse32[{i}]")
    mem[base + 4 * i : base + 4 * i + 4] = u.to_bytes(4, "little")


def vtzero() -> tuple[tuple[int, ...], ...]:
  """Exact `vtzero`: return a zeroed 16x16 FP32 tile (`0x00000000`)."""
  row = (0,) * VME_TE
  return (row,) * VME_TE


def vtmv_v_t(tile: Sequence[Sequence[int]], row_idx: int, *, tn: int = VME_TE) -> tuple[int, ...]:
  """Exact `vtmv.v.t`: extract `tn` FP32 lanes from `tile[row_idx]`."""
  if not (0 <= row_idx < VME_TE):
    raise BitwiseVleError("ROW_OOB", f"row_idx={row_idx}")
  if not (0 <= tn <= VME_TE):
    raise BitwiseVleError("TN_OOB", f"tn={tn}")
  return tuple(check_u32(tile[row_idx][c], f"tile[{row_idx}][{c}]") for c in range(tn))


def vtmv_t_v(
  tile: Sequence[Sequence[int]],
  row_idx: int,
  vec_fp32: Sequence[int],
  *,
  tn: int | None = None,
) -> tuple[tuple[int, ...], ...]:
  """Exact `vtmv.t.v`: write `tn` FP32 lanes into `tile[row_idx]`, preserving remaining cells."""
  if not (0 <= row_idx < VME_TE):
    raise BitwiseVleError("ROW_OOB", f"row_idx={row_idx}")
  count = len(vec_fp32) if tn is None else tn
  if not (0 <= count <= VME_TE) or count > len(vec_fp32):
    raise BitwiseVleError("TN_OOB", f"tn={count} vs len(vec)={len(vec_fp32)}")
  rows = [list(r) for r in tile]
  for c in range(count):
    rows[row_idx][c] = check_u32(vec_fp32[c], f"vec[{c}]")
  return tuple(tuple(r) for r in rows)


def vtle32(
  mem: bytes | bytearray,
  base: int,
  stride_bytes: int,
  *,
  tm: int = VME_TE,
  tn: int = VME_TE,
  old_tile: Sequence[Sequence[int]] | None = None,
) -> tuple[tuple[int, ...], ...]:
  """Load a `tm x tn` FP32 subtile from row-major memory with byte stride `stride_bytes`."""
  if not (0 <= tm <= VME_TE) or not (0 <= tn <= VME_TE):
    raise BitwiseVleError("TILE_BOUNDS", f"tm={tm}, tn={tn}")
  rows = [list(r) for r in (old_tile if old_tile is not None else vtzero())]
  for r in range(tm):
    loaded = vle32(mem, base + r * stride_bytes, tn)
    for c in range(tn):
      rows[r][c] = loaded[c]
  return tuple(tuple(r) for r in rows)


def vtse32(
  mem: bytearray,
  base: int,
  stride_bytes: int,
  tile: Sequence[Sequence[int]],
  *,
  tm: int = VME_TE,
  tn: int = VME_TE,
) -> None:
  """Store a `tm x tn` FP32 subtile to row-major memory with byte stride `stride_bytes`."""
  if not (0 <= tm <= VME_TE) or not (0 <= tn <= VME_TE):
    raise BitwiseVleError("TILE_BOUNDS", f"tm={tm}, tn={tn}")
  for r in range(tm):
    vse32(mem, base + r * stride_bytes, [tile[r][c] for c in range(tn)])


__all__ = [
  "MTWIDEN_BF16",
  "MTWIDEN_FP32",
  "MTWIDEN_INT8_DISABLED",
  "SEW16_ENC",
  "SEW32_ENC",
  "BitwiseVleError",
  "MatrixConfig",
  "decode_mtype",
  "derive_vtype_from_mtype",
  "encode_mtype",
  "msetmtype",
  "msettk",
  "msettm",
  "msettn",
  "vle16",
  "vle32",
  "vse16",
  "vse32",
  "vtle32",
  "vtmv_t_v",
  "vtmv_v_t",
  "vtse32",
  "vtzero",
]
