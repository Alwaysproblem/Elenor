"""C049 passive-probe store-enable guard: the DUT-observed answer to "did the mask hold?".

The OUT descriptor moves only the exact logical Y extent to HBM, so a store whose mask/width is
wrong writes extra bytes inside the Frame that HBM never shows (packing row 1's overflow lands
past Y; packing row 0's overflow lands on row 1's live bytes). The C041/C048 passive probe
sidecar samples the REAL SRAM write edge (lsu_mslot.ubank.wfire && vec_own /
ubank.wcur_en), never a VLE request; this module is the runner-side grader of that sidecar.

Sidecar interface (Main, C049): ``CN041_PROBE_DIR=<case>/probe`` is set before the session
opens and restored afterwards; ``<case>/probe/issue_raw.jsonl`` is ``cn_probe_issue/v1`` JSONL:
  line 1: header object, ``schema == "cn_probe_issue/v1"`` and ``tile == 0``;
  events: all edges are positive and nondecreasing, including events not graded here.
          ``rvv_frame_store`` has integer fields ``edge, ctx_slot, ctx_generation,
          op_seq, subop_id, pc, addr, enables, bank``;
          ``addr`` is the ABSOLUTE guest 32-byte row base, ``enables`` the uint32 per-byte
          strobe of that row (bit b -> byte addr+b);
  trailer: ``event == "end"`` with ``complete == true`` and ``records`` == total line count;
          nothing may follow the trailer.

Grading, per case, against the ONE admitted task and the package's own DTCM geometry
(``slot_geometry.dtcm_origin`` / ``frame.reservation_bytes_per_context``):
  - at least one store group observed for the admitted owner (anti-vacuous);
  - records group by ``(ctx_slot, ctx_generation, op_seq, subop_id, pc)`` -- a native store may
    emit one or more beats; each group's exact byte set is compared, never the beat fragments;
  - the derived Frame base ``B`` (group row address minus its declared relative start) must be
    one of the plausible per-context DTCM bases;
  - each group enables EXACTLY its own declared masked range (packing_tail row 0 enabling 16 B
    instead of 10 B overwrites row 1's live bytes and fails here);
  - the union is exactly ``[B + out_offset, B + out_offset + extent)``: every Y byte covered,
    no extra bytes anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROBE_ENV = "CN041_PROBE_DIR"
ISSUE_SCHEMA = "cn_probe_issue/v1"
STORE_EVENT = "rvv_frame_store"
STORE_FIELDS = ("ctx_slot", "ctx_generation", "op_seq", "subop_id", "pc", "addr", "enables", "bank")


class ProbeSidecarError(ValueError):
  """The sidecar is missing, malformed, truncated or not the C049 issue stream."""


@dataclass(frozen=True)
class SidecarStream:
  """One validated issue stream: its file digest (archive pin) and the store beats."""

  sha256: str
  path: str
  writes: tuple[StoreWrite, ...]


@dataclass(frozen=True)
class StoreWrite:
  """One beat of one committed Frame store (rows carry their own 32-byte strobe)."""

  ctx_slot: int
  ctx_generation: int
  op_seq: int
  subop_id: int
  pc: int
  addr: int  # absolute guest 32-byte row base
  enables: frozenset[int]  # absolute byte addresses strobed by this beat
  bank: int
  edge: int

  @property
  def store_key(self) -> tuple[int, int, int, int, int]:
    return (self.ctx_slot, self.ctx_generation, self.op_seq, self.subop_id, self.pc)


def probe_armed() -> bool:
  """Official C049 runs always arm the probe; a caller may pre-set the directory root."""
  return True


@contextmanager
def probe_session(directory: Path) -> Iterator[Path]:
  """Set CN041_PROBE_DIR for one case session and restore the caller's value afterwards."""
  directory.mkdir(parents=True, exist_ok=True)
  previous = os.environ.get(PROBE_ENV)
  os.environ[PROBE_ENV] = str(directory.resolve())
  try:
    yield directory
  finally:
    if previous is None:
      os.environ.pop(PROBE_ENV, None)
    else:
      os.environ[PROBE_ENV] = previous


def _non_negative_int(value: Any, name: str, line: int) -> int:
  if isinstance(value, bool) or not isinstance(value, int) or value < 0:
    raise ProbeSidecarError(f"line {line}: {name} must be a non-negative integer, got {value!r}")
  return value


