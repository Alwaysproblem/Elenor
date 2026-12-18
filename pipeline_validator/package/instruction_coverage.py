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
WIDEN_CLASS = "rvv.bf16_integer_widen"
WIDEN_FORMS = frozenset({"vzext.vf2", "vsll.vi"})
_WIDEN_EVIDENCE = [
  f"0x{x << 16:08x}" for x in (0, 0x8000, 1, 0x3F80, 0x7F81, 0xFFD2, 0x7F80, 0xFF80)
]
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
  ("vfmacc.vv", 0xFE00707F, 0xB2001057, _VEC),
  ("vfdiv.vv", 0xFE00707F, 0x82001057, _VEC),
  ("vfmax.vv", 0xFE00707F, 0x1A001057, _VEC),
  # vm=1; vs1 encodes the VF2 sub-op or the exact unsigned shift amount 16.
  ("vzext.vf2", 0xFE0FF07F, 0x4A032057, WIDEN_CLASS),
  ("vsll.vi", 0xFE0FF07F, 0x96083057, WIDEN_CLASS),
  ("vfncvtbf16.f.f.w", 0xFE0FF07F, 0x4A0E9057, _NARROW),
  ("vfncvtbf16.f.f.w.masked", 0xFE0FF07F, 0x480E9057, _NARROW),
)
FORM_CLASSES = {name: (cid,) for name, _, _, cid in _RULES}


class InstructionCoverageError(ValueError):
  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code, self.detail = code, detail


def require_widen_capability(table: Mapping[str, Any]) -> None:
  """The integer pair needs its own replayed T038 bit witnesses, not scalar ALU coverage."""
  rows = table.get("classes")
  matches = (
    [row for row in rows if isinstance(row, Mapping) and row.get("class_id") == WIDEN_CLASS]
    if isinstance(rows, list)
    else []
  )
  if (
    len(matches) != 1
    or matches[0].get("owner") != "T038"
    or matches[0].get("category") != "rvv_integer"
    or matches[0].get("status") != "READY"
    or matches[0].get("oracle_kind") != "BIT_ORACLE"
    or matches[0].get("evidence_bits") != _WIDEN_EVIDENCE
  ):
    raise InstructionCoverageError("INSTRUCTION_NOT_COVERED", f"missing or invalid {WIDEN_CLASS}")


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
  report, _ = _audit(exec_text, table, entry_offset=None, require_terminal=False)
  return report


