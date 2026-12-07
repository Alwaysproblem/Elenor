"""C049 audit of linked RV32 text, shared by the builder and read-only Loader.

Only the exact instruction forms used by the controlled RVV templates are admissible. Opcode
recognition alone does not grant coverage: the independent oracle class must also be READY.
"""

from __future__ import annotations

import json
import struct
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

LAYOUT_PATH = Path(__file__).resolve().parents[2] / "hardware/coral_nexus/protocol/generated/cn_layout.json"
HELPER_CLASS = "nexus.scalar_ctl_helpers"
_ALU = "rv32i.alu_and_shifts"
_VEC = "rvv.fp32_vector_ieee_and_flags"
_MEM = "rvv.unit_stride_memory"
_NARROW = "rvv.bf16_narrow_rne_and_widen_fma"
# (form, mask, encoding, class). For unit-stride memory, bits 24:20 must be 0:
# whole-register/mask/fault-only-first transfers are NOT ordinary loads/stores.
# For narrowing, vs1 is a sub-opcode (11101), not a register operand.
_RULES = (
  ("lui", 0x0000007F, 0x00000037, _ALU),
  ("addi", 0x0000707F, 0x00000013, _ALU),
  ("add", 0xFE00707F, 0x00000033, _ALU),
  ("xor", 0xFE00707F, 0x00004033, _ALU),
  ("slli", 0xFE00707F, 0x00001013, _ALU),
  ("bne", 0x0000707F, 0x00001063, "rv32i.branch_jump"),
  ("lhu", 0x0000707F, 0x00005003, "rv32i.l1_load_store_ext"),
  ("sh", 0x0000707F, 0x00001023, "rv32i.l1_load_store_ext"),
  ("sw", 0x0000707F, 0x00002023, "rv32i.l1_load_store_ext"),
  ("vsetivli", 0xC000707F, 0xC0007057, "rvv.vsetivli_config"),
  ("vle16.v", 0xFFF0707F, 0x02005007, _MEM),
  ("vle32.v", 0xFFF0707F, 0x02006007, _MEM),
  ("vse16.v", 0xFFF0707F, 0x02005027, _MEM),
  ("vse16.v.masked", 0xFFF0707F, 0x00005027, _MEM),
  ("vfadd.vv", 0xFE00707F, 0x02001057, _VEC),
  ("vfsub.vv", 0xFE00707F, 0x0A001057, _VEC),
  ("vfmul.vv", 0xFE00707F, 0x92001057, _VEC),
  ("vfdiv.vv", 0xFE00707F, 0x82001057, _VEC),
  ("vfmax.vv", 0xFE00707F, 0x1A001057, _VEC),
  ("vfncvtbf16.f.f.w", 0xFE0FF07F, 0x4A0E9057, _NARROW),
  ("vfncvtbf16.f.f.w.masked", 0xFE0FF07F, 0x480E9057, _NARROW),
)
FORM_CLASSES = {name: (cid,) for name, _, _, cid in _RULES}


class InstructionCoverageError(ValueError):
  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code, self.detail = code, detail


def decode_form(word: int) -> str | None:
  for name, mask, bits, _ in _RULES:
    if word & mask == bits:
      if name == "vsetivli" and (word >> 20) & 0x3FF not in (0xC8, 0xD0, 0xD1):
        return None  # e16,m1 / e32,m1 / e32,m2, tail-agnostic and mask-agnostic
      return name
  return None


def _branch_delta(word: int) -> int:
  imm = (
    ((word >> 31) << 12)
    | (((word >> 7) & 1) << 11)
    | (((word >> 25) & 63) << 5)
    | (((word >> 8) & 15) << 1)
  )
  return (imm ^ 4096) - 4096