def parse_sidecar(probe_dir: Path) -> SidecarStream:
  """Read and validate one ``cn_probe_issue/v1`` stream; return its digest and store beats."""
  path = Path(probe_dir) / "issue_raw.jsonl"
  if not path.is_file():
    raise ProbeSidecarError(f"no C049 store-probe sidecar at {path}")
  writes: list[StoreWrite] = []
  trailer = False
  last_edge = 0
  digest = hashlib.sha256()
  try:
    stream = path.open("rb")
  except OSError as exc:
    raise ProbeSidecarError(f"unreadable sidecar {path}: {exc}") from exc
  with stream:
    for number, raw in enumerate(stream, 1):
      digest.update(raw)
      try:
        row = json.loads(raw)
      except ValueError as exc:
        raise ProbeSidecarError(f"line {number}: not JSON ({exc})") from exc
      if not isinstance(row, dict):
        raise ProbeSidecarError(f"line {number}: not an object")
      if number == 1:
        if row.get("schema") != ISSUE_SCHEMA or row.get("tile") != 0:
          raise ProbeSidecarError("wrong issue-probe header (schema/tile)")
        continue
      if trailer:
        raise ProbeSidecarError(f"line {number}: records after the probe trailer")
      event = row.get("event")
      if event == "end":
        if row.get("complete") is not True or row.get("records") != number:
          raise ProbeSidecarError("incomplete issue stream (end/complete/records)")
        trailer = True
        continue
      edge = _non_negative_int(row.get("edge"), "edge", number)
      if edge == 0 or edge < last_edge:
        raise ProbeSidecarError(
          f"line {number}: expected a positive nondecreasing edge, got {edge} after {last_edge}"
        )
      last_edge = edge
      if event != STORE_EVENT:
        continue
      values = {name: _non_negative_int(row.get(name), name, number) for name in STORE_FIELDS}
      if values["addr"] % 32:
        raise ProbeSidecarError(f"line {number}: addr {values['addr']} is not a 32-byte row base")
      if values["enables"] >> 32:
        raise ProbeSidecarError(f"line {number}: enables is not a uint32 strobe")
      row_bytes = frozenset(values["addr"] + bit for bit in range(32) if (values["enables"] >> bit) & 1)
      if not row_bytes:
        raise ProbeSidecarError(f"line {number}: a committed store cannot strobe zero bytes")
      writes.append(
        StoreWrite(
          ctx_slot=values["ctx_slot"],
          ctx_generation=values["ctx_generation"],
          op_seq=values["op_seq"],
          subop_id=values["subop_id"],
          pc=values["pc"],
          addr=values["addr"],
          enables=row_bytes,
          bank=values["bank"],
          edge=edge,
        )
      )
  if not trailer:
    raise ProbeSidecarError("probe stream ended without its trailer")
  return SidecarStream(sha256=digest.hexdigest(), path=str(path), writes=tuple(writes))


def declared_ranges_for(family: str, n: int, out_offset: int) -> list[tuple[int, int]]:
  """The per-store masked ranges, as (relative Frame offset, byte extent)."""
  row = 2 * n
  if family == "packing":
    return [(out_offset, row), (out_offset + row, row)]
  if family == "rope":
    # two column stores per row group; full = 16 B per group, tail = 4 B for the last group
    return [(out_offset, 16), (out_offset + 16, 4 if n == 5 else 16)]
  if family == "reduce_sum":
    return [(out_offset, 2)]
  if family in ("softmax", "softmax_online", "norm"):
    return [(out_offset, 16), (out_offset + 16, 2 * (n - 8))]
  if family == "recurrence":
    return [(out_offset + row * t, row) for t in range(8)]
  if family == "scan":
    return [(out_offset + row * t, row) for t in range(16)]
  if family == "add" and n > 8:
    return [(out_offset + offset, min(16, row - offset)) for offset in range(0, row, 16)]
  return [(out_offset, row)]


def frame_base_origin(dtcm_origin: int) -> int:
  """THE Frame base: launch_ctl's FRAME_CPU_BASE for BOTH contexts (== slot_geometry.dtcm_origin).

  There is deliberately no candidate set: accepting a per-context stride would let a store into
  the peer's range pass as legal.
  """
  return dtcm_origin


