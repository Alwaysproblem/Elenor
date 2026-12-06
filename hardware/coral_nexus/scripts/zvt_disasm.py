"""Complete CoralNPU Zvt (VME) mnemonics in an ``llvm-objdump -d`` listing.

Neither ``llvm-objdump`` decodes the Zvt instructions: not the stock Debian LLVM 19 of the builder
image, not the pinned ``toolchain_coralnpu_v2`` LLVM 20. Both print ``<unknown>``, because the kernels
emit these instructions as raw words (``kernels/library/vme_zvt.inc``). This filter maps each such
32-bit word back to the mnemonic and operands of the upstream assembler definitions in
``coralnpu-compiler/llvm-project-0001-add-zvt-support.patch`` (``RISCVInstrInfoZvt.td``): every fixed
field below is one ``let Inst{hi-lo} = bits`` line of that patch, copied, never invented.

  configuration, opcode 0x57 / funct3 111   msetmtype, msetmtypei, msettn, msettm, msettk
  tile moves, opcode 0x57 / funct3 110      vtmv.v.t, vtmv.t.v, vtzero, vtdiscard
  tile memory, LOAD-FP 0x07 / STORE-FP 0x27, mew = 1, width = 111
                                            vtle8, vtle16, vtle32, vtle64, vtse8, vtse16, vtse32, vtse64
  matrix multiply, opcode 0x77 / funct6 111100
                                            vtmmu.tvv, vtmms.tvv, vtfmm.tvv, vtfmm.alt.tvv

That is the whole ``DecoderNamespace = "Zvt"`` of the patch. The kernels use ``msetmtype`` /
``msettn`` / ``vtzero`` / ``vtmv.v.t`` / ``vtfmm.alt.tvv``; the rest are decoded the same way, so a
listing never shows ``<unknown>`` for a Zvt word. The build audit recognises five of them with its own
matchers (``scripts/lib/vme_kernel_build.py``); its ``vtmv.v.t`` matcher keeps vd[4] at 0, this filter
takes the whole vd field.

Usage::

  llvm-objdump -d image.elf | python hardware/coral_nexus/scripts/zvt_disasm.py
  python hardware/coral_nexus/scripts/zvt_disasm.py objdump.txt
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

ABI = (
  "zero",
  "ra",
  "sp",
  "gp",
  "tp",
  "t0",
  "t1",
  "t2",
  "s0",
  "s1",
  "a0",
  "a1",
  "a2",
  "a3",
  "a4",
  "a5",
  "a6",
  "a7",
  "s2",
  "s3",
  "s4",
  "s5",
  "s6",
  "s7",
  "s8",
  "s9",
  "s10",
  "s11",
  "t3",
  "t4",
  "t5",
  "t6",
)
_OP_V, _OP_VE = 0b1010111, 0b1110111
_LOAD_FP, _STORE_FP = 0b0000111, 0b0100111
_OPMVX, _OPCFG = 0b110, 0b111

_RE_LINE = re.compile(r"^(?P<addr>\s*[0-9a-f]+:\s+)(?P<word>[0-9a-f]{8})(?P<gap>\s+)<unknown>(?P<rest>.*)$")

Form = tuple[str, tuple[int, int], Callable[[int], str] | None]


def _fixed(*fields: tuple[int, int, int]) -> tuple[int, int]:
  """Mask and value of the fixed ``(hi, lo, bits)`` fields of one instruction."""
  mask = value = 0
  for hi, lo, bits in fields:
    width = hi - lo + 1
    if bits >> width:
      raise ValueError(f"{bits:#b} does not fit Inst{{{hi}-{lo}}}")
    mask |= ((1 << width) - 1) << lo
    value |= bits << lo
  return mask, value


def _gpr(word: int, hi: int = 19, lo: int = 15) -> str:
  return ABI[(word >> lo) & 31]


def _vreg(word: int, hi: int, lo: int) -> str:
  return f"v{(word >> lo) & 31}"


def _tile(word: int) -> str:
  return f"mt{(word >> 8) & 0xF}"


def _mset_single(name: str, rs2: int) -> Form:
  return (
    name,
    _fixed((31, 25, 0b1000100), (24, 20, rs2), (14, 12, _OPCFG), (6, 0, _OP_V)),
    lambda word: f"{_gpr(word, 11, 7)}, {_gpr(word)}",
  )


def _matmul(name: str, funct3: int, alt: int) -> Form:
  return (
    name,
    _fixed((31, 26, 0b111100), (25, 25, 1), (14, 12, funct3), (7, 7, alt), (6, 0, _OP_VE)),
    lambda word: f"{_tile(word)}, {_vreg(word, 24, 20)}, {_vreg(word, 19, 15)}",
  )


def _tile_mem(name: str, nf: int, opcode: int) -> Form:
  return (
    name,
    _fixed(
      (31, 29, nf), (28, 28, 1), (27, 26, 0), (25, 25, 1), (14, 12, 0b111), (11, 7, 0), (6, 0, opcode)
    ),
    lambda word: f"{_gpr(word, 24, 20)}, ({_gpr(word)})",
  )


_FORMS: tuple[Form, ...] = (
  (
    "msetmtype",
    _fixed((31, 25, 0b1000010), (11, 7, 0), (14, 12, _OPCFG), (6, 0, _OP_V)),
    lambda word: f"{_gpr(word)}, {_gpr(word, 24, 20)}",
  ),
  (
    "msetmtypei",
    _fixed(
      (31, 29, 0b100),
      (27, 25, 0b100),
      (22, 20, 0b100),
      (19, 17, 0),
      (14, 12, _OPCFG),
      (11, 7, 0),
      (6, 0, _OP_V),
    ),
    lambda word: f"{(word >> 15) & 3}, {(word >> 23) & 3}, {(word >> 28) & 1}",
  ),
  _mset_single("msettn", 0),
  _mset_single("msettm", 1),
  _mset_single("msettk", 2),
  (
    "vtmv.v.t",
    _fixed((31, 26, 0b010000), (25, 25, 1), (24, 20, 0b11111), (14, 12, _OPMVX), (6, 0, _OP_V)),
    lambda word: f"{_vreg(word, 11, 7)}, {_gpr(word)}",
  ),
  (
    "vtmv.t.v",
    _fixed((31, 26, 0b010111), (25, 25, 1), (11, 7, 0), (14, 12, _OPMVX), (6, 0, _OP_V)),
    lambda word: f"{_gpr(word)}, {_vreg(word, 24, 20)}",
  ),
  (
    "vtzero",
    _fixed(
      (31, 26, 0b010000),
      (25, 25, 1),
      (24, 20, 0b11110),
      (19, 15, 0),
      (14, 12, _OPMVX),
      (7, 7, 0),
      (6, 0, _OP_V),
    ),
    _tile,
  ),
  (
    "vtdiscard",
    _fixed(
      (31, 26, 0b010000),
      (25, 25, 1),
      (24, 20, 0b11100),
      (19, 15, 0),
      (14, 12, _OPMVX),
      (11, 7, 0),
      (6, 0, _OP_V),
    ),
    None,
  ),
  *(
    _matmul(name, funct3, alt)
    for name, funct3, alt in (
      ("vtmmu.tvv", 0b000, 0),
      ("vtmms.tvv", 0b000, 1),
      ("vtfmm.tvv", 0b001, 0),
      ("vtfmm.alt.tvv", 0b001, 1),
    )
  ),
  *(
    _tile_mem(name, nf, opcode)
    for nf, width in enumerate((8, 16, 32, 64))
    for name, opcode in ((f"vtle{width}", _LOAD_FP), (f"vtse{width}", _STORE_FP))
  ),
)


def zvt_mnemonic(word: int) -> str | None:
  """The Zvt mnemonic and operands of one 32-bit word, or None when the word is not a Zvt instruction."""
  for name, (mask, value), operands in _FORMS:
    if word & mask == value:
      return name if operands is None else f"{name} {operands(word)}"
  return None


def complete(text: str) -> str:
  """Replace every ``<unknown>`` that is a known Zvt word; return every other line unchanged."""
  lines = []
  for line in text.splitlines(keepends=True):
    stripped = line.rstrip("\r\n")
    match = _RE_LINE.match(stripped)
    mnemonic = zvt_mnemonic(int(match["word"], 16)) if match else None
    if match is None or mnemonic is None:
      lines.append(line)
      continue
    body = match["addr"] + match["word"] + match["gap"] + mnemonic + match["rest"]
    lines.append(body + line[len(stripped) :])
  return "".join(lines)


def main(argv: list[str] | None = None) -> int:
  """Filter stdin, or the one file named on the command line; 2 on a usage error."""
  args = sys.argv[1:] if argv is None else argv
  if len(args) > 1:
    print("usage: zvt_disasm.py [OBJDUMP_TEXT]", file=sys.stderr)
    return 2
  text = sys.stdin.read() if not args else Path(args[0]).read_text(encoding="utf-8")
  sys.stdout.write(complete(text))
  return 0


if __name__ == "__main__":
  sys.exit(main())
