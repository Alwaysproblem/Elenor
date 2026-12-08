"""C052 library-wide resource re-verification, T-32 source-node mapping and round-trip closure.

All capacity thresholds are injected from the collection manifest (`cs1_reference.yaml`
`slot_parameters`) and cross-checked against the target config (`cs1_c2.yaml`), W4 memory
constraints, and the sealed W5 contract — nothing is hardcoded here.

Reports (`resource_verification_report.json` and `source_node_mapping_report.json`) are written
strictly into the caller's `--out` (`$EVIDENCE`) directory, never into the source tree.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

LIB = Path(__file__).resolve().parent
SCRIPTS = LIB.parent
H = LIB.parents[1]
REPO = H.parents[1]
for _p in (str(LIB), str(SCRIPTS), str(REPO)):
  if _p not in sys.path:
    sys.path.insert(0, _p)

import measure_kernel as mk  # noqa: E402
import scalar_kernel_build as scalar  # noqa: E402
import vme_kernel_build as vme  # noqa: E402
import zvt_disasm  # noqa: E402

from pipeline_validator.compiled_program import parse_compiled_program  # noqa: E402
from pipeline_validator.config import HardwareConfig, SimConfig  # noqa: E402
from pipeline_validator.cosim.program_prepare import load_program_release  # noqa: E402
from pipeline_validator.cosim.program_service import ProgramImage  # noqa: E402
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding  # noqa: E402
from pipeline_validator.package import (  # noqa: E402
  binding_ir,
  load_file,
  seal,
  verify_image,
)
from pipeline_validator.package.instruction_coverage import (  # noqa: E402
  LAYOUT_PATH,
  decode_form,
)
from pipeline_validator.package.seal import _elf_layout, _elf_symbols  # noqa: E402
from pipeline_validator.package.slot_freeze import verify_slot_freeze  # noqa: E402
from pipeline_validator.runtime.program_table import (  # noqa: E402
  ProgramResidencyManager,
  ResidencyError,
  ResidencyStorage,
)

MeasureError = mk.MeasureError

# Contract-required G3 compute families: the 4 VME tensor families realize contract `matmul` +
# conv/QK/AV; the 11 RVV families realize add/relu/pow/reduce_sum/rope/packing/softmax/
# softmax_online/norm/recurrence/scan; gather/scatter are deferred to C055/C056 (MFE indexed).
G3_VME_FAMILIES = ("matmul_kblock", "conv_im2col", "qk_transpose", "av_product")
G3_RVV_FAMILIES = (
  "add",
  "relu",
  "pow",
  "reduce_sum",
  "rope",
  "packing",
  "softmax",
  "softmax_online",
  "norm",
  "recurrence",
  "scan",
)
G3_COMPUTE_FAMILIES = (*G3_VME_FAMILIES, *G3_RVV_FAMILIES)
DEFERRED_MFE_FAMILIES = frozenset({"gather", "scatter"})

_RE_OBJDUMP_SYM = re.compile(r"^([0-9a-f]+)\s+<([^>]+)>:$", re.M)
_RE_OBJDUMP_INSN = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+", re.M)
_RA, _SP, _A0 = 1, 2, 10


def _task_ret_csr() -> int:
  layout = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
  for entry in layout["csr"]:
    if entry["name"] == "nexus.task.ret":
      return int(entry["address"])
  raise MeasureError("BAD_CONSTRAINTS", "nexus.task.ret missing from cn_layout.json")


def _sha_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
  return _sha_bytes(path.read_bytes())


def _w4_bank_geometry(config: Mapping[str, Any]) -> tuple[int, int]:
  bp = scalar.bank_proof(dict(config), 0)
  return int(bp["banks"]), int(bp["stripe_round_bytes"])


def _independent_target(config: Mapping[str, Any]) -> dict[str, int]:
  params = json.loads((H / "configs/params.d/upstream_coralnpu.json").read_text(encoding="utf-8"))["params"]
  vlen = next(int(p["value"]) for p in params if p["name"] == "rvv_vlen_bits")
  return {
    "rvv_vlen": vlen,
    "context_count": int(config["constraints"]["context_count"]),
    "tensor_input_bytes": 2,
    "accumulator_bytes": 4,
    "tensor_output_bytes": 2,
  }


def _toolchain() -> Path:
  tool = mk.TOOLCHAIN
  if not (tool / "riscv64-unknown-elf-readelf").is_file() or not (tool / "llvm-objdump").is_file():
    raise MeasureError("NO_TOOLCHAIN", f"pinned rv32 toolchain tools missing in {tool}")
  return tool


# ---------------------------------------------------------------------------------------------------
# Pre-build authored validation (fast fail before compiling 31 kernels)
# ---------------------------------------------------------------------------------------------------
def validate_collection_manifest(
  collection_path: Path, doc: Mapping[str, Any], config: Mapping[str, Any]
) -> dict[str, Any]:
  """Validate cs1_reference closure structure, family completeness and injected slot_parameters."""
  for key in (
    "target",
    "required_families",
    "variants",
    "bindings",
    "slot_parameters",
    "scalar_foundation",
    "deferred_families",
    "source_node_map",
  ):
    if key not in doc:
      raise MeasureError("MISSING_FIELD", f"{collection_path.name}: missing {key}")

  if doc["target"] != config.get("name"):
    raise MeasureError("TARGET_MISMATCH", f"collection target {doc['target']!r} != {config.get('name')!r}")

  # 1. Family closure: 15 G3 compute families x [full, tail] + G2 scalar foundation + C055/C056 deferred
  req_fams = list(doc["required_families"])
  if set(req_fams) != set(G3_COMPUTE_FAMILIES) or len(req_fams) != len(G3_COMPUTE_FAMILIES):
    missing = sorted(set(G3_COMPUTE_FAMILIES) - set(req_fams))
    extra = sorted(set(req_fams) - set(G3_COMPUTE_FAMILIES))
    raise MeasureError("MISSING_FAMILY", f"required_families drift: missing={missing}, extra={extra}")
  if list(doc["variants"]) != ["full", "tail"]:
    raise MeasureError("BAD_COLLECTION", f"variants must be ['full', 'tail'], got {doc['variants']!r}")

  # Validate deferred_families boundary (gather/scatter -> C055/C056, never claimed as G2/G3 compute)
  deferred_rows = doc["deferred_families"]
  if not isinstance(deferred_rows, list):
    raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", "deferred_families must be a list")
  deferred_names: set[str] = set()
  for row in deferred_rows:
    if not isinstance(row, Mapping):
      raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", repr(row))
    fam = str(row.get("family", ""))
    if fam not in DEFERRED_MFE_FAMILIES:
      raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", f"unexpected deferred family {fam!r}")
    if list(row.get("owner_cards", ())) != ["C055", "C056"] or row.get("status") != "deferred_to_g4":
      raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", f"{fam}: must be deferred_to_g4 owned by C055/C056")
    deferred_names.add(fam)
  if deferred_names != DEFERRED_MFE_FAMILIES:
    raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", f"must defer exactly {sorted(DEFERRED_MFE_FAMILIES)}")

  # Cross-check against sealed W5 contract required_kernel_families
  contract_fams = set(binding_ir.contract()["binding_manifest"]["required_kernel_families"])
  active_contract_equiv = set(G3_RVV_FAMILIES) | {"matmul"}
  uncovered = contract_fams - (active_contract_equiv | deferred_names)
  if uncovered:
    raise MeasureError("MISSING_FAMILY", f"contract families uncovered by closure: {sorted(uncovered)}")

  # Validate compute bindings via shared vme.collection_rows
  frame_rows = vme.collection_rows(collection_path, launch_rule=None)
  for row in frame_rows:
    if row["family"] in DEFERRED_MFE_FAMILIES:
      raise MeasureError("DEFERRED_BOUNDARY_MISMATCH", f"{row['family']} cannot be claimed in bindings")

  # Validate G2 scalar control foundation section
  sf = doc["scalar_foundation"]
  if not isinstance(sf, Mapping) or list(sf.get("required_families", ())) != ["scalar"]:
    raise MeasureError("MISSING_FAMILY", "scalar_foundation must require ['scalar']")
  sf_rows = sf.get("bindings")
  if not isinstance(sf_rows, list) or not sf_rows:
    raise MeasureError("MISSING_FAMILY", "scalar_foundation.bindings must include G2 scalar foundation")
  base = collection_path.parent
  resolved_scalar: list[dict[str, Any]] = []
  seen_scalar_ids: set[str] = set()
  for row in sf_rows:
    for key in ("kernel", "binding", "source", "library", "kernel_id", "family", "variant", "class"):
      if key not in row:
        raise MeasureError("BAD_COLLECTION", f"scalar_foundation row lacks {key}")
    if row["family"] != "scalar" or row["class"] != "scalar":
      raise MeasureError("REGISTRATION_MISMATCH", f"scalar_foundation row {row['kernel']!r} not scalar")
    if row["kernel_id"] == "K-SCALAR-ADD7" and row["variant"] != "base":
      raise MeasureError(
        "VARIANT_MISMATCH",
        f"K-SCALAR-ADD7: scalar foundation variant must be 'base', got {row['variant']!r}",
      )
    reg = binding_ir.kernel_registration(row["kernel_id"])
    if reg is None or reg.get("class") != "scalar":
      raise MeasureError("UNREGISTERED_KERNEL", str(row["kernel_id"]))
    bpath = base / row["binding"]
    spath = H / "kernels/library" / row["source"]
    ldir = H / "kernels/library" / row["library"]
    if not bpath.is_file():
      raise MeasureError("BAD_COLLECTION", f"scalar_foundation binding missing for {row['kernel']}")
    if not spath.is_file():
      raise MeasureError("NO_SOURCE", f"scalar_foundation source {spath} is absent")
    if not ldir.is_dir():
      raise MeasureError("NO_SOURCE", f"scalar_foundation library {ldir} is absent")
    seen_scalar_ids.add(row["kernel_id"])
    resolved_scalar.append(
      {
        **row,
        "binding_path": bpath,
        "source_path": spath,
        "library_dir": ldir,
        "registration": reg,
      }
    )
  if "K-SCALAR-ADD7" not in seen_scalar_ids:
    raise MeasureError("MISSING_FAMILY", "scalar_foundation must include K-SCALAR-ADD7 (G2 baseline)")

  # 2. Validate injected slot_parameters against config constraints + W4 + contract slot map
  sp = doc["slot_parameters"]
  if not isinstance(sp, Mapping):
    raise MeasureError("BAD_COLLECTION", "slot_parameters must be a mapping")
  c = config["constraints"]
  l1_banks, stripe_round = _w4_bank_geometry(config)
  want_sp = {
    "program_slots": int(c["program_slots"]),
    "itcm_origin": mk.ITCM_ORIGIN,
    "itcm_bytes": int(c["itcm_bytes"]),
    "text_bytes_per_slot": int(c["itcm_bytes"]) // int(c["program_slots"]),
    "dtcm_origin": mk.DTCM_ORIGIN,
    "dtcm_bytes": int(c["dtcm_bytes"]),
    "data_bytes_per_slot": int(c["dtcm_bytes"]) // int(c["program_slots"]),
    "context_count": int(c["context_count"]),
    "l1_banks": l1_banks,
    "stripe_round_bytes": stripe_round,
    "user_spm_per_bank": int(c["user_spm_per_bank"]),
    "system_reserved_spm_per_bank": int(c["system_reserved_spm_per_bank"]),
  }
  for key, want_val in want_sp.items():
    if sp.get(key) != want_val or type(sp.get(key)) is not int:
      raise MeasureError(
        "TARGET_MISMATCH", f"slot_parameters.{key}={sp.get(key)!r} != target {want_val!r}"
      )
  contract_ids = binding_ir.slot_program_id_map()
  slot_map = sp.get("slot_map")
  if not isinstance(slot_map, Mapping) or set(slot_map) != {"A", "B"}:
    raise MeasureError("BAD_COLLECTION", "slot_parameters.slot_map must define slots A and B")
  for idx, slot_name in enumerate(("A", "B")):
    srow = slot_map[slot_name]
    want_row = {
      "program_id": int(contract_ids[slot_name]),
      "text_base": mk.ITCM_ORIGIN + idx * want_sp["text_bytes_per_slot"],
      "text_bytes_per_slot": want_sp["text_bytes_per_slot"],
      "data_base": mk.DTCM_ORIGIN + idx * want_sp["data_bytes_per_slot"],
      "data_bytes_per_slot": want_sp["data_bytes_per_slot"],
    }
    if not isinstance(srow, Mapping) or dict(srow) != want_row:
      raise MeasureError("TARGET_MISMATCH", f"slot_parameters.slot_map.{slot_name} disagrees with target")
  if not isinstance(sp.get("library_upper_bounds"), Mapping):
    raise MeasureError("MISSING_FIELD", "slot_parameters.library_upper_bounds")

  # 3. Validate source_node_map presence & bijection with the 31 kernels
  smap = doc["source_node_map"]
  if not isinstance(smap, Mapping):
    raise MeasureError("SOURCE_NODE_MAP_MISMATCH", "source_node_map must be a mapping")
  all_rows = [*frame_rows, *resolved_scalar]
  if len(smap) != len(all_rows):
    raise MeasureError(
      "SOURCE_NODE_MAP_MISMATCH", f"source_node_map has {len(smap)} entries, expected {len(all_rows)}"
    )
  by_kernel = {entry.get("kernel"): (sn, entry) for sn, entry in smap.items() if isinstance(entry, Mapping)}
  if set(by_kernel) != {r["kernel"] for r in all_rows}:
    raise MeasureError("SOURCE_NODE_MAP_MISMATCH", "source_node_map kernels do not match collection")

  return {
    "frame_rows": frame_rows,
    "scalar_rows": resolved_scalar,
    "all_rows": all_rows,
    "slot_parameters": dict(sp),
  }


# ---------------------------------------------------------------------------------------------------
# Static ELF / readelf / objdump call-graph & T-32 symbol verification
# ---------------------------------------------------------------------------------------------------
def _branch_delta_words(word: int) -> int:
  imm = (
    (((word >> 31) & 1) << 12)
    | (((word >> 7) & 1) << 11)
    | (((word >> 25) & 0x3F) << 5)
    | (((word >> 8) & 0xF) << 1)
  )
  if imm & 4096:
    imm -= 8192
  return imm // 4


def _decode_supported_insn(
  word: int, pc: int, task_ret_csr: int
) -> tuple[str, tuple[int, ...], tuple[int, ...], bool, int, bool, int | None] | None:
  """Exact closed-set operand decoder for RV32I/Zicsr, RVV, and Zvt (VME) templates.

  Returns ``(kind, xreads, xwrites, is_cond_branch, branch_delta_words, is_task_ret, mem_base_reg)``
  or ``None`` for calls/jumps, 16-bit instructions, or any unrecognized encoding (fail-closed).
  """
  if (word & 0x3) != 0x3:
    return None
  opcode = word & 0x7F
  if opcode in (0x6F, 0x67):  # jal / jalr forbidden in leaf/controlled templates
    return None
  rd = (word >> 7) & 31
  f3 = (word >> 12) & 7
  rs1 = (word >> 15) & 31
  rs2 = (word >> 20) & 31

  form = decode_form(word)
  if form is not None:
    if form == "lui":
      return (form, (), (rd,), False, 0, False, None)
    if form in ("addi", "slli"):
      return (form, (rs1,), (rd,), False, 0, False, None)
    if form in ("add", "xor"):
      return (form, (rs1, rs2), (rd,), False, 0, False, None)
    if form == "bne":
      return (form, (rs1, rs2), (), True, _branch_delta_words(word), False, None)
    if form == "lhu":
      return (form, (rs1,), (rd,), False, 0, False, rs1)
    if form in ("sh", "sw"):
      return (form, (rs1, rs2), (), False, 0, False, rs1)
    if form == "vsetivli":
      return (form, (), (rd,), False, 0, False, None)
    if form in ("vle16.v", "vle32.v", "vse16.v", "vse16.v.masked"):
      return (form, (rs1,), (), False, 0, False, rs1)
    return (form, (), (), False, 0, False, None)

  # VME templates also emit vsetivli with e16/e32 vtype encodings outside the RVV subset mask
  if opcode == 0x57 and f3 == 7 and (word >> 30) == 3:
    return ("vsetivli", (), (rd,), False, 0, False, None)

  # Zvt (VME) encodings from upstream RISCVInstrInfoZvt.td via zvt_disasm._FORMS
  for zname, (zmask, zval), _ in zvt_disasm._FORMS:
    if (word & zmask) == zval:
      if zname == "msetmtype":
        return (zname, (rs1, rs2), (), False, 0, False, None)
      if zname == "msetmtypei":
        return (zname, (), (), False, 0, False, None)
      if zname in ("msettn", "msettm", "msettk"):
        return (zname, (rs1,), (rd,), False, 0, False, None)
      if zname in ("vtmv.v.t", "vtmv.t.v"):
        return (zname, (rs1,), (), False, 0, False, None)
      if zname in (
        "vtzero",
        "vtdiscard",
        "vtmmu.tvv",
        "vtmms.tvv",
        "vtfmm.tvv",
        "vtfmm.alt.tvv",
      ):
        return (zname, (), (), False, 0, False, None)
      if zname.startswith(("vtle", "vtse")):
        return (zname, (rs1, rs2), (), False, 0, False, rs1)

  try:
    ins = scalar.decode(word, pc, allow_branch=True, allow_isa_subset=True)
  except MeasureError:
    return None
  kind = str(ins["kind"])
  xreads = tuple(int(r) for r in ins["xreads"])
  xwrites = tuple(int(r) for r in ins["xwrites"])
  is_br = kind == "beq"
  br_delta = int(ins["imm"]) // 4 if is_br else 0
  is_ret = kind == "csr" and int(ins["csr"]) == task_ret_csr
  mem_base = int(ins["rs1"]) if kind in ("lw", "sw", "lb", "lbu", "lh", "lhu") else None
  return (kind, xreads, xwrites, is_br, br_delta, is_ret, mem_base)


def _prove_zero_stack_and_spill(words: list[int], elf_path: Path) -> int:
  """Operand-aware closed-set decode + CFG must-a0-derived dataflow proof for zero stack/spill.

  Fails closed with ``STACK_BOUND_UNPROVEN`` on:
    - any call/indirect jump (jal/jalr), compressed 16-bit word, or unrecognized encoding;
    - any instruction that reads OR writes ra (x1) or sp (x2);
    - any instruction that overwrites the launch Frame base register a0 (x10);
    - any branch targeting outside executable text;
    - any memory load/store whose base GPR is not proven a0-derived on every path from entry.
  """
  task_ret_csr = _task_ret_csr()
  n = len(words)
  decoded: list[tuple[str, tuple[int, ...], tuple[int, ...], bool, int, bool, int | None]] = []
  for idx, word in enumerate(words):
    pc = idx * 4
    ins = _decode_supported_insn(word, pc, task_ret_csr)
    if ins is None:
      raise MeasureError(
        "STACK_BOUND_UNPROVEN",
        f"{elf_path}@{pc:#x}: unsupported instruction or call/jump {word:#010x}",
      )
    kind, xreads, xwrites, is_br, br_delta, _is_ret, _mem_base = ins
    if any(r in (_RA, _SP) for r in (*xreads, *xwrites)):
      raise MeasureError(
        "STACK_BOUND_UNPROVEN",
        f"{elf_path}@{pc:#x}: {kind} accesses ra/sp (reads={xreads}, writes={xwrites})",
      )
    if _A0 in xwrites:
      raise MeasureError(
        "STACK_BOUND_UNPROVEN", f"{elf_path}@{pc:#x}: {kind} overwrites Frame base a0"
      )
    if is_br and not (0 <= idx + br_delta < n):
      raise MeasureError(
        "STACK_BOUND_UNPROVEN", f"{elf_path}@{pc:#x}: branch target outside executable text"
      )
    decoded.append(ins)

  # Forward CFG must-a0-derived fixed-point analysis (intersection at every join / loop header)
  in_must: list[set[int] | None] = [None] * n
  in_must[0] = {_A0}
  changed = True
  while changed:
    changed = False
    for idx, ins in enumerate(decoded):
      cur = in_must[idx]
      if cur is None:
        continue
      kind, xreads, xwrites, is_br, br_delta, is_ret, _mem_base = ins
      out_set = set(cur)
      for wr in xwrites:
        if wr == 0:
          continue
        if kind == "addi" and xreads[0] in cur:
          out_set.add(wr)
        elif kind == "add" and ((xreads[0] in cur) ^ (xreads[1] in cur)):
          out_set.add(wr)
        else:
          out_set.discard(wr)
      if is_ret:
        continue
      targets: list[int] = []
      if idx + 1 < n:
        targets.append(idx + 1)
      if is_br:
        targets.append(idx + br_delta)
      for tgt in targets:
        prev = in_must[tgt]
        upd = set(out_set) if prev is None else (prev & out_set)
        if prev is None or upd != prev:
          in_must[tgt] = upd
          changed = True

  mem_ops = 0
  for idx, ins in enumerate(decoded):
    kind, _xreads, _xwrites, _is_br, _br_delta, _is_ret, mem_base = ins
    if mem_base is None:
      continue
    cur = in_must[idx]
    if cur is None or mem_base not in cur:
      raise MeasureError(
        "STACK_BOUND_UNPROVEN",
        f"{elf_path}@{idx * 4:#x}: memory op {kind} base x{mem_base} is not proven a0-derived",
      )
    mem_ops += 1
  return mem_ops


def _audit_elf_static_resources(
  elf_path: Path,
  slot_name: str,
  expected_entry: int,
  expected_symbol: str,
  tool: Path,
) -> dict[str, Any]:
  """Re-measure one linked ELF using readelf, llvm-objdump, SHT_SYMTAB and operand-aware proof."""
  elf_path = elf_path.resolve()
  elf_bytes = elf_path.read_bytes()
  layout = _elf_layout(elf_bytes)
  text_base = int(layout["text_base"] or 0)
  text_bytes = int(layout["text_bytes"] or 0)
  text_offset = int(layout["text_offset"] or 0)
  entry_addr = int(layout["entry"] or 0)
  if entry_addr != expected_entry or text_base != expected_entry:
    raise MeasureError(
      "ENTRY_MISMATCH",
      f"{elf_path.name} slot {slot_name}: entry={entry_addr:#x} text_base={text_base:#x} "
      f"!= {expected_entry:#x}",
    )
  if text_bytes == 0 or text_bytes % 4 != 0:
    raise MeasureError("ELF_LAYOUT_MISMATCH", f"{elf_path}: text_bytes={text_bytes} not a 4B multiple")

  # 1. readelf -SW: prove zero static data / stack sections
  readelf_out = mk._run(
    [str(tool / "riscv64-unknown-elf-readelf"), "-SW", str(elf_path)], cwd=elf_path.parent
  )
  sec_table = scalar.section_table(readelf_out)
  static_data = sum(sec_table[name]["size"] for name in scalar.DATA_SECTIONS if name in sec_table)
  if static_data != 0 or int(layout["data_memsz"] or 0) != 0:
    raise MeasureError(
      "DATA_EXCEEDS_CAPACITY", f"{elf_path}: undeclared static data {static_data} B (expected 0)"
    )

  # 2. Operand-aware closed-set decode + CFG must-a0 memory base proof (zero stack/spill)
  exec_text = elf_bytes[text_offset : text_offset + text_bytes]
  words = [w for (w,) in struct.iter_unpack("<I", exec_text)]
  mem_ops = _prove_zero_stack_and_spill(words, elf_path)

  # 3. T-32 SHT_SYMTAB + llvm-objdump disassembly alignment
  syms, _sections = _elf_symbols(elf_bytes)
  for sym_name in (expected_symbol, "_start"):
    if sym_name not in syms or syms[sym_name]["value"] != expected_entry:
      raise MeasureError(
        "SOURCE_NODE_MAP_MISMATCH",
        f"{elf_path}: ELF symbol {sym_name!r} missing or not at entry {expected_entry:#x}",
      )
  dis = mk._run([str(tool / "llvm-objdump"), "-d", str(elf_path)], cwd=elf_path.parent)
  dis_syms = {name: int(addr, 16) for addr, name in _RE_OBJDUMP_SYM.findall(dis)}
  if dis_syms.get(expected_symbol) != expected_entry:
    raise MeasureError(
      "SOURCE_NODE_MAP_MISMATCH",
      f"{elf_path}: disassembly does not place <{expected_symbol}> at {expected_entry:#x}",
    )
  dis_insns = _RE_OBJDUMP_INSN.findall(dis)
  if len(dis_insns) != len(words):
    raise MeasureError(
      "SOURCE_NODE_MAP_MISMATCH",
      f"{elf_path}: disassembly decoded {len(dis_insns)} insns != {len(words)} words",
    )

  return {
    "elf_sha256": _sha_bytes(elf_bytes),
    "entry": entry_addr,
    "text_base": text_base,
    "text_bytes": text_bytes,
    "instruction_count": len(words),
    "static_data_bytes": 0,
    "stack_bytes": 0,
    "spill_bytes": 0,
    "call_instructions": 0,
    "sp_or_ra_accesses": 0,
    "memory_ops_proven_a0_relative": mem_ops,
    "entry_symbol": expected_symbol,
    "disassembly_verified": True,
  }


def _measure_slot_frame(
  compiled_path: Path,
  pkg_dict: Mapping[str, Any],
  freeze: Mapping[str, Any],
  row_class: str,
  config: Mapping[str, Any],
) -> tuple[int, int, list[int], int, dict[str, Any]]:
  """Read sealed compiled Arena layout (live range + compiled reserved_bytes + per_bank_bytes)
  and cross-check against package resource_manifest and published slot_freeze.json."""
  cp = parse_compiled_program(compiled_path.read_text(encoding="utf-8"))
  if not isinstance(cp.entry, ExecTileGroupTask) or len(cp.entry.role_bindings) != 1:
    raise MeasureError("CONTROL_PLANE_MISMATCH", f"{compiled_path}: expected 1-role group task")
  role = next(iter(cp.entry.role_bindings.values()))
  layout = role.tile_program.layout
  if layout is None or not layout.buffer_layouts:
    raise MeasureError("CONTROL_PLANE_MISMATCH", f"{compiled_path}: missing compiled Arena layout")
  live_bytes = max(int(b.arena_offset) + int(b.logical_bytes) for b in layout.buffer_layouts)
  reserved_bytes = int(layout.reserved_bytes)
  per_bank = [int(x) for x in layout.per_bank_bytes]
  bank_proof = scalar.bank_proof(dict(config), live_bytes, reserved_bytes=reserved_bytes)
  banks = int(bank_proof["banks"])
  stripe_round = int(bank_proof["stripe_round_bytes"])
  min_aligned = -(-live_bytes // stripe_round) * stripe_round
  if len(per_bank) != banks or sum(per_bank) != reserved_bytes:
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH",
      f"{compiled_path}: per_bank_bytes {per_bank} disagrees with reserved_bytes={reserved_bytes}",
    )
  if any(x != reserved_bytes // banks for x in per_bank):
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH",
      f"{compiled_path}: non-uniform striped per_bank_bytes {per_bank}",
    )

  # Cross-check package resource_manifest & declared scratch against compiled buffers
  (mk_entry,) = pkg_dict["binding_manifest"]["kernels"]
  rm = pkg_dict["resource_manifest"]
  frame_scratch = sum(int(s["bytes"]) for s in mk_entry.get("scratch", ()))
  if int(rm["static_data_bytes"]) != 0 or int(rm["stack_bytes"]) != 0:
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH", f"{compiled_path}: nonzero static_data/stack in resource_manifest"
    )
  expected_rm_scratch = frame_scratch if row_class == "rvv" else 0
  if int(rm["scratch_bytes"]) != expected_rm_scratch:
    raise MeasureError(
      "FRAME_RESERVATION_MISMATCH",
      f"{compiled_path}: resource_manifest.scratch_bytes={rm['scratch_bytes']} != {expected_rm_scratch}",
    )
  operand_ids = {
    v["actual_view"]
    for v in (*mk_entry.get("ins", ()), *mk_entry.get("outs", ()))
    if "actual_view" in v
  }
  if row_class in ("vme", "rvv"):
    compiled_scratch = sum(
      int(b.logical_bytes) for b in layout.buffer_layouts if b.buffer_id not in operand_ids
    )
    if compiled_scratch != frame_scratch:
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: declared scratch {frame_scratch} B != compiled scratch {compiled_scratch} B",
      )

  # Cross-check against published slot_freeze.json wherever frame / bank_capacity are present
  if "frame" in freeze:
    ff = freeze["frame"]
    got_live = ff.get("live_bytes_per_context")
    if int(got_live if got_live is not None else -1) != live_bytes:
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: freeze.frame.live_bytes_per_context={got_live} != {live_bytes}",
      )
    got_resv = ff.get("reservation_bytes_per_context")
    if int(got_resv if got_resv is not None else -1) != reserved_bytes:
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: freeze.frame.reservation_bytes_per_context={got_resv} "
        f"!= compiled reserved_bytes={reserved_bytes}",
      )
    if "reserved_bytes_per_context" in ff and int(ff["reserved_bytes_per_context"]) != reserved_bytes:
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: freeze.frame.reserved_bytes_per_context={ff['reserved_bytes_per_context']} "
        f"!= compiled reserved_bytes={reserved_bytes}",
      )
  if "resource_manifest" in freeze and "frame_reservation_bytes" in freeze["resource_manifest"]:
    frb = int(freeze["resource_manifest"]["frame_reservation_bytes"])
    if frb != reserved_bytes:
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: freeze.resource_manifest.frame_reservation_bytes={frb} != {reserved_bytes}",
      )
  if "bank_capacity" in freeze:
    bc = freeze["bank_capacity"]
    if (
      int(bc.get("frame_live_bytes_per_context", -1)) != live_bytes
      or int(bc.get("frame_reservation_bytes_per_context", -1)) != reserved_bytes
      or int(bc.get("worst_case_bytes_on_one_bank", -1))
      != int(bank_proof["worst_case_bytes_on_one_bank"])
    ):
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{compiled_path}: freeze.bank_capacity disagrees with compiled reserved_bytes={reserved_bytes}",
      )

  enriched_proof = {
    **bank_proof,
    "frame_min_aligned_bytes_per_context": min_aligned,
    "per_bank_bytes_per_context": per_bank[0],
  }
  return live_bytes, reserved_bytes, per_bank, frame_scratch, enriched_proof


def _physical_variant_for_package(
  mk_entry: Mapping[str, Any],
  row_class: str,
  family: str,
  target: Mapping[str, int],
) -> str:
  """Independently derive full/tail variant from a sealed package's views and mode_table."""
  if row_class == "scalar":
    if (
      mk_entry.get("kernel_id") == "K-SCALAR-ADD7"
      and mk_entry["ins"][0]["shape"] == [8]
      and mk_entry["outs"][0]["shape"] == [8]
    ):
      return "base"
    raise MeasureError("VARIANT_MISMATCH", f"scalar package {mk_entry.get('kernel_id')!r} shape drift")
  if row_class == "vme":
    mt = mk_entry.get("mode_table")
    m_dim = int(mk_entry["outs"][0]["shape"][0])
    if mt == "reference" and m_dim == 16:
      return "full"
    if mt == "c048_tm12" and 0 < m_dim < 16:
      return "tail"
    raise MeasureError(
      "VARIANT_MISMATCH", f"{mk_entry.get('kernel_id')}: mode_table={mt!r}, out_m={m_dim} invalid"
    )
  if row_class == "rvv":
    sigs = binding_ir.contract()["binding_manifest"]["rvv"]["signatures"]
    sig = sigs.get(family)
    if sig is None:
      raise MeasureError("VARIANT_MISMATCH", f"no RVV signature for family {family!r}")
    bound: dict[str, int] = {}
    for side in ("ins", "outs"):
      views = mk_entry[side]
      templates = sig[side]
      if len(views) != len(templates):
        raise MeasureError("VARIANT_MISMATCH", f"{family}: {side} count mismatch")
      for view, tmpl in zip(views, templates, strict=True):
        shape = view["shape"]
        if len(shape) != len(tmpl):
          raise MeasureError("VARIANT_MISMATCH", f"{family}: {side} rank mismatch")
        for dim, tok in zip(shape, tmpl, strict=True):
          if tok in ("N", "T"):
            if tok in bound and bound[tok] != int(dim):
              raise MeasureError("VARIANT_MISMATCH", f"{family}: inconsistent {tok}")
            bound[tok] = int(dim)
          elif int(dim) != int(tok):
            raise MeasureError("VARIANT_MISMATCH", f"{family}: fixed dim mismatch")
    n_val = bound.get("N", 0)
    vlmax = int(target["rvv_vlen"]) // (8 * int(target["tensor_input_bytes"]))
    if n_val <= 0:
      raise MeasureError("VARIANT_MISMATCH", f"{family}: non-positive N={n_val}")
    return "full" if n_val % vlmax == 0 else "tail"
  raise MeasureError("VARIANT_MISMATCH", f"unknown kernel class {row_class!r}")