def verify_store_enables(
  writes: Sequence[StoreWrite],
  *,
  owner: tuple[int, int],
  out_offset: int,
  out_extent: int,
  declared_ranges: Sequence[tuple[int, int]],
  frame_base_expected: int,
) -> tuple[list[str], int | None]:
  """Grade grouped store enables in PROGRAM ORDER; returns (errors, derived frame base).

  Guards against every known real defect class:
    * a foreign-owner store anywhere in the stream is rejected outright (one admitted task);
    * beats of one store may not strobe the same byte twice;
    * each store's expected range is assigned by the store's own dynamic identity
      (``op_seq``/``subop_id`` order = retirement order), never by sorting write addresses --
      swapping two stores' ranges would otherwise wash out;
    * each store must enable EXACTLY its declared masked range (packing row 0's 16 B over
      row 1's live bytes fails), and the union must be exactly the Y extent.
  """
  errors: list[str] = []
  foreign = sorted(
    {
      (w.ctx_slot, w.ctx_generation)
      for w in writes
      if (w.ctx_slot, w.ctx_generation) != owner
    }
  )
  if foreign:
    errors.append(f"store observation from a non-admitted owner: {foreign}")
  mine = [w for w in writes if (w.ctx_slot, w.ctx_generation) == owner]
  if not mine:
    return [*errors, "no committed Frame-store observation for the admitted task"], None
  groups: dict[tuple[int, int, int], list[StoreWrite]] = {}
  for w in mine:
    groups.setdefault((w.op_seq, w.subop_id, w.pc), []).append(w)
  if len(groups) != len(declared_ranges):
    return [
      *errors,
      f"observed {len(groups)} native stores, expected {len(declared_ranges)}",
    ], None
  ordered = sorted(groups.items(), key=lambda item: (item[0][0], item[0][1]))
  for key, parts in ordered:
    counts: dict[int, int] = {}
    for part in parts:
      for byte in part.enables:
        counts[byte] = counts.get(byte, 0) + 1
    repeated = sorted(b for b, count in counts.items() if count > 1)
    if repeated:
      errors.append(f"store op_seq={key[0]}: the same byte is strobed more than once: {repeated[:8]}")
  union: dict[tuple[int, int, int], frozenset[int]] = {
    key: frozenset().union(*(part.enables for part in parts)) for key, parts in ordered
  }
  first_set = union[ordered[0][0]]
  base = min(first_set) - declared_ranges[0][0]
  if base != frame_base_expected:
    errors.append(
      f"derived Frame base {base:#x} is not the Frame base {frame_base_expected:#x} "
      "(a peer-range write is never legal)"
    )
  for (key, _parts), (start, extent) in zip(ordered, declared_ranges):
    want = frozenset(range(base + start, base + start + extent))
    got = union[key]
    if got != want:
      extra = sorted(got - want)
      short = sorted(want - got)
      errors.append(
        f"store op_seq={key[0]} subop={key[1]} pc={key[2]:#x} violates its own mask: "
        f"extra {extra[:8]} short {short[:8]}"
      )
  lo, hi = base + out_offset, base + out_offset + out_extent
  seen: dict[int, int] = {}
  for key, _parts in ordered:
    outside = sorted(b for b in union[key] if not lo <= b < hi)
    if outside:
      errors.append(f"store op_seq={key[0]}: enable outside the Y extent: {outside[:8]}...")
    for b in union[key]:
      seen[b] = seen.get(b, 0) + 1
  missing = [b for b in range(lo, hi) if b not in seen]
  if missing:
    errors.append(f"Y bytes not exactly covered by a store: {missing[:8]}...")
  duplicated = [b for b, count in seen.items() if count > 1]
  if duplicated:
    errors.append(f"Y bytes written by more than one store: {duplicated[:8]}...")
  return errors, base


def frame_geometry(freeze: Mapping[str, Any]) -> tuple[int, int]:
  """(dtcm_origin, reservation_bytes_per_context) from a verified ``cn_slot_freeze/v1``."""
  try:
    origin = int(freeze["slot_geometry"]["dtcm_origin"])
    reservation = int(freeze["frame"]["reservation_bytes_per_context"])
  except (KeyError, TypeError, ValueError) as exc:
    raise ProbeSidecarError(f"slot freeze lacks the DTCM/Frame geometry: {exc}") from exc
  return origin, reservation
