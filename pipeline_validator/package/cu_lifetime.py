"""One linked path through the Task's physical Frame, before W1 relocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NoReturn

from .binding_ir import PackageError

if TYPE_CHECKING:
  from .cu_progress import Memory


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