# ---------------------------------------------------------------------------------------------------
# Post-build library closure verification + $EVIDENCE reports
# ---------------------------------------------------------------------------------------------------
def check_library_capacity(
  resource_entries: list[dict[str, Any]],
  slot_parameters: dict[str, Any],
) -> tuple[dict[str, int], int]:
  """Enforce per-slot ITCM/DTCM, cumulative 2-slot coexistence, and worst-case single-bank L1
  bounds strictly from the manifest-injected ``slot_parameters`` dictionary."""
  itcm_limit = int(slot_parameters["itcm_bytes"])
  dtcm_limit = int(slot_parameters["dtcm_bytes"])
  text_per_slot_limit = int(slot_parameters["text_bytes_per_slot"])
  data_per_slot_limit = int(slot_parameters["data_bytes_per_slot"])
  user_spm_limit = int(slot_parameters["user_spm_per_bank"])
  context_count = int(slot_parameters["context_count"])

  max_slot_a_text = 0
  max_slot_b_text = 0
  max_static_data = 0
  max_stack = 0
  max_spill = 0
  max_frame_scratch = 0
  max_frame_live = 0
  max_frame_resv = 0
  max_worst_1bank = 0

  for entry in resource_entries:
    kernel_name = str(entry["kernel"])
    slots = entry["slots"]
    a_text = int(slots["A"]["text_bytes"])
    b_text = int(slots["B"]["text_bytes"])
    if a_text != b_text:
      raise MeasureError("IMAGE_DIFFERS_BETWEEN_SLOTS", f"{kernel_name}: A={a_text} B != B={b_text} B")
    if a_text > text_per_slot_limit or b_text > text_per_slot_limit:
      raise MeasureError(
        "TEXT_EXCEEDS_CAPACITY",
        f"{kernel_name}: text_bytes={max(a_text, b_text)} > slot limit {text_per_slot_limit}",
      )
    max_slot_a_text = max(max_slot_a_text, a_text)
    max_slot_b_text = max(max_slot_b_text, b_text)

    for slot_name in ("A", "B"):
      sdata = (
        int(slots[slot_name]["static_data_bytes"])
        + int(slots[slot_name]["stack_bytes"])
        + int(slots[slot_name]["spill_bytes"])
      )
      if sdata > data_per_slot_limit:
        raise MeasureError(
          "DATA_EXCEEDS_CAPACITY",
          f"{kernel_name}/{slot_name}: data+stack+spill={sdata} > {data_per_slot_limit}",
        )

    bounds = entry["resource_bounds"]
    resv_per_ctx = int(bounds["frame_reservation_bytes_per_context"])
    worst_1bank = context_count * resv_per_ctx
    if worst_1bank > user_spm_limit:
      raise MeasureError(
        "BANK_CAPACITY",
        f"{kernel_name}: worst_case_bytes_on_one_bank={worst_1bank} > user_spm_per_bank={user_spm_limit}",
      )
    max_static_data = max(max_static_data, int(slots["A"]["static_data_bytes"]))
    max_stack = max(max_stack, int(slots["A"]["stack_bytes"]))
    max_spill = max(max_spill, int(slots["A"]["spill_bytes"]))
    max_frame_scratch = max(max_frame_scratch, int(bounds["frame_scratch_bytes"]))
    max_frame_live = max(max_frame_live, int(bounds["frame_live_bytes_per_context"]))
    max_frame_resv = max(max_frame_resv, resv_per_ctx)
    max_worst_1bank = max(max_worst_1bank, worst_1bank)

  cumulative_itcm = max_slot_a_text + max_slot_b_text
  if cumulative_itcm > itcm_limit:
    raise MeasureError(
      "TEXT_EXCEEDS_CAPACITY",
      f"cumulative 2-slot ITCM {max_slot_a_text} + {max_slot_b_text} > {itcm_limit}",
    )
  if 2 * (max_static_data + max_stack + max_spill) > dtcm_limit:
    raise MeasureError("DATA_EXCEEDS_CAPACITY", f"cumulative 2-slot DTCM exceeds {dtcm_limit}")

  measured_upper = {
    "max_text_bytes": max(max_slot_a_text, max_slot_b_text),
    "max_static_data_bytes": max_static_data,
    "max_stack_bytes": max_stack,
    "max_spill_bytes": max_spill,
    "max_frame_scratch_bytes": max_frame_scratch,
    "max_frame_live_bytes_per_context": max_frame_live,
    "max_frame_reservation_bytes_per_context": max_frame_resv,
    "max_worst_case_bytes_on_one_bank": max_worst_1bank,
  }
  if dict(slot_parameters["library_upper_bounds"]) != measured_upper:
    got_ub = dict(slot_parameters["library_upper_bounds"])
    raise MeasureError(
      "UPPER_BOUND_MISMATCH",
      f"slot_parameters.library_upper_bounds {got_ub} != measured {measured_upper}",
    )
  return measured_upper, cumulative_itcm


