"""One linked path through the Task's physical Frame, before W1 relocation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn

from .binding_ir import PackageError

if TYPE_CHECKING:
  from .cu_progress import Memory
  from .cu_values import CoordTerm


def _reject(pc: int, reason: str) -> NoReturn:
  raise PackageError("CU_FRAME_REUSE", f"ELF.text+{pc:#x}", reason)


@dataclass(slots=True)
class Epoch:
  start: int
  end: int
  begin: int
  until: int
  prior_reads: list[dict[str, int]] = field(default_factory=list)
  stores: list[dict[str, int]] = field(default_factory=list)
  reads: list[dict[str, int]] = field(default_factory=list)

  def overlaps(self, start: int, end: int) -> bool:
    return start < self.end and self.start < end

  def enter(self, memory: Memory) -> None:
    # Only settled inbound MOVEs install input runs. Require coverage of the
    # entire new view, not merely the first VSE or the static MOVE envelope.
    covered = sum(
      min(hi, self.end) - max(lo, self.start)
      for lo, hi, value in memory.runs
      if self.overlaps(lo, hi) and value.tag == "input"
    )
    if covered != self.end - self.start:
      _reject(self.begin, "scratch epoch lacks settled input coverage")
    # Invalidate even if the first access is a read, or no store executes.
    # Memory remains the only source of reaching definitions, byte for byte.
    memory.put(self.start, self.end, None)

  def record(self, start: int, end: int, op: str, pc: int, seq: int) -> None:
    if op not in ("vle16.v", "vle32.v", "vse16.v"):
      _reject(pc, "unproved scalar/vector ordering on recycled bytes")
    if pc < self.begin:
      log = self.prior_reads
    else:
      if pc >= self.until or start < self.start or end > self.end:
        _reject(pc, "access crosses or outlives its scratch epoch")
      log = self.stores if op == "vse16.v" else self.reads
    log.append({"seq": seq, "offset": start, "byte_length": end - start})

  def report(self) -> dict:
    return {
      "offset": self.start,
      "byte_length": self.end - self.start,
      "pc_begin": self.begin,
      "pc_end": self.until,
      "prior_reads": self.prior_reads,
      "stores": self.stores,
      "reads": self.reads,
    }


class FrameReuse:
  """A PC grants access, never a fresh generation on a countdown backedge."""

  def __init__(self, views: list[dict]):
    self.epochs = [
      Epoch(v["offset"], v["offset"] + v["byte_length"], v["pc_begin"], v["pc_end"]) for v in views
    ]
    self.starts: dict[int, list[Epoch]] = {}
    for epoch in self.epochs:
      self.starts.setdefault(epoch.begin, []).append(epoch)

  def backedge(self, header: int, pc: int) -> None:
    for epoch in self.epochs:
      if header < epoch.begin <= pc:
        _reject(pc, "loop re-enters a retired input lifetime")

  def inbound(self, start: int, end: int, pc: int) -> None:
    for epoch in self.epochs:
      if pc >= epoch.begin and epoch.overlaps(start, end):
        _reject(pc, "MOVE into retired input")

  def load(self, start: int, end: int, op: str, pc: int, seq: int) -> None:
    for epoch in self.epochs:
      if epoch.overlaps(start, end):
        epoch.record(start, end, op, pc, seq)

  def store(self, start: int, end: int, op: str, pc: int, seq: int) -> bool:
    for epoch in self.epochs:
      if pc >= epoch.begin and epoch.overlaps(start, end):
        epoch.record(start, end, op, pc, seq)
        return True
    return False


_V4_LIFETIME_OPS = frozenset({"lhu", "sh", "sw", "vle16.v", "vle32.v", "vse16.v"})
_V4_STORE_OPS = frozenset({"sh", "sw", "vse16.v"})


@dataclass(frozen=True, slots=True)
class V4Cell:
  """One initialized 2-byte BF16 or 4-byte FP32 element inside the v4 Frame."""

  term: CoordTerm
  byte_width: int
  writer_seq: int
  producer_kind: str
  producer_owner: tuple[int, int] | None = None
  view_indices: frozenset[int] = frozenset()
  generation: int = 0


class V4Memory:
  """Sparse element-level Frame memory bounded by frame_bytes <= 31,744."""

  def __init__(self, cells: dict[int, V4Cell] | None = None) -> None:
    self._cells: dict[int, V4Cell] = {} if cells is None else dict(cells)

  def clone(self) -> V4Memory:
    return V4Memory(self._cells)

  def clear(self, start: int, end: int) -> None:
    if end <= start:
      return
    lo = start & ~1
    hi = (end + 1) & ~1
    if lo >= 2 and lo % 4 == 2:
      prev = self._cells.get(lo - 2)
      if prev is not None and prev.byte_width == 4:
        del self._cells[lo - 2]
    for off in range(lo, hi, 2):
      self._cells.pop(off, None)

  def put_lanes(self, start: int, align: int, cells: Sequence[V4Cell]) -> None:
    if align not in (2, 4) or start % align != 0:
      raise PackageError("CU_ALIGNMENT", f"frame+{start}", f"misaligned put_lanes align={align}")
    if not cells:
      return
    end = start + align * len(cells)
    self.clear(start, end)
    for idx, cell in enumerate(cells):
      if cell.byte_width != align:
        raise PackageError("CU_DATA_PROVENANCE", f"frame+{start + align * idx}", "cell width mismatch")
      self._cells[start + align * idx] = cell

  def get_lanes(self, start: int, align: int, count: int, pc: int) -> tuple[V4Cell, ...]:
    if align not in (2, 4) or start % align != 0:
      raise PackageError("CU_ALIGNMENT", f"ELF.text+{pc:#x}", f"misaligned get_lanes align={align}")
    out: list[V4Cell] = []
    for idx in range(count):
      off = start + align * idx
      cell = self._cells.get(off)
      if cell is None:
        if align == 2 and off >= 2 and off % 4 == 2:
          prev = self._cells.get(off - 2)
          if prev is not None and prev.byte_width == 4:
            raise PackageError(
              "CU_DATA_PROVENANCE",
              f"ELF.text+{pc:#x}",
              f"half-word read at {off} splits 4-byte FP32 cell at {off - 2}",
            )
        raise PackageError(
          "CU_UNINITIALIZED_READ", f"ELF.text+{pc:#x}", f"unwritten Frame bytes at {off}"
        )
      if cell.byte_width != align:
        raise PackageError(
          "CU_DATA_PROVENANCE",
          f"ELF.text+{pc:#x}",
          f"expected {align}-byte cell at {off}, found {cell.byte_width}-byte cell",
        )
      out.append(cell)
    return tuple(out)

  def has_input_coverage(self, start: int, end: int) -> bool:
    if end <= start or (start | end) & 1:
      return False
    for off in range(start, end, 2):
      cell = self._cells.get(off)
      if cell is None or cell.byte_width != 2 or cell.producer_kind != "external_move":
        return False
    return True


@dataclass(slots=True)
class V4LifetimeEpoch:
  start: int
  end: int
  begin: int
  until: int
  view_index: int
  entered: bool = False
  prior_reads: list[dict[str, int]] = field(default_factory=list)
  stores: list[dict[str, int]] = field(default_factory=list)
  reads: list[dict[str, int]] = field(default_factory=list)

  def clone(self) -> V4LifetimeEpoch:
    return V4LifetimeEpoch(
      self.start,
      self.end,
      self.begin,
      self.until,
      self.view_index,
      self.entered,
      [dict(r) for r in self.prior_reads],
      [dict(r) for r in self.stores],
      [dict(r) for r in self.reads],
    )

  def overlaps(self, start: int, end: int) -> bool:
    return start < self.end and self.start < end

  def enter(self, memory: V4Memory, pc: int) -> None:
    if not memory.has_input_coverage(self.start, self.end):
      _reject(pc, "scratch epoch lacks settled input coverage")
    memory.clear(self.start, self.end)
    self.entered = True

  def record(self, start: int, end: int, op: str, pc: int, seq: int) -> None:
    if op not in _V4_LIFETIME_OPS:
      _reject(pc, f"unproved operation {op} on recycled bytes")
    if pc < self.begin:
      log = self.prior_reads
    else:
      if pc >= self.until or start < self.start or end > self.end:
        _reject(pc, "access crosses or outlives its scratch epoch")
      log = self.stores if op in _V4_STORE_OPS else self.reads
    log.append({"seq": seq, "offset": start, "byte_length": end - start})

  def report(self) -> dict[str, Any]:
    return {
      "offset": self.start,
      "byte_length": self.end - self.start,
      "pc_begin": self.begin,
      "pc_end": self.until,
      "view_index": self.view_index,
      "prior_reads": self.prior_reads,
      "stores": self.stores,
      "reads": self.reads,
    }


class V4FrameLifetime:
  """Byte-authorized Frame region, view, and input-repurpose lifetime tracker for v4."""

  def __init__(
    self,
    frame_envelope: dict[str, Any],
    views: Sequence[dict[str, Any]],
    frame_bytes: int,
    *,
    _epochs: list[V4LifetimeEpoch] | None = None,
  ) -> None:
    self.regions: tuple[dict[str, Any], ...] = tuple(
      sorted(frame_envelope["regions"], key=lambda r: int(r["offset"]))
    )
    self.views: tuple[dict[str, Any], ...] = tuple(views)
    self.frame_bytes = frame_bytes
    if _epochs is not None:
      self.epochs = _epochs
      return

    input_regions = [r for r in self.regions if r["kind"] == "input"]
    input_overlapping: list[tuple[int, dict[str, Any]]] = []
    for idx, view in enumerate(self.views):
      v_lo = int(view["offset"])
      v_hi = v_lo + int(view["byte_length"])
      if any(
        v_lo < int(r["offset"]) + int(r["size_bytes"]) and int(r["offset"]) < v_hi for r in input_regions
      ):
        input_overlapping.append((idx, view))

    epochs: list[V4LifetimeEpoch] = []
    for idx, view in input_overlapping:
      if not view["writable"]:
        continue
      begin = int(view["pc_begin"])
      v_lo = int(view["offset"])
      v_hi = v_lo + int(view["byte_length"])
      aliases = [
        other
        for other_idx, other in input_overlapping
        if other_idx != idx
        and v_lo < int(other["offset"]) + int(other["byte_length"])
        and int(other["offset"]) < v_hi
      ]
      # Repurpose epoch iff there exists an earlier overlapping writable view (Blocker 2).
      if not any(other["writable"] and int(other["pc_begin"]) < begin for other in aliases):
        continue
      if any(
        int(other["pc_begin"]) < begin < int(other["pc_end"])
        or (other["writable"] and int(other["pc_begin"]) >= begin)
        for other in aliases
      ):
        raise PackageError("CU_FRAME_REUSE", "$.setup_policy.views", "ambiguous input/scratch lifetimes")
      # Verify the repurposed view lies completely inside input-kind region(s).
      cursor = v_lo
      for r in input_regions:
        r_lo = int(r["offset"])
        r_hi = r_lo + int(r["size_bytes"])
        if r_hi <= cursor:
          continue
        if r_lo > cursor:
          break
        cursor = min(r_hi, v_hi)
        if cursor >= v_hi:
          break
      if cursor != v_hi:
        raise PackageError(
          "CU_FRAME_REUSE",
          f"$.setup_policy.views[{idx}]",
          "repurpose view crosses input/non-input boundary",
        )
      epochs.append(V4LifetimeEpoch(v_lo, v_hi, begin, int(view["pc_end"]), idx))
    self.epochs = sorted(epochs, key=lambda ep: (ep.begin, ep.start))

  def clone(self) -> V4FrameLifetime:
    return V4FrameLifetime(
      {"regions": list(self.regions)},
      self.views,
      self.frame_bytes,
      _epochs=[ep.clone() for ep in self.epochs],
    )

  def overlapping_regions(self, start: int, length: int, pc: int) -> list[dict[str, Any]]:
    """Verify [start, start + length) lies inside compiled regions with zero padding/gaps."""
    if length <= 0 or start < 0 or start + length > self.frame_bytes:
      raise PackageError(
        "CU_FRAME_RANGE",
        f"ELF.text+{pc:#x}",
        f"[{start},{start + length}) outside Frame [0,{self.frame_bytes})",
      )
    end = start + length
    cursor = start
    hit: list[dict[str, Any]] = []
    for r in self.regions:
      r_lo = int(r["offset"])
      r_hi = r_lo + int(r["size_bytes"])
      if r_hi <= cursor:
        continue
      if r_lo > cursor:
        break
      hit.append(r)
      cursor = min(r_hi, end)
      if cursor == end:
        return hit
    raise PackageError(
      "CU_FRAME_RANGE",
      f"ELF.text+{pc:#x}",
      f"[{start},{end}) touches unallocated Frame padding at {cursor}",
    )

  def active_views(self, start: int, length: int, pc: int, *, write: bool) -> frozenset[int]:
    end = start + length
    matched = frozenset(
      idx
      for idx, v in enumerate(self.views)
      if (v["writable"] if write else v["readable"])
      and int(v["pc_begin"]) <= pc < int(v["pc_end"])
      and int(v["offset"]) <= start
      and end <= int(v["offset"]) + int(v["byte_length"])
    )
    if not matched:
      kind = "write" if write else "read"
      raise PackageError(
        "CU_VIEW_ACCESS",
        f"ELF.text+{pc:#x}",
        f"{kind} [{start},{end}) lacks an active authorizing view",
      )
    return matched

  def check_epoch_entries(
    self, pc: int, memory: V4Memory, before_enter: Callable[[int, int, int], None]
  ) -> None:
    """Trigger epoch entry on pc >= epoch.begin (cannot be bypassed by forward bne)."""
    for epoch in self.epochs:
      if pc >= epoch.begin and not epoch.entered:
        before_enter(epoch.start, epoch.end, pc)
        epoch.enter(memory, pc)

  def backedge(self, header_pc: int, pc: int) -> None:
    for epoch in self.epochs:
      if header_pc < epoch.begin <= pc:
        _reject(pc, "loop re-enters a retired input lifetime")

  def inbound(self, start: int, end: int, pc: int) -> None:
    for epoch in self.epochs:
      if pc >= epoch.begin and epoch.overlaps(start, end):
        _reject(pc, "MOVE into retired input")

  def load(self, start: int, end: int, op: str, pc: int, seq: int) -> None:
    for epoch in self.epochs:
      if epoch.overlaps(start, end):
        epoch.record(start, end, op, pc, seq)

  def store_input_region(self, start: int, end: int, op: str, pc: int, seq: int) -> bool:
    """Authorize stores overlapping input-kind region(s) only inside entered repurpose epochs."""
    # Compute sub-intervals of [start, end) that fall in input-kind regions.
    input_spans: list[tuple[int, int]] = []
    for r in self.regions:
      if r["kind"] != "input":
        continue
      lo = max(start, int(r["offset"]))
      hi = min(end, int(r["offset"]) + int(r["size_bytes"]))
      if lo < hi:
        input_spans.append((lo, hi))
    if not input_spans:
      return True
    for lo, hi in input_spans:
      cursor = lo
      for epoch in self.epochs:
        if not epoch.entered or pc < epoch.begin or not epoch.overlaps(lo, hi):
          continue
        if epoch.start <= cursor < epoch.end:
          epoch.record(lo, hi, op, pc, seq)
          cursor = min(hi, epoch.end)
          if cursor == hi:
            break
      if cursor != hi:
        return False
    return True
