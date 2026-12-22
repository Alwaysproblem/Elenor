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

import functools
import json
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
_RE_DISASM_LINE = re.compile(
  r"^(?P<addr>\s*[0-9a-f]+:\s+)(?P<word>[0-9a-f]{8})(?P<gap>\s+)"
  r"(?P<mnem>[A-Za-z0-9_.]+)(?P<op_gap>\s+)(?P<ops>.*)$"
)
_SYSTEM_OPCODE = 0x73
_CSR_FUNCT3 = frozenset({1, 2, 3, 5, 6, 7})
_PROTOCOL_DIR = Path(__file__).resolve().parents[1] / "protocol"
_SCRIPTS_LIB_DIR = Path(__file__).resolve().parent / "lib"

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


@functools.lru_cache(maxsize=1)
def nexus_csr_names() -> dict[int, str]:
  """Load allocator-backed Nexus/CU CSR address -> friendly name map (zero handwritten addresses).

  Reads the pure-JSON allocator-pinned files (`cn_layout.json`, `cu_carriers_known_vectors_v1.json`,
  `cu_operation_known_vectors_v2.json`) and cross-checks against `scripts/lib/cu_carriers.py`
  (`allocate()` + `operation_address()`) whenever PyYAML is importable.
  """
  mapping: dict[int, str] = {}

  def _put(addr: int, name: str) -> None:
    prev = mapping.get(addr)
    if prev is not None and prev != name:
      raise RuntimeError(f"conflicting Nexus CSR allocation at 0x{addr:03x}: {prev!r} vs {name!r}")
    mapping[addr] = name

  layout = json.loads((_PROTOCOL_DIR / "generated/cn_layout.json").read_text(encoding="utf-8"))
  for row in layout["csr"]:
    _put(int(row["address"]), str(row["name"]))

  v1 = json.loads((_PROTOCOL_DIR / "cu_carriers_known_vectors_v1.json").read_text(encoding="utf-8"))
  for name, raw_addr in v1["expected_addresses"].items():
    _put(int(str(raw_addr), 0), str(name))

  v2 = json.loads((_PROTOCOL_DIR / "cu_operation_known_vectors_v2.json").read_text(encoding="utf-8"))
  _put(int(v2["address"]), str(v2["csr"]))

  try:
    import yaml  # noqa: F401
  except ImportError:
    return mapping

  lib_str = str(_SCRIPTS_LIB_DIR)
  if lib_str not in sys.path:
    sys.path.insert(0, lib_str)
  import cu_carriers

  alloc_csrs, _ = cu_carriers.allocate()
  alloc_map = {int(r["address"]): str(r["name"]) for r in alloc_csrs}
  alloc_map[int(cu_carriers.operation_address())] = str(cu_carriers.OPERATION_CSR)
  if alloc_map != mapping:
    raise RuntimeError(f"Nexus CSR JSON pins drifted from cu_carriers allocator: {mapping} != {alloc_map}")
  return mapping


def _annotate_nexus_csr_line(stripped: str, csr_map: dict[int, str]) -> str | None:
  """Substitute raw 0x7xx operand on a SYSTEM CSR line strictly after the mnemonic."""
  m = _RE_DISASM_LINE.match(stripped)
  if m is None:
    return None
  word = int(m["word"], 16)
  if (word & 0x7F) != _SYSTEM_OPCODE or ((word >> 12) & 0x7) not in _CSR_FUNCT3:
    return None
  csr_addr = (word >> 20) & 0xFFF
  friendly = csr_map.get(csr_addr)
  if friendly is None:
    return None
  ops = m["ops"]
  if friendly in ops:
    return None
  pat = re.compile(rf"\b(?:0x0*{csr_addr:x}|{csr_addr})\b", re.IGNORECASE)
  new_ops, count = pat.subn(friendly, ops, count=1)
  if count == 0:
    new_ops = ops
  return f"{m['addr']}{m['word']}{m['gap']}{m['mnem']}{m['op_gap']}{new_ops}  # csr=0x{csr_addr:03x}"


def complete(text: str) -> str:
  """Decode Zvt ``<unknown>`` words and annotate Nexus/CU CSR operands; leave other lines unchanged."""
  csr_map = nexus_csr_names()
  lines = []
  for line in text.splitlines(keepends=True):
    stripped = line.rstrip("\r\n")
    eol = line[len(stripped) :]
    match = _RE_LINE.match(stripped)
    mnemonic = zvt_mnemonic(int(match["word"], 16)) if match else None
    if match is not None and mnemonic is not None:
      body = match["addr"] + match["word"] + match["gap"] + mnemonic + match["rest"]
      lines.append(body + eol)
      continue
    csr_body = _annotate_nexus_csr_line(stripped, csr_map)
    if csr_body is not None:
      lines.append(csr_body + eol)
      continue
    lines.append(line)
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