def _audit(
  exec_text: bytes, table: Mapping[str, Any], *, entry_offset: int | None, require_terminal: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
  if not exec_text or len(exec_text) % 4:
    raise InstructionCoverageError("INSTRUCTION_NOT_COVERED", "expected nonempty, aligned RV32 text")
  rows = table.get("classes")
  if not isinstance(rows, Sequence):
    raise InstructionCoverageError("INSTRUCTION_NOT_COVERED", "missing oracle classes")
  by_id = {
    row["class_id"]: row
    for row in rows
    if isinstance(row, Mapping) and isinstance(row.get("class_id"), str)
  }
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
  report = {
    "instruction_count": len(words),
    "forms": dict(sorted(counts.items())),
    "classes": dict(sorted(classes.items())),
    "helper_sequence": seq,
  }
  widen = WIDEN_CLASS in classes
  if not widen and entry_offset is None:
    return report, {}
  if widen:
    require_widen_capability(table)
  loops = _controlled_loops(words, helpers, entry_offset or 0, require_terminal or widen)
  if widen:
    from .widen_proof import prove_widen

    prove_widen(words, loops)
  return report, loops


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


_GPR_WRITE_FORMS = frozenset({"lui", "addi", "add", "xor", "slli", "lhu", "vsetivli"})
_MAX_STATIC_TRIP = 4096


def audit_controlled_loops(
  exec_text: bytes,
  table: Mapping[str, Any],
  *,
  entry_offset: int = 0,
  require_terminal: bool = False,
) -> dict[str, Any]:
  """T-56 static audit of controlled RV32 text: straight-line lifecycle + bounded backward loops.

  Every instruction word in `exec_text` must pass `coverage_report` (full-segment whitelist).
  Dynamic execution counts (`effective_forms`) are accumulated strictly over the reachable range
  from `entry_offset` through the first `nexus.task.ret` terminator (inclusive), so unreachable
  instructions before `e_entry` or after `nexus.task.ret` contribute zero dynamic executions.
  Loop-unmodified GPR constants are soundly preserved across non-overlapping bounded loops.
  """
  _, loops = _audit(exec_text, table, entry_offset=entry_offset, require_terminal=require_terminal)
  return loops


def _controlled_loops(
  words: Sequence[int], helpers: Mapping[int, str], entry_offset: int, require_terminal: bool
) -> dict[str, Any]:
  text_bytes = 4 * len(words)
  if require_terminal and entry_offset != 0:
    raise InstructionCoverageError(
      "ENTRY_MISMATCH",
      f"rvv_frame entry_offset {entry_offset:#x} must be 0",
    )
  if entry_offset < 0 or entry_offset >= text_bytes or entry_offset % 4:
    raise InstructionCoverageError(
      "UNCONTROLLED_CONTROL_FLOW",
      f"entry_offset {entry_offset:#x} outside 4-byte aligned text [0, {text_bytes:#x})",
    )
  start_idx = entry_offset // 4
  ret_idx: int | None = None
  for i in range(start_idx, len(words)):
    wi = words[i]
    if wi & 0x7F == 0x73 and helpers.get(wi >> 20) == "nexus.task.ret":
      ret_idx = i
      break
  if ret_idx is not None:
    end_idx = ret_idx + 1
  elif require_terminal:
    raise InstructionCoverageError(
      "UNCONTROLLED_CONTROL_FLOW",
      f"no reachable nexus.task.ret from entry_offset {entry_offset:#x}",
    )
  else:
    end_idx = len(words)

  raw_loops: list[tuple[int, int, int]] = []
  prev_branch_pc = -1
  stop_pc = 4 * end_idx
  for i, w in enumerate(words):
    if w & 0x707F == 0x1063:
      pc = 4 * i
      rs1 = (w >> 15) & 31
      rs2 = (w >> 20) & 31
      delta = _branch_delta(w)
      target = pc + delta
      if rs2 != 0 or rs1 == 0 or delta >= 0 or target < 0 or target >= pc or target % 4:
        raise InstructionCoverageError(
          "UNCONTROLLED_CONTROL_FLOW",
          f"{pc:#x}: branch must be backward `bne reg, x0, header` (rs1=x{rs1}, rs2=x{rs2}, delta={delta})",
        )
      if target <= prev_branch_pc:
        raise InstructionCoverageError(
          "UNCONTROLLED_CONTROL_FLOW",
          f"{pc:#x}: overlapping/nested loop [{target:#x}, {pc:#x}] "
          f"crosses prior branch {prev_branch_pc:#x}",
        )
      prev_branch_pc = pc
      if start_idx <= i < end_idx:
        if target < entry_offset:
          raise InstructionCoverageError(
            "UNCONTROLLED_CONTROL_FLOW",
            f"{pc:#x}: loop target {target:#x} precedes entry_offset {entry_offset:#x}",
          )
        raw_loops.append((target, pc, rs1))
      elif i >= end_idx and target < stop_pc:
        raise InstructionCoverageError(
          "UNCONTROLLED_CONTROL_FLOW",
          f"{pc:#x}: unreachable tail branch target {target:#x} enters reachable prefix < {stop_pc:#x}",
        )

  header_to_loop = {target: (target, branch_pc, reg) for target, branch_pc, reg in raw_loops}
  branch_to_loop = {branch_pc: (target, branch_pc, reg) for target, branch_pc, reg in raw_loops}
  clobbered_by_header: dict[int, set[int]] = {}
  for target, branch_pc, _loop_reg in raw_loops:
    clobbered: set[int] = set()
    for j in range(target // 4, branch_pc // 4 + 1):
      wj = words[j]
      if wj & 0x7F == 0x73:
        continue
      rd_j = (wj >> 7) & 31
      if rd_j and decode_form(wj) in _GPR_WRITE_FORMS:
        clobbered.add(rd_j)
    clobbered_by_header[target] = clobbered

  pre_header_const: dict[int, dict[int, int]] = {}
  const: dict[int, int] = {0: 0}
  for i in range(start_idx, end_idx):
    w = words[i]
    pc = 4 * i
    if pc in header_to_loop:
      pre_header_const[pc] = dict(const)
      for reg_clob in clobbered_by_header[pc]:
        const.pop(reg_clob, None)
      const[0] = 0
    if w & 0x7F == 0x73:
      continue
    form = decode_form(w)
    if form == "bne":
      loop_target = branch_to_loop[pc][0]
      killed = clobbered_by_header[loop_target]
      const = {0: 0, **{r: v for r, v in pre_header_const[loop_target].items() if r not in killed}}
      continue
    rd = (w >> 7) & 31
    rs = (w >> 15) & 31
    if rd and form in _GPR_WRITE_FORMS:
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

  loops: list[dict[str, int]] = []
  pc_mult = [0] * len(words)
  for i in range(start_idx, end_idx):
    pc_mult[i] = 1
  for target, branch_pc, loop_reg in raw_loops:
    init_u32 = pre_header_const.get(target, {}).get(loop_reg)
    if init_u32 is None:
      raise InstructionCoverageError(
        "UNCONTROLLED_CONTROL_FLOW",
        f"{branch_pc:#x}: loop counter x{loop_reg} has no statically known entry constant at {target:#x}",
      )
    trip = (init_u32 ^ 0x80000000) - 0x80000000
    if not 1 <= trip <= _MAX_STATIC_TRIP:
      raise InstructionCoverageError(
        "UNCONTROLLED_CONTROL_FLOW",
        f"{branch_pc:#x}: loop trip count {trip} at {target:#x} is outside [1, {_MAX_STATIC_TRIP}]",
      )
    dec_count = 0
    for j in range(target // 4, branch_pc // 4):
      wj = words[j]
      pc_j = 4 * j
      if wj & 0x7F == 0x73:
        raise InstructionCoverageError(
          "HELPER_IN_BRANCH",
          f"{pc_j:#x}: lifecycle helper CSR inside loop [{target:#x}, {branch_pc:#x}] violates T-56",
        )
      form_j = decode_form(wj)
      rd_j = (wj >> 7) & 31
      if form_j in _GPR_WRITE_FORMS and rd_j == loop_reg:
        rs1_j = (wj >> 15) & 31
        imm_j = ((wj >> 20) ^ 0x800) - 0x800
        if form_j == "addi" and rs1_j == loop_reg and imm_j == -1:
          dec_count += 1
        else:
          raise InstructionCoverageError(
            "UNCONTROLLED_CONTROL_FLOW",
            f"{pc_j:#x}: loop counter x{loop_reg} clobbered by {form_j} "
            f"inside [{target:#x}, {branch_pc:#x}]",
          )
    if dec_count != 1:
      raise InstructionCoverageError(
        "UNCONTROLLED_CONTROL_FLOW",
        f"{branch_pc:#x}: loop counter x{loop_reg} decremented {dec_count} time(s) (expected 1)",
      )
    loops.append({"header_offset": target, "branch_offset": branch_pc, "trip_count": trip})
    for j in range(target // 4, branch_pc // 4 + 1):
      pc_mult[j] = trip

  effective: Counter[str] = Counter()
  reachable_helpers: list[dict[str, Any]] = []
  for i in range(start_idx, end_idx):
    w = words[i]
    if w & 0x7F == 0x73 and (name := helpers.get(w >> 20)) is not None:
      form = f"helper:{name}"
      reachable_helpers.append({"offset": 4 * i, "csr": name, "operand": (w >> 15) & 31})
    else:
      decoded = decode_form(w)
      assert decoded is not None
      form = decoded
    effective[form] += pc_mult[i]
  return {
    "loops": loops,
    "effective_forms": dict(sorted(effective.items())),
    "effective_instruction_count": sum(effective.values()),
    "reachable_range": [4 * start_idx, 4 * end_idx],
    "unreachable_words": len(words) - (end_idx - start_idx),
    "reachable_helper_sequence": reachable_helpers,
  }


def verify_widen_counts(report: Mapping[str, Any], kernel: Mapping[str, Any]) -> None:
  """Bind the proven, contiguous dynamic footprint to the declared Frame moves and add shape."""
  if WIDEN_FORMS.isdisjoint(report["effective_forms"]):
    return
  size = report["widen_bytes"]
  offsets = report["widen_offsets"]
  inputs, outputs = kernel.get("ins", ()), kernel.get("outs", ())
  if (
    kernel.get("kernel_id") not in ("K-RVV-ADD", "K-RVV-ADD-TAIL")
    or len(inputs) != 2
    or len(outputs) != 1
  ):
    raise InstructionCoverageError("WIDEN_DATAFLOW", "integer widening requires two-input RVV add")
  moves = []
  for i, view in enumerate((*inputs, *outputs)):
    if (
      view.get("shape") != [size // 2]
      or view.get("dtype") != "bf16"
      or view.get("layout") != "contiguous"
    ):
      raise InstructionCoverageError("WIDEN_DATAFLOW", f"view {i} must cover exactly {size} BF16 bytes")
    moves.append(
      {
        "index": i,
        "direction": "l2_to_frame" if i < 2 else "frame_to_l2",
        "handle": view["handle"],
        "bytes": size,
        "slot_offset": 0,
        "frame_offset": offsets[i],
      }
    )
  if kernel.get("launch_descriptors") != moves:
    raise InstructionCoverageError("WIDEN_DATAFLOW", "linked footprint differs from launch descriptors")


def verify_recurrence_fp_ops(loop_report: Mapping[str, Any], kernel: Mapping[str, Any]) -> None:
  """Verify statically proven per-step FP ops on recurrence/scan kernels (rejects KV byte-copy)."""
  rb = kernel.get("recurrence_bounds")
  if not isinstance(rb, Mapping):
    return
  steps = int(kernel["ins"][0]["shape"][0])
  eff = loop_report["effective_forms"]
  for op_form, per_step in rb["fp_ops_per_step"].items():
    want = steps * int(per_step)
    got = int(eff.get(op_form, 0))
    if got != want:
      raise InstructionCoverageError(
        "RECURRENCE_FP_COUNT_MISMATCH",
        f"recurrence requires {want} dynamic {op_form} op(s) ({steps} steps * {per_step}/step), "
        f"static loop audit found {got}",
      )


V4_MAX_PATHS = 64
V4_MAX_LOOP_ITERATIONS = 4096
V4_MAX_TOTAL_STEPS = 16384
_V4_GPR_WRITE_FORMS = frozenset({"lui", "addi", "add", "xor", "slli", "lhu", "vsetivli", "msettn"})
_V4_DEFAULT_PARENTS = frozenset({"vtzero", "vtfmm.alt.tvv", "vtmv.v.t"})


def require_v4_widen_capability(table_path: Path | None = None) -> None:
  """Verify the T038 bit-oracle capability table before permitting v4 integer widening."""
  from .binding_ir import H, PackageError, contract

  path = (
    table_path
    if table_path is not None
    else H / contract()["binding_manifest"]["rvv"]["instruction_coverage"]["table_path"]
  )
  try:
    table = json.loads(path.read_bytes())
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), str(exc)) from exc
  if not isinstance(table, dict):
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), "expected a capability object")
  try:
    require_widen_capability(table)
  except InstructionCoverageError as exc:
    raise PackageError(exc.code, str(path), exc.detail) from exc


def audit_v4_cfg(
  words: Sequence[int],
  forms: Sequence[str],
  *,
  single_instance: bool,
  select_form: str = "nexus.cu.chain.select",
  parent_forms: frozenset[str] = _V4_DEFAULT_PARENTS,
) -> dict[str, Any]:
  """Static v4 CFG audit: reducible forward bne + well-parenthesized bounded countdown loops."""
  from .binding_ir import PackageError

  def _fail_cfg(code: str, pc: int, detail: str) -> None:
    raise PackageError(code, f"ELF.text+{pc:#x}", detail)

  n_words = len(words)
  if not n_words or len(forms) != n_words:
    _fail_cfg("CU_TERMINATOR", 0, "empty or mismatched v4 instruction stream")

  ret_count = 0
  for i, op in enumerate(forms):
    pc = 4 * i
    if op == select_form:
      if single_instance:
        _fail_cfg("CU_N1_SELECTOR_FORBIDDEN", pc, "N=1 forbids nexus.cu.chain.select")
      if i + 1 >= n_words or forms[i + 1] not in parent_forms:
        _fail_cfg("CU_SELECT_PENDING", pc, "selector must immediately precede a matrix parent")
    elif op == "nexus.task.ret":
      ret_count += 1
      rs = (words[i] >> 15) & 31
      if rs != 0:
        _fail_cfg("CU_TERMINATOR", pc, "nexus.task.ret operand must be zero")

  if forms[-1] != "nexus.task.ret" or ret_count != 1:
    _fail_cfg("CU_TERMINATOR", 4 * (n_words - 1), "exactly one terminal instruction, at the end")

  back_loops: list[tuple[int, int, int]] = []
  seen_headers: set[int] = set()
  seen_tails: set[int] = set()
  forward_branches: dict[int, int] = {}

  for i, op in enumerate(forms):
    if op != "bne":
      continue
    w = words[i]
    pc = 4 * i
    delta = _branch_delta(w)
    if delta % 4 or delta == 0:
      _fail_cfg("CU_UNPROVED_CONTROL_FLOW", pc, f"invalid bne displacement {delta}")
    target = i + delta // 4
    if not 0 <= target < n_words:
      _fail_cfg("CU_UNPROVED_CONTROL_FLOW", pc, f"branch target {4 * target:#x} outside text")
    if target > 0 and forms[target - 1] == select_form:
      _fail_cfg(
        "CU_UNPROVED_CONTROL_FLOW",
        pc,
        f"branch target {4 * target:#x} jumps between SELECT and matrix parent",
      )
    rs1 = (w >> 15) & 31
    rs2 = (w >> 20) & 31
    if delta < 0:
      if rs2 != 0 or rs1 in (0, 2):
        _fail_cfg("CU_UNPROVED_CONTROL_FLOW", pc, "backward bne must be countdown `bne reg, x0, header`")
      if target in seen_headers or i in seen_tails:
        _fail_cfg("CU_UNPROVED_CONTROL_FLOW", pc, "duplicate loop header or backedge")
      seen_headers.add(target)
      seen_tails.add(i)
      back_loops.append((target, i, rs1))
    else:
      forward_branches[i] = target

  # Well-parenthesized nesting with distinct counter registers (Blocker 6).
  ordered_loops = sorted(back_loops, key=lambda x: x[0])
  for idx_a, (h1, t1, r1) in enumerate(ordered_loops):
    for h2, t2, r2 in ordered_loops[idx_a + 1 :]:
      if t1 < h2:
        continue
      if h1 < h2 < t2 < t1:
        if r1 == r2:
          _fail_cfg(
            "CU_UNPROVED_CONTROL_FLOW",
            4 * t2,
            f"nested loop reuses outer counter register x{r1}",
          )
        continue
      _fail_cfg(
        "CU_UNPROVED_CONTROL_FLOW",
        4 * t2,
        f"crossed/overlapping loops [{4 * h1:#x},{4 * t1:#x}] and [{4 * h2:#x},{4 * t2:#x}]",
      )

  # Forward branches cannot enter loop interior from outside or exit past its backedge.
  for src, dst in forward_branches.items():
    for h, t, _ in ordered_loops:
      if src < h and h < dst <= t:
        _fail_cfg(
          "CU_UNPROVED_CONTROL_FLOW",
          4 * src,
          f"forward branch enters loop interior [{4 * h:#x},{4 * t:#x}] at {4 * dst:#x}",
        )
      if h <= src < t and dst > t:
        _fail_cfg(
          "CU_UNPROVED_CONTROL_FLOW",
          4 * src,
          f"forward branch exits loop [{4 * h:#x},{4 * t:#x}] past backedge to {4 * dst:#x}",
        )

  # Exact-once decrement per intra-loop path from header to tail (Blocker 6).
  for h, t, reg in ordered_loops:
    dec_word = (0xFFF << 20) | (reg << 15) | (reg << 7) | 0x13
    dec_sites: set[int] = set()
    for j in range(h, t):
      op_j = forms[j]
      if op_j in _V4_GPR_WRITE_FORMS and ((words[j] >> 7) & 31) == reg:
        if words[j] != dec_word:
          _fail_cfg(
            "CU_UNPROVED_CONTROL_FLOW",
            4 * j,
            f"loop counter x{reg} modified by non-decrement {op_j}",
          )
        dec_sites.add(j)

    # Forward-DAG DP over [h, t]: propagate reachable decrement counts capped at 2.
    forward_targets = set(forward_branches.values())
    reach: list[set[int]] = [set() for _ in range(t - h + 1)]
    reach[0].add(0)
    for j in range(h, t):
      cur = reach[j - h]
      if not cur:
        continue
      nxt_counts = {min(2, c + (1 if j in dec_sites else 0)) for c in cur}
      if j in forward_branches:
        dst = forward_branches[j]
        # Recognize trivial unconditional skip: `addi r, x0, nonzero; bne r, x0, dst`.
        unconditional = False
        w_j = words[j]
        b_rs1 = (w_j >> 15) & 31
        b_rs2 = (w_j >> 20) & 31
        if (
          j > h
          and j not in forward_targets
          and b_rs2 == 0
          and b_rs1 != 0
          and forms[j - 1] == "addi"
          and ((words[j - 1] >> 7) & 31) == b_rs1
          and ((words[j - 1] >> 15) & 31) == 0
          and (((words[j - 1] >> 20) ^ 0x800) - 0x800) != 0
        ):
          unconditional = True
        reach[dst - h].update(nxt_counts)
        if not unconditional:
          reach[j + 1 - h].update(nxt_counts)
      else:
        reach[j + 1 - h].update(nxt_counts)

    if reach[t - h] != {1}:
      _fail_cfg(
        "CU_UNPROVED_CONTROL_FLOW",
        4 * t,
        f"countdown counter x{reg} must decrement exactly once per loop path (got {sorted(reach[t - h])})",
      )

  return {
    "loops": {h: (t, reg) for h, t, reg in ordered_loops},
    "forward_branches": forward_branches,
  }
