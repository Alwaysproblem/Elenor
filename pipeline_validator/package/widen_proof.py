"""Prove the T038 two-input BF16 add over a controlled, linked RVV instruction stream."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NoReturn

from .instruction_coverage import InstructionCoverageError, decode_form

_LIFECYCLE = (
  ("nexus.mfe.submit", 0),
  ("nexus.event.wait", 0),
  ("nexus.mfe.submit", 1),
  ("nexus.event.wait", 1),
  ("nexus.phase.signal", 0),
  ("nexus.mfe.submit", 2),
  ("nexus.event.wait", 2),
  ("nexus.phase.signal", 1),
  ("nexus.task.ret", 0),
)
_STRIPE = (
  "vle16.v",
  "vle16.v",
  "vsetivli",
  "vzext.vf2",
  "vzext.vf2",
  "vsll.vi",
  "vsll.vi",
  "vfadd.vv",
  "vsetivli",
  "vfncvtbf16.f.f.w",
  "vse16.v",
)


def _fail(pc: int, detail: str) -> NoReturn:
  raise InstructionCoverageError("WIDEN_DATAFLOW", f"{pc:#x}: {detail}")


def _rd(word: int) -> int:
  return (word >> 7) & 31


def _rs1(word: int) -> int:
  return (word >> 15) & 31


def _rs2(word: int) -> int:
  return (word >> 20) & 31


def _check_stripe(ops: list[int], vl: int, pc: int) -> None:
  x, b, wide, zx, zb, sx, sb, add, small, narrow, store = ops
  # Both configurations have VLMAX=8 on the 128-bit target. Never rely on AVL saturation.
  if (wide >> 20, _rs1(wide), small >> 20, _rs1(small)) != (0xCD1, vl, 0xCC8, vl):
    _fail(pc, "expected e32,m2 then e16,m1 with unchanged VL")
  # Each stripe is a closed expression. Give every temporary a separate physical group,
  # including the upper half of each m2 pair, and consume each result exactly once.
  occupied = 0
  for word in (x, b, narrow, zx, zb, sx, sb, add):
    reg = _rd(word)
    pair = word in (zx, zb, sx, sb, add)
    mask = (3 if pair else 1) << reg
    if (pair and reg & 1) or occupied & mask:
      _fail(pc, f"unaligned or overlapping vector group v{reg}")
    occupied |= mask
  for load, extend, shift in ((x, zx, sx), (b, zb, sb)):
    if _rs2(extend) != _rd(load) or _rs2(shift) != _rd(extend):
      _fail(pc, "broken load -> zero extension -> shift chain")
  if (_rs2(add), _rs1(add)) != (_rd(sx), _rd(sb)):
    _fail(pc, "vfadd must consume both shifted inputs in order")
  if _rs2(narrow) != _rd(add) or _rd(store) != _rd(narrow):
    _fail(pc, "broken add -> narrow -> store chain")


def prove_widen(words: Sequence[int], report: dict[str, Any]) -> None:
  """Summarize each disjoint countdown loop once, without unrolling its dynamic iterations."""
  helpers = report["reachable_helper_sequence"]
  if (
    report["unreachable_words"]
    or tuple((h["csr"], h["operand"]) for h in helpers) != _LIFECYCLE
    or any((words[h["offset"] // 4] >> 12) & 7 != 5 for h in helpers)
  ):
    _fail(0, "expected a complete, reachable two-input add lifecycle with immediate helpers")
  wait, release, publish = (helpers[i]["offset"] for i in (3, 4, 5))
  loops = {loop["header_offset"]: loop["trip_count"] for loop in report["loops"]}
  # Register values are (coefficient of entry a0, byte offset). Only self-increments
  # are allowed inside a loop, so the difference over one body is invariant.
  regs = {0: (0, 0), 10: (1, 0)}
  before: dict[int, tuple[int, int]] = {}
  pointers: set[int] = set()
  bases: list[int] = []
  stripe: list[int] = []
  delivered = vl = trip = start = 0
  for i, word in enumerate(words):
    pc = i * 4
    form = decode_form(word)
    rd, rs = _rd(word), _rs1(word)
    if pc in loops:
      if stripe or form != "vle16.v":
        _fail(pc, "loop must enter on a fresh stripe's first load")
      trip, start, before = loops[pc], delivered, regs.copy()
      pointers.clear()
    if form == "bne":
      span = delivered - start
      if stripe or not span:
        _fail(pc, "back edge crosses a partial stripe")
      for reg, (coeff, offset) in before.items():
        delta = regs[reg][1] - offset
        if reg in pointers and delta != span:
          _fail(pc, f"x{reg} advances by {delta}, expected {span} bytes per iteration")
        regs[reg] = (coeff, offset + trip * delta)
      delivered = start + trip * span
      trip = 0
      continue
    if word & 0x7F == 0x73:
      if (pc == release and len(stripe) != 2) or (pc != release and stripe):
        _fail(pc, "phase 0 must follow both final loads; no other helper inside a stripe")
      continue
    if form in ("lui", "addi", "add"):
      if trip and (form != "addi" or rd != rs):
        _fail(pc, "loop permits only self-increments")
      if not rd:
        continue
      if form == "lui":
        regs[rd] = (0, word & 0xFFFFF000)
      else:
        if rs not in regs or (form == "add" and _rs2(word) not in regs):
          _fail(pc, "unknown scalar operand")
        a, b = regs[rs]
        c, d = regs[_rs2(word)] if form == "add" else (0, ((word >> 20) ^ 0x800) - 0x800)
        regs[rd] = (a + c, b + d)
      continue
    if not wait < pc < publish:
      _fail(pc, "vector work outside the input-wait/output-submit window")
    if form == "vsetivli":
      if rd:
        _fail(pc, "VL configuration must not clobber a scalar register")
      if not stripe:
        if trip or word >> 20 != 0xCC8 or not 1 <= rs <= 8:
          _fail(pc, "stripe entry requires e16,m1,ta,ma with VL in 1..8")
        vl = rs
        continue
    if not vl or form != _STRIPE[len(stripe)]:
      _fail(pc, f"expected configured {_STRIPE[len(stripe)]}, got {form}")
    if form in ("vle16.v", "vse16.v"):
      role = len(stripe) if form == "vle16.v" else 2
      if role < 2 and pc > release:
        _fail(pc, "input load after phase 0")
      if rs not in regs or regs[rs][0] != 1:
        _fail(pc, f"x{rs} is not a proven Frame address")
      offset = regs[rs][1]
      if len(bases) == role:
        bases.append(offset)
      if offset != bases[role] + delivered:
        _fail(pc, "non-contiguous or repeated stripe address")
      if trip:
        pointers.add(rs)
    stripe.append(word)
    if form == "vse16.v":
      _check_stripe(stripe, vl, pc)
      delivered += 2 * vl
      stripe.clear()
  if not delivered or stripe or any(base < 0 or base % 2 or base + delivered > 1 << 32 for base in bases):
    _fail(0, "incomplete or invalid BF16 footprint")
  for i, base in enumerate(bases):
    if any(abs(other - base) < delivered for other in bases[:i]):
      _fail(0, "overlapping input or output ranges")
  report["widen_bytes"] = delivered
  report["widen_offsets"] = bases