def verify_collection_closure(
  collection_path: Path,
  doc: Mapping[str, Any],
  config: Mapping[str, Any],
  config_path: Path,
  out: Path,
  built_reports: Mapping[str, Any],
  *,
  prevalidated: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Re-measure all 31 kernels (62 ELFs), verify injected capacity bounds, T-32 source_node_map,
  full round-trip reseal/reload, and write raw reports strictly inside `out` ($EVIDENCE)."""
  info = (
    dict(prevalidated)
    if prevalidated is not None
    else validate_collection_manifest(collection_path, doc, config)
  )
  sp = info["slot_parameters"]
  all_rows = info["all_rows"]
  smap = doc["source_node_map"]
  by_kernel = {entry["kernel"]: (sn, entry) for sn, entry in smap.items()}
  tool = _toolchain()
  target = _independent_target(config)
  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")

  resource_entries: list[dict[str, Any]] = []
  mapping_entries: list[dict[str, Any]] = []

  for row in all_rows:
    kernel_name = row["kernel"]
    if kernel_name not in built_reports:
      raise MeasureError("MISSING_FAMILY", f"{kernel_name} missing from built collection outputs")
    kdir = out / kernel_name
    is_scalar = row.get("class") == "scalar"
    source_node, map_entry = by_kernel[kernel_name]

    # 1. Reload all packages through the production read-only Loader + round-trip reseal check
    freeze_path = kdir / "slot_freeze.json"
    freeze = json.loads(freeze_path.read_text(encoding="utf-8"))
    if is_scalar:
      bindings = {
        "X": GlobalBinding("X", 0x100000, 32, "r"),
        "Y": GlobalBinding("Y", 0x200000, 32, "w"),
      }
      loaded_slots = {}
      for slot_name in ("A", "B"):
        pkg_path = kdir / slot_name / "package.json"
        loaded_slots[slot_name] = load_file(
          pkg_path,
          compiled_path=pkg_path.with_name("compiled_program.json"),
          hw=hw,
          sim=sim,
          actual_bindings=bindings,
          target=target,
          image_path=pkg_path.with_name("image.elf"),
          slot_freeze=freeze,
        )
      verify_slot_freeze(freeze, loaded_slots)
    else:
      release = load_program_release(kdir / "release.yaml", kdir, config_path=config_path)
      loaded_slots = release.packages
      bindings = release.bindings

    # Verify round-trip reseal hash identity & two-slot ProgramResidencyManager coexistence
    storage = ResidencyStorage.from_slot_freeze(freeze)
    manager = ProgramResidencyManager(hw, storage=storage)
    slot_audit: dict[str, dict[str, Any]] = {}
    slot_frames: dict[str, tuple[int, int, list[int], int, dict[str, Any]]] = {}
    slot_variants: dict[str, str] = {}
    row_class = str(row["registration"]["class"])
    expected_contract_variants = vme.contract_variant_map()
    for slot_name in ("A", "B"):
      loaded = loaded_slots[slot_name]
      pkg_dict = loaded.to_dict()
      elf_path = kdir / slot_name / "image.elf"
      compiled_path = kdir / slot_name / "compiled_program.json"
      elf_bytes = elf_path.read_bytes()
      verify_image(pkg_dict, elf_bytes)
      resealed = seal(
        {k: v for k, v in pkg_dict.items() if k != "package_hash"},
        compiled_text=compiled_path.read_text(encoding="utf-8"),
        hw=hw,
        sim=sim,
        actual_bindings=bindings,
        slot_freeze=freeze,
      )
      if resealed["package_hash"] != loaded.package_hash:
        raise MeasureError(
          "ROUNDTRIP_HASH_MISMATCH", f"{kernel_name}/{slot_name}: reseal hash differs from loaded"
        )
      (mk_entry,) = pkg_dict["binding_manifest"]["kernels"]
      pin = mk_entry["linked_slot"] if "linked_slot" in mk_entry else mk_entry["slot_pin"]
      try:
        manager.register_image(
          ProgramImage(
            int(pin["program_id"]),
            int(mk_entry["kernel_version"]),
            bytes.fromhex(loaded.package_hash),
            0,
            bytes(loaded.text),
          ),
          text_base=int(pkg_dict["image"]["link_layout"]["text_base"]),
          patch_mask=pkg_dict["patch_mask"],
        )
      except ResidencyError as exc:
        raise MeasureError("COEXISTENCE_FAILED", f"{kernel_name}/{slot_name}: {exc}") from exc

      expected_entry = int(sp["slot_map"][slot_name]["text_base"])
      expected_sym = str(map_entry.get("entry_symbol", ""))
      elf_res = _audit_elf_static_resources(elf_path, slot_name, expected_entry, expected_sym, tool)
      if int(pkg_dict["resource_manifest"]["text_bytes"]) != int(elf_res["text_bytes"]):
        raise MeasureError(
          "FRAME_RESERVATION_MISMATCH",
          f"{kernel_name}/{slot_name}: resource_manifest.text_bytes disagrees with linked ELF",
        )
      slot_frames[slot_name] = _measure_slot_frame(compiled_path, pkg_dict, freeze, row_class, config)
      slot_variants[slot_name] = _physical_variant_for_package(
        mk_entry, row_class, str(row["family"]), target
      )
      slot_audit[slot_name] = {
        **elf_res,
        "program_id": int(pin["program_id"]),
        "package_hash": loaded.package_hash,
      }

    # 2. Cross-check both slots' Frame reservation & independent physical variant
    live_a, resv_a, pb_a, scratch_a, bank_proof = slot_frames["A"]
    live_b, resv_b, pb_b, scratch_b, _ = slot_frames["B"]
    if (live_a, resv_a, pb_a, scratch_a) != (live_b, resv_b, pb_b, scratch_b):
      raise MeasureError(
        "FRAME_RESERVATION_MISMATCH",
        f"{kernel_name}: Slot A and Slot B disagree on compiled Frame reservation/layout",
      )
    envelope, resv_per_ctx, frame_scratch = live_a, resv_a, scratch_a
    a_text = slot_audit["A"]["text_bytes"]
    pkg_a = loaded_slots["A"].to_dict()
    (mk_a,) = pkg_a["binding_manifest"]["kernels"]

    # Independent variant bijection: contract registration + A/B physical packages + collection + map
    kid = str(mk_a["kernel_id"])
    reg_variant = "base" if is_scalar else expected_contract_variants[kid][1]
    if (
      slot_variants["A"] != slot_variants["B"]
      or slot_variants["A"] != reg_variant
      or str(row["variant"]) != reg_variant
      or str(map_entry.get("variant", "")) != reg_variant
    ):
      raise MeasureError(
        "VARIANT_MISMATCH",
        f"{kernel_name} ({kid}): variant disagreement "
        f"(contract={reg_variant!r}, physical={slot_variants}, row={row['variant']!r}, "
        f"map={map_entry.get('variant')!r})",
      )

    # 3. Prepare T-32 source_node_map record
    actual_binding_sha = _sha_file(row["binding_path"])
    actual_source_node = str(mk_a["source_node"])
    if actual_source_node != source_node:
      raise MeasureError(
        "SOURCE_NODE_MAP_MISMATCH",
        f"{kernel_name}: sealed source_node {actual_source_node!r} != map key {source_node!r}",
      )
    want_map = {
      "kernel": kernel_name,
      "kernel_id": kid,
      "kernel_version": int(mk_a["kernel_version"]),
      "family": str(row["family"]),
      "variant": reg_variant,
      "class": row_class,
      "binding": str(row["binding"]),
      "binding_sha256": actual_binding_sha,
      "entry_symbol": "_start" if is_scalar else kernel_name,
      "resource_bounds": {
        "text_bytes": a_text,
        "instruction_count": slot_audit["A"]["instruction_count"],
        "static_data_bytes": slot_audit["A"]["static_data_bytes"],
        "stack_bytes": slot_audit["A"]["stack_bytes"],
        "spill_bytes": slot_audit["A"]["spill_bytes"],
        "frame_scratch_bytes": frame_scratch,
        "frame_live_bytes_per_context": envelope,
        "frame_reservation_bytes_per_context": resv_per_ctx,
      },
      "slots": {
        slot_name: {
          "program_id": slot_audit[slot_name]["program_id"],
          "entry": slot_audit[slot_name]["entry"],
          "image_sha256": slot_audit[slot_name]["elf_sha256"],
          "package_hash": slot_audit[slot_name]["package_hash"],
        }
        for slot_name in ("A", "B")
      },
    }

    resource_entries.append(
      {
        "kernel": kernel_name,
        "kernel_id": want_map["kernel_id"],
        "family": want_map["family"],
        "variant": want_map["variant"],
        "class": want_map["class"],
        "resource_bounds": want_map["resource_bounds"],
        "bank_proof": bank_proof,
        "slots": slot_audit,
      }
    )
    mapping_entries.append({"source_node": source_node, **want_map})

  # 4. Enforce all capacity thresholds strictly from manifest-injected slot_parameters
  measured_upper, cumulative_itcm = check_library_capacity(resource_entries, sp)

  # 5. Reconcile T-32 source_node_map strictly against re-measured packages & bindings
  for entry in mapping_entries:
    sn = str(entry["source_node"])
    want = {k: v for k, v in entry.items() if k != "source_node"}
    if dict(smap[sn]) != want:
      raise MeasureError(
        "SOURCE_NODE_MAP_MISMATCH",
        f"source_node_map[{sn!r}] disagrees with re-measured package/ELF/binding",
      )

  resource_report = {
    "schema": "cn_library_resource_report/v1",
    "collection": doc.get("name"),
    "target": config.get("name"),
    "total_kernels": len(resource_entries),
    "total_slot_packages": 2 * len(resource_entries),
    "slot_parameters": sp,
    "cumulative_itcm_worst_pair_bytes": cumulative_itcm,
    "measured_upper_bounds": measured_upper,
    "kernels": resource_entries,
  }
  mapping_report = {
    "schema": "cn_source_node_mapping_report/v1",
    "collection": doc.get("name"),
    "target": config.get("name"),
    "total_source_nodes": len(mapping_entries),
    "deferred_families": list(doc["deferred_families"]),
    "mappings": mapping_entries,
  }
  res_path = out / "resource_verification_report.json"
  map_path = out / "source_node_mapping_report.json"
  res_path.write_text(json.dumps(resource_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  map_path.write_text(json.dumps(mapping_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return {
    "resource_report": str(res_path),
    "mapping_report": str(map_path),
    "total_kernels": len(resource_entries),
    "total_slot_packages": 2 * len(resource_entries),
    "measured_upper_bounds": measured_upper,
  }