def coverage_report(exec_text: bytes, table: Mapping[str, Any]) -> dict[str, Any]:
  if not exec_text or len(exec_text) % 4:
    raise InstructionCoverageError("INSTRUCTION_NOT_COVERED", "expected nonempty, aligned RV32 text")
  by_id = {row["class_id"]: row for row in table["classes"]}
  csr_names = by_id.get(HELPER_CLASS, {}).get("csr_names", ())
  layout = json.loads(LAYOUT_PATH.read_text())
  helpers = {x["address"]: x["name"] for x in layout["csr"] if x["name"] in csr_names}
  counts: Counter[str] = Counter()
  classes: Counter[str] = Counter()
  seq = []
  const: dict[int, int] = {0: 0}
  joins = set()
  words = [w for (w,) in struct.iter_unpack("<I", exec_text)]
  for i, w in enumerate(words):
    if w & 0x707F == 0x1063:
      target = i * 4 + _branch_delta(w)
      if target % 4 or not 0 <= target < len(exec_text):
        raise InstructionCoverageError(
          "INSTRUCTION_NOT_COVERED", f"{4 * i:#x}: branch outside aligned text"
        )
      joins.add(target)
  for i, w in enumerate(words):
    pc = i * 4
    rd = (w >> 7) & 31
    rs = (w >> 15) & 31
    if pc in joins:
      const = {0: 0}
    if w & 0x7F == 0x73 and (name := helpers.get(w >> 20)) is not None:
      op = (w >> 12) & 7
      value = rs if op == 5 else const.get(rs) if op == 1 else None
      if (
        rd
        or value is None
        or (name == "nexus.phase.signal" and value not in (0, 1))
        or (name == "nexus.task.ret" and value != 0)
      ):
        raise InstructionCoverageError("HELPER_CARRIER_FORM", f"{pc:#x}: invalid {name} carrier or operand")
      form = f"helper:{name}"
      cid = HELPER_CLASS
      seq.append({"offset": pc, "csr": name, "operand": value})
    else:
      decoded = decode_form(w)
      if decoded is None:
        raise InstructionCoverageError("INSTRUCTION_NOT_COVERED", f"{pc:#x}: unmodelled word {w:08x}")
      form = decoded
      cid = FORM_CLASSES[form][0]
      if form == "bne":
        const = {0: 0}
      if rd and form in ("lui", "addi", "add", "xor", "slli", "lhu", "vsetivli"):
        a = const.get(rs)
        b = const.get((w >> 20) & 31)
        val = None
        if form == "lui":
          val = w & 0xFFFFF000
        elif form == "addi" and a is not None:
          val = a + (((w >> 20) ^ 0x800) - 0x800)
        elif form == "add" and a is not None and b is not None:
          val = a + b
        elif form == "slli" and a is not None:
          val = a << ((w >> 20) & 31)
        if val is None:
          const.pop(rd, None)
        else:
          const[rd] = val & 0xFFFFFFFF
    row = by_id.get(cid, {})
    if row.get("oracle_kind") not in ("ISA_REF", "BIT_ORACLE", "BOTH") or row.get("status") not in (
      "READY",
      "READY_VIA_NEXUS_EXTEND",
    ):
      raise InstructionCoverageError(
        "INSTRUCTION_NOT_COVERED", f"{pc:#x}: {form} has no ready oracle ({cid})"
      )
    counts[form] += 1
    classes[cid] += 1
  return {
    "instruction_count": len(words),
    "forms": dict(sorted(counts.items())),
    "classes": dict(sorted(classes.items())),
    "helper_sequence": seq,
  }


def verify_helper_sequence(report: Mapping[str, Any], helpers: Sequence[Mapping[str, Any]]) -> None:
  """The executable's index/phase/code and order must be exactly the declared table's."""
  actual = [(h["csr"], h["operand"]) for h in report["helper_sequence"]]
  declared = [(h["csr"], next(iter(h["params"].values()))) for h in helpers]
  if actual != declared:
    raise InstructionCoverageError("HELPER_CARRIER_FORM", "linked helper operations disagree with binding")


def audit_text(
  exec_text: bytes, table: Mapping[str, Any], *, helpers: Sequence[Mapping[str, Any]] | None = None
) -> int:
  report = coverage_report(exec_text, table)
  if helpers is not None:
    verify_helper_sequence(report, helpers)
  return int(report["instruction_count"])
