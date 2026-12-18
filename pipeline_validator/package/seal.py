"""cn_package/v1 sealing (C037 / W5-01).

``package_hash`` is sha256 over exactly the parts ``w5_package.contract.yaml`` says it covers, and never
over itself. Two rules make the seal more than a checksum:

* ``seal`` validates first: a package that breaks the contract is never given a hash.
* ``verify`` recomputes the hash AND re-runs the full structural validation. Recomputing a hash after
  editing the contract layer therefore does not help: the edit is rejected on its meaning, not its digest.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from collections.abc import Mapping
from itertools import pairwise
from typing import Any

from ..compiled_program import parse_compiled_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import (
  ExecTileGroupTask,
  ExecTileOp,
  ExecTileRoleBinding,
  GlobalBinding,
  launch_descriptors,
)
from ..loader import load_program
from .binding_ir import H, PackageError, canonical, contract, kernel_registration, validate
from .slot_freeze import check_measurements


def _parts(package: dict[str, Any]) -> dict[str, Any]:
  image = package.get("image")
  control = package.get("control_plane")
  return {
    "image_sha256": image.get("bytes_sha256") if isinstance(image, dict) else None,
    "binding_manifest": package.get("binding_manifest"),
    "resource_manifest": package.get("resource_manifest"),
    "target_fingerprint": package.get("target_fingerprint"),
    "patch_mask": package.get("patch_mask"),
    "numeric_profile_id": package.get("numeric_profile_id"),
    "control_plane_artifact_hash": control.get("artifact_hash") if isinstance(control, dict) else None,
  }


def package_hash(package: dict[str, Any]) -> str:
  """sha256 over the parts the contract names (a part this code cannot hash is an error, not a skip)."""
  covers = contract()["package"]["package_hash"]["covers"]
  parts = _parts(package)
  unknown = [name for name in covers if name not in parts]
  if unknown:
    raise PackageError(
      "HASH_COVERAGE_UNKNOWN", "package_hash", f"the contract covers {unknown}, which this code cannot hash"
    )
  for name in covers:
    if parts[name] is None:
      raise PackageError("MISSING_FIELD", f"$.{name}", "a covered part is absent")
  return hashlib.sha256(canonical({name: parts[name] for name in covers})).hexdigest()


def _check_scalar_launch(kernel: dict, entry: Any) -> None:
  """The scalar ELF addresses the same Frame and L2 views as the verified transfer program."""
  error = PackageError("CONTROL_PLANE_MISMATCH", "$.binding_manifest.launch_descriptors")
  if not isinstance(entry, ExecTileGroupTask) or len(entry.role_bindings) != 1:
    raise error
  role = next(iter(entry.role_bindings.values()))
  tile = role.tile_program
  if tile.layout is None:
    raise error
  frames = {row.buffer_id: row.arena_offset for row in tile.layout.buffer_layouts}
  handles = dict(zip((f"formal:{i}" for i, f in enumerate(tile.formals) if f.space == "l2"), role.actuals))
  for inst in tile.insts:
    if inst.op is not ExecTileOp.LAUNCH_MFE:
      continue
    desc = tile.descriptors[inst.args[0]]
    move = desc.transfer
    if move is None or desc.op not in ("load", "store"):
      raise error
    local, external = (move.dst, move.src) if desc.op == "load" else (move.src, move.dst)
    if (
      local.base not in frames
      or external.base not in handles
      or local.dtype != "i32"
      or external.dtype != "i32"
    ):
      raise error
    if (
      len(local.offsets) != 1
      or len(external.offsets) != 1
      or local.strides != (1,)
      or external.strides != (1,)
    ):
      raise error
  try:
    observed = launch_descriptors(role)
  except ValueError as exc:
    raise error from exc
  if observed != kernel["launch_descriptors"]:
    raise error


def check_vme_launch(
  kernel: dict, task: Any, *, code: str = "VME_VIEWS_MISMATCH"
) -> ExecTileRoleBinding:
  """Match every whole-buffer native operand to exactly one verified direct MFE move."""
  error = PackageError(code, "$.binding_manifest.kernels")
  if not isinstance(task, ExecTileGroupTask) or len(task.role_bindings) != 1:
    raise error
  role = next(iter(task.role_bindings.values()))
  tile = role.tile_program
  views = (*kernel["ins"], *kernel["outs"])
  formals = [(i, formal) for i, formal in enumerate(tile.formals) if formal.space == "l2"]
  if len(formals) != len(views) or len(role.actuals) != len(views):
    raise error

  if tile.layout is None:
    raise error
  frames = {row.buffer_id: row for row in tile.layout.buffer_layouts}
  declared = {view["actual_view"] for view in views}
  for scratch in kernel["scratch"]:
    name = scratch["name"]
    if name in declared or name not in frames or frames[name].logical_bytes != scratch["bytes"]:
      raise error
    declared.add(name)
  if declared != frames.keys():
    raise error
  ranges = sorted((r.arena_offset, r.arena_offset + r.logical_bytes) for r in frames.values())
  if any(end > start for (_, end), (start, _) in pairwise(ranges)):
    raise error

  pending = {}
  for i, ((ordinal, formal), handle, view) in enumerate(zip(formals, role.actuals, views, strict=True)):
    is_input = i < len(kernel["ins"])
    if (
      view["handle"] != handle
      or view["actual_view"] != f"l1:{i}"
      or tuple(view["shape"]) != formal.dims
      or view["dtype"] != formal.dtype
      or view["permission"] != ("r" if is_input else "w")
      or (handle in role.read_actuals) != is_input
      or (handle in role.write_actuals) == is_input
    ):
      raise error
    pending[f"formal:{ordinal}"] = (view["actual_view"], formal, "load" if is_input else "store")

  for inst in tile.insts:
    if inst.op is not ExecTileOp.LAUNCH_MFE:
      continue
    desc = tile.descriptors[inst.args[0]]
    move = desc.transfer
    if move is None or desc.op not in ("load", "store"):
      raise error
    external, local = (move.src, move.dst) if desc.op == "load" else (move.dst, move.src)
    expected = pending.pop(external.base, None)
    if expected is None:
      raise error
    local_base, formal, op = expected
    if (external.space, local.space, local.base, desc.op) != ("l2", "l1", local_base, op):
      raise error
    for endpoint in (external, local):
      if (
        endpoint.dtype != formal.dtype
        or endpoint.dims != formal.dims
        or endpoint.backing_dims != formal.dims
        or any(endpoint.offsets)
        or any(s != 1 for s in endpoint.strides)
        or endpoint.task_dim is not None
        or move.bytes != endpoint.bytes
      ):
        raise error
  if pending:
    raise error
  return role


def _check_rvv_launch(kernel: dict, task: Any) -> None:
  """An rvv_frame entry's sealed launch table is exactly what the verified control plane's own
  direct moves derive, and its scratch rows are the Arena scratch buffers placed contiguously
  after the operand buffers (binding_manifest.rvv, the C049 control-plane half)."""
  role = check_vme_launch(kernel, task, code="RVV_VIEWS_MISMATCH")
  error = PackageError("RVV_LAUNCH_MISMATCH", "$.binding_manifest.launch_descriptors")
  try:
    observed = launch_descriptors(role)
  except ValueError as exc:
    raise error from exc
  if observed != kernel["launch_descriptors"]:
    raise error
  # check_vme_launch above already refused a task without a Frame layout.
  layout = role.tile_program.layout
  assert layout is not None
  frames = {row.buffer_id: row for row in layout.buffer_layouts}
  cursor = max(
    frames[view["actual_view"]].arena_offset + frames[view["actual_view"]].logical_bytes
    for view in (*kernel["ins"], *kernel["outs"])
  )
  for row in sorted(
    (frames[item["name"]] for item in kernel["scratch"]), key=lambda item: item.arena_offset
  ):
    stripe_round = row.stripe_bytes * row.banks
    if row.arena_offset != (cursor + stripe_round - 1) // stripe_round * stripe_round:
      raise PackageError(
        "RVV_VIEWS_MISMATCH",
        "$.binding_manifest.kernels",
        f"scratch buffer {row.buffer_id!r} must sit contiguously after the operand Frame range",
      )
    cursor = row.arena_offset + row.logical_bytes


def verify_control_plane(
  package: dict[str, Any],
  compiled_text: str,
  *,
  hw: HardwareConfig,
  sim: SimConfig,
  actual_bindings: Mapping[str, GlobalBinding],
) -> None:
  """The wrapped CompiledProgram is the control plane, not a digest about it.

  Two layers, both required (CMP-14, "a tampered contract layer is rejected even after rehash"):

  * the CODEC (``parse_compiled_program``): strict JSON, schema/ABI, structure, and a recomputed
    ``artifact_hash`` that is never trusted. This only proves the body is self-consistent;
  * the SEMANTIC Loader (``pipeline_validator.loader.load_program``) against the real validator target
    and actual bindings: an artifact whose inner digest was recomputed after a semantic edit (a forged
    double release, a rebound layout, a source/IR mismatch) is rejected on what it does.

  The package's ``control_plane`` must then name exactly that program. Recomputing the outer
  ``package_hash`` therefore cannot rescue a substituted digest or an edited body.
  """
  try:
    program = parse_compiled_program(compiled_text)
  except (ValueError, TypeError) as exc:
    raise PackageError("CONTROL_PLANE_INVALID", "$.control_plane", str(exc)) from exc
  try:
    load_program(program, hw, sim, actual_bindings=actual_bindings)
  except (ValueError, TypeError) as exc:
    raise PackageError("CONTROL_PLANE_REJECTED", "$.control_plane", str(exc)) from exc
  vme_launch_rule = contract()["binding_manifest"]["vme"]["launch_rule"]
  for kernel in package["binding_manifest"]["kernels"]:
    if kernel.get("entry_class") == "cu_frame":
      from .cu_frame import check_cu_launch

      check_cu_launch(kernel, program.entry)
      continue
    registration = kernel_registration(str(kernel.get("kernel_id", "")))
    kclass = (registration or {}).get("class", "vme")
    if kclass == "scalar":
      _check_scalar_launch(kernel, program.entry)
      continue
    if kclass == "rvv":
      _check_rvv_launch(kernel, program.entry)
      continue
    if (registration or {}).get("launch_rule") == vme_launch_rule:
      check_vme_launch(kernel, program.entry)
  cp = package["control_plane"]
  actual = {
    "schema_version": program.schema_version,
    "compiler_abi": program.compiler_abi,
    "artifact_hash": program.artifact_hash,
  }
  if "source_hash" in cp:
    actual["source_hash"] = program.source_hash
  for key, value in actual.items():
    if cp[key] != value:
      raise PackageError(
        "CONTROL_PLANE_MISMATCH",
        f"$.control_plane.{key}",
        f"package {cp[key]!r}, wrapped CompiledProgram {value!r}",
      )


def seal(
  package: dict[str, Any],
  *,
  compiled_text: str,
  hw: HardwareConfig,
  sim: SimConfig,
  actual_bindings: Mapping[str, GlobalBinding],
  slot_freeze: dict | None = None,
  image_bytes: bytes | None = None,
  target: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Return a copy carrying its ``package_hash``; validated first, checked against the wrapped
  CompiledProgram by the codec and the semantic Loader, and never mutated."""
  body = {k: v for k, v in package.items() if k != "package_hash"}
  validate({**body, "package_hash": "0" * 64})
  check_measurements(body, slot_freeze)
  verify_control_plane(body, compiled_text, hw=hw, sim=sim, actual_bindings=actual_bindings)
  from .cu_frame import certify, cu_kernel

  if cu_kernel(body) is not None:
    if target is None or image_bytes is None:
      raise PackageError("CU_SEAL_INPUT", "$.image", "ELF bytes and independent CU target required")
    certify(body, target, verify_image(body, image_bytes), slot_freeze)
  return {**body, "package_hash": package_hash(body)}


def verify(package: Any) -> None:
  """Validate the structure, then check the stored hash against a recomputation."""
  validate(package)
  recomputed = package_hash(package)
  if package["package_hash"] != recomputed:
    raise PackageError(
      "HASH_MISMATCH",
      "$.package_hash",
      f"stored {package['package_hash'][:12]}…, recomputed {recomputed[:12]}…",
    )


_PT_LOAD, _PF_X, _PF_W = 1, 1, 2
_EM_RISCV = 243


def _elf_layout(image_bytes: bytes, *, text_only: bool = False) -> dict[str, int | None]:
  """The execution-relevant identity of a linked RV32 ELF, from its header and PT_LOAD segments only.

  Nothing here analyses machine code: it reads ``e_entry`` and the loaded segments' addresses and
  lengths, so a manifest cannot claim a layout the shipped bytes do not have.
  """

  def fail(why: str) -> PackageError:
    return PackageError("IMAGE_NOT_ELF", "$.image", why)

  if len(image_bytes) < 52 or image_bytes[:4] != b"\x7fELF":
    raise fail("not an ELF file")
  if image_bytes[4] != 1 or image_bytes[5] != 1:
    raise fail("only 32-bit little-endian ELF is a Coral image")
  if struct.unpack_from("<H", image_bytes, 18)[0] != _EM_RISCV:
    raise fail("not a RISC-V ELF")
  entry, phoff = struct.unpack_from("<II", image_bytes, 24)[0], struct.unpack_from("<I", image_bytes, 28)[0]
  phentsize, phnum = struct.unpack_from("<HH", image_bytes, 42)
  if phentsize < 32 or phoff + phnum * phentsize > len(image_bytes):
    raise fail("program header table is outside the file")
  text: list[tuple[int, int, int]] = []
  data: list[tuple[int, int, int]] = []
  load_ranges: list[tuple[int, int]] = []
  for index in range(phnum):
    kind, offset, vaddr, _paddr, filesz, memsz, flags, _align = struct.unpack_from(
      "<IIIIIIII", image_bytes, phoff + index * phentsize
    )
    if kind != _PT_LOAD:
      continue
    # a segment may not claim more file bytes than it loads, bytes the file does not hold, or addresses
    # past the 32-bit space: a hash of truncated or inconsistent bytes still identifies them, so the
    # ranges are checked here rather than trusted
    if filesz > memsz:
      raise fail(f"PT_LOAD {index}: p_filesz {filesz} exceeds p_memsz {memsz}")
    if filesz and offset + filesz > len(image_bytes):
      raise fail(
        f"PT_LOAD {index}: file range [{offset}, {offset + filesz}) "
        f"runs past the {len(image_bytes)}-byte file"
      )
    if vaddr + memsz > 1 << 32:
      raise fail(f"PT_LOAD {index}: [{vaddr:#x}, +{memsz}) leaves the 32-bit address space")
    if memsz == 0:
      continue
    if text_only and (flags != 5 or vaddr != _paddr or memsz != filesz):
      raise PackageError("CU_UNDECLARED_DATA", "$.image", "CU requires file-backed read/execute text only")
    load_ranges.append((vaddr, vaddr + memsz))
    if flags & _PF_X:
      text.append((vaddr, filesz, offset))
    elif flags & _PF_W:
      data.append((vaddr, filesz, memsz))
  load_ranges.sort()
  for (_, end), (start, _) in pairwise(load_ranges):
    if start < end:
      raise fail(f"PT_LOAD memory intervals overlap at {start:#x}")
  if len(text) != 1:
    raise fail(f"expected exactly one executable PT_LOAD segment, found {len(text)}")
  return {
    "entry": entry,
    "text_base": text[0][0],
    "text_bytes": text[0][1],
    "text_offset": text[0][2],
    "data_base": min(v for v, _f, _m in data) if data else None,
    "data_filesz": sum(f for _v, f, _m in data),
    "data_memsz": sum(m for _v, _f, m in data),
  }


_SHT_SYMTAB = 2
_ASM_BEGIN = re.compile(r"^__cn_asm_begin_(\d+)$")
_ASM_END = re.compile(r"^__cn_asm_end_(\d+)$")


def _elf_symbols(
  image_bytes: bytes,
) -> tuple[dict[str, dict[str, int]], list[dict[str, int]]]:
  """Every symbol of a 32-bit LE ELF's SHT_SYMTAB (name -> value/size/section index), plus its
  section table (index-aligned; fields name/type/flags/addr/offset/size)."""
  if len(image_bytes) < 52 or image_bytes[:4] != b"\x7fELF" or image_bytes[4] != 1 or image_bytes[5] != 1:
    raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "the native entry needs a 32-bit LE ELF")
  shoff = struct.unpack_from("<I", image_bytes, 32)[0]
  shentsize, shnum = struct.unpack_from("<HH", image_bytes, 46)
  if shentsize < 40 or shoff + shnum * shentsize > len(image_bytes):
    raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "section header table is outside the file")
  sections = []
  for index in range(shnum):
    base = shoff + index * shentsize
    name, kind, flags, addr, offset, size, link, _info, _align, entsize = struct.unpack_from(
      "<IIIIIIIIII", image_bytes, base
    )
    sections.append(
      {
        "name": name,
        "type": kind,
        "flags": flags,
        "addr": addr,
        "offset": offset,
        "size": size,
        "link": link,
        "entsize": entsize,
      }
    )
  symtabs = [s for s in sections if s["type"] == _SHT_SYMTAB]
  if len(symtabs) != 1:
    raise PackageError(
      "NATIVE_ENTRY_MISMATCH", "$.image", "the shipped ELF must carry exactly one SHT_SYMTAB"
    )
  table = symtabs[0]
  if table["link"] >= len(sections):
    raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "symtab strtab link is out of range")
  strtab = sections[table["link"]]
  if strtab["offset"] + strtab["size"] > len(image_bytes):
    raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "strtab is outside the file")
  strings = image_bytes[strtab["offset"] : strtab["offset"] + strtab["size"]]
  entsize = table["entsize"] or 16
  if entsize < 16 or table["offset"] + table["size"] > len(image_bytes):
    raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "symtab is outside the file")
  symbols: dict[str, dict[str, int]] = {}
  for offset in range(table["offset"], table["offset"] + table["size"], entsize):
    st_name, st_value, st_size, _info, _other, st_shndx = struct.unpack_from("<IIIBBH", image_bytes, offset)
    if st_name == 0 or st_name >= len(strings):
      continue
    end = strings.find(b"\x00", st_name)
    if end < 0:
      raise PackageError("NATIVE_ENTRY_MISMATCH", "$.image", "unterminated symbol name")
    name = strings[st_name:end].decode("ascii", "strict")
    symbols[name] = {"value": st_value, "size": st_size, "shndx": st_shndx}
  return symbols, sections


_SHF_EXECINSTR = 0x4
_SHT_NOBITS = 8


def _section_is_exec_backed(
  section: dict[str, int], text_base: int, text_filesz: int, text_offset: int
) -> bool:
  """A marker must be DEFINED in a real executable section that the executable PT_LOAD backs:
  executable, PROGBITS (not NOBITS), inside the segment's memory range and its file range."""
  if section["type"] == _SHT_NOBITS or not section["flags"] & _SHF_EXECINSTR:
    return False
  if section["size"] == 0:
    return False
  if section["addr"] < text_base or section["addr"] + section["size"] > text_base + text_filesz:
    return False
  return (
    section["offset"] >= text_offset
    and section["offset"] + section["size"] <= text_offset + text_filesz
  )


def elf_exec_symbols(image_bytes: bytes) -> tuple[dict[str, int], int]:
  """Return ({name: rel_pc}, text_bytes) for exec-backed symbols in a text-only CU ELF.

  Unlike ``_elf_symbols``, this rejects malformed ELFs with ``IMAGE_NOT_ELF`` (never leaking
  ``NATIVE_ENTRY_MISMATCH``), ignores RISC-V ``$`` mapping symbols, and fails closed if any
  ``__cn_*`` marker symbol is duplicated or defined outside an executable ``PT_LOAD`` section.
  """
  elf = _elf_layout(image_bytes, text_only=True)
  text_base = int(elf["text_base"] or 0)
  text_bytes = int(elf["text_bytes"] or 0)
  text_offset = int(elf["text_offset"] or 0)

  def fail(why: str) -> PackageError:
    return PackageError("IMAGE_NOT_ELF", "$.image", why)

  shoff = struct.unpack_from("<I", image_bytes, 32)[0]
  shentsize, shnum = struct.unpack_from("<HH", image_bytes, 46)
  if shentsize < 40 or shoff + shnum * shentsize > len(image_bytes):
    raise fail("section header table is outside the file")
  sections: list[dict[str, int]] = []
  for index in range(shnum):
    base = shoff + index * shentsize
    name, kind, flags, addr, offset, size, link, _info, _align, entsize = struct.unpack_from(
      "<IIIIIIIIII", image_bytes, base
    )
    sections.append(
      {
        "name": name,
        "type": kind,
        "flags": flags,
        "addr": addr,
        "offset": offset,
        "size": size,
        "link": link,
        "entsize": entsize,
      }
    )
  symtabs = [s for s in sections if s["type"] == _SHT_SYMTAB]
  if len(symtabs) != 1:
    raise fail("shipped CU ELF must carry exactly one SHT_SYMTAB")
  table = symtabs[0]
  if table["link"] >= len(sections):
    raise fail("symtab strtab link is out of range")
  strtab = sections[table["link"]]
  if strtab["offset"] + strtab["size"] > len(image_bytes):
    raise fail("strtab is outside the file")
  strings = image_bytes[strtab["offset"] : strtab["offset"] + strtab["size"]]
  entsize = table["entsize"] or 16
  if entsize < 16 or table["offset"] + table["size"] > len(image_bytes):
    raise fail("symtab is outside the file")

  exec_syms: dict[str, int] = {}
  seen_markers: set[str] = set()
  for offset in range(table["offset"], table["offset"] + table["size"], entsize):
    st_name, st_value, _st_size, _info, _other, st_shndx = struct.unpack_from(
      "<IIIBBH", image_bytes, offset
    )
    if st_name == 0:
      continue
    if st_name >= len(strings):
      raise fail("symbol name offset is outside strtab")
    end = strings.find(b"\x00", st_name)
    if end < 0:
      raise fail("unterminated symbol name")
    try:
      sym_name = strings[st_name:end].decode("ascii", "strict")
    except UnicodeDecodeError as exc:
      raise fail("non-ASCII symbol name") from exc
    if sym_name.startswith("$"):
      continue
    is_marker = sym_name.startswith("__cn_")
    section = sections[st_shndx] if 0 < st_shndx < len(sections) else None
    valid = (
      section is not None
      and _section_is_exec_backed(section, text_base, text_bytes, text_offset)
      and section["addr"] <= st_value <= section["addr"] + section["size"]
    )
    if is_marker:
      if sym_name in seen_markers:
        raise fail(f"duplicate CU marker symbol {sym_name!r}")
      seen_markers.add(sym_name)
      if not valid:
        raise fail(f"CU marker symbol {sym_name!r} is not defined in an executable PT_LOAD section")
    elif not valid:
      continue
    rel = st_value - text_base
    if not 0 <= rel <= text_bytes:
      if is_marker:
        raise fail(f"CU marker symbol {sym_name!r} resolves outside text [0, {text_bytes}]")
      continue
    exec_syms[sym_name] = rel
  return exec_syms, text_bytes


def verify_native_entry(package: dict[str, Any], image_bytes: bytes) -> None:
  """The sealed ``native_entry.asm_ranges`` must be exactly what the shipped ELF's OWN
  ``__cn_asm_begin_<n>``/``__cn_asm_end_<n>`` symbols say, relative to this image's text base.

  The ranges are not a manifest claim the Loader trusts: a re-linked or edited image whose asm-block
  symbols moved (or vanished) is refused, even when its bytes hash was recomputed, because the block
  classification the runtime uses for ``vset*`` legality comes from these addresses.
  """
  entries = [
    (index, kernel)
    for index, kernel in enumerate(package["binding_manifest"]["kernels"])
    if "native_entry" in kernel
  ]
  if not entries:
    return
  symbols, sections = _elf_symbols(image_bytes)
  elf = _elf_layout(image_bytes)
  text_base = int(elf["text_base"] or 0)
  text_offset = int(elf["text_offset"] or 0)
  text_filesz = int(elf["text_bytes"] or 0)
  begins: dict[int, dict[str, int]] = {}
  ends: dict[int, dict[str, int]] = {}
  for name, symbol in symbols.items():
    match = _ASM_BEGIN.match(name)
    if match:
      begins[int(match.group(1))] = symbol
      continue
    match = _ASM_END.match(name)
    if match:
      ends[int(match.group(1))] = symbol
  if sorted(begins) != list(range(len(begins))) or sorted(ends) != list(range(len(ends))):
    raise PackageError(
      "NATIVE_ENTRY_MISMATCH",
      "$.binding_manifest.kernels[0].native_entry.asm_ranges",
      "asm-block symbols are numbered 0..N-1 contiguously",
    )
  if not begins or set(begins) != set(ends):
    raise PackageError(
      "NATIVE_ENTRY_MISMATCH",
      "$.binding_manifest.kernels[0].native_entry.asm_ranges",
      "each controlled block has one begin and one end symbol",
    )
  base = package["image"]["link_layout"]["text_base"]
  text_bytes = package["image"]["text_bytes"]
  measured = []
  for index in range(len(begins)):
    for prefix, symbol in (("__cn_asm_begin_", begins[index]), ("__cn_asm_end_", ends[index])):
      shndx = symbol["shndx"]
      section = sections[shndx] if 0 < shndx < len(sections) else None
      if section is None or not _section_is_exec_backed(
        section, text_base, text_filesz, text_offset
      ):
        raise PackageError(
          "NATIVE_ENTRY_MISMATCH",
          f"$.binding_manifest.kernels[0].native_entry.asm_ranges[{index}]",
          f"{prefix}{index} is not defined in a section backed by the executable PT_LOAD "
          f"(st_shndx={shndx})",
        )
    begin, end = begins[index]["value"] - base, ends[index]["value"] - base
    if not 0 <= begin < end <= text_bytes:
      raise PackageError(
        "NATIVE_ENTRY_MISMATCH",
        f"$.binding_manifest.kernels[0].native_entry.asm_ranges[{index}]",
        f"symbols give [{begin}, {end}) outside this image's [{0}, {text_bytes}) text",
      )
    measured.append([begin, end])
  for index, entry in entries:
    sealed = [list(item) for item in entry["native_entry"]["asm_ranges"]]
    if measured != sealed:
      raise PackageError(
        "NATIVE_ENTRY_MISMATCH",
        f"$.binding_manifest.kernels[{index}].native_entry.asm_ranges",
        f"sealed {sealed}, the shipped ELF's symbols give {measured}",
      )

def coverage_table_projection(table: Mapping[str, Any]) -> bytes:
  """The canonical byte form of a class table's REPLAYABLE core: {schema, classes} only. Every
  provenance field (pinned_sources, summary, card, scope) stays outside the pin, so a package
  seal can never feed its own coverage authority (the C049 acyclicity rule)."""
  return json.dumps(
    {"schema": table.get("schema"), "classes": table.get("classes")},
    sort_keys=True,
    separators=(",", ":"),
    allow_nan=False,
  ).encode()


# Previously released C049 images pin this exact class inventory. The new
# class is additive: old images must still pass the old table, never inherit
# the new instructions from a match on just their kernel registration.
_C049_CLASS_PIN = "57e53e351f299ac8929400585a8173f34db5a842127160b8c392c2d6ad7978df"


def c049_coverage_table(table: Mapping[str, Any]) -> Mapping[str, Any]:
  """Recover the exact C049 authority for both remeasurement and old image reload."""
  from .instruction_coverage import WIDEN_CLASS

  rows = table.get("classes")
  if (
    isinstance(rows, list)
    and rows
    and isinstance(rows[-1], dict)
    and rows[-1].get("class_id") == WIDEN_CLASS
  ):
    table = {"schema": table.get("schema"), "classes": rows[:-1]}
  if hashlib.sha256(coverage_table_projection(table)).hexdigest() != _C049_CLASS_PIN:
    raise PackageError("COVERAGE_TABLE_MISMATCH", "$.instruction_coverage", "legacy class table drift")
  return table


def verify_rvv_coverage(package: dict[str, Any], image_bytes: bytes) -> None:
  """binding_manifest.rvv.instruction_coverage (C049), load half: the shipped executable text is
  re-decoded with the pinned class-table projection. A stale authority, a drifted text, an
  uncovered form or an illegal helper carrier form each refuses the load by name; a missing
  shared decoder module fails closed."""
  rvv = [
    (index, kernel)
    for index, kernel in enumerate(package["binding_manifest"]["kernels"])
    if (kernel_registration(str(kernel.get("kernel_id", ""))) or {}).get("class") == "rvv"
  ]
  if not rvv:
    return
  spec = contract()["binding_manifest"]["rvv"]["instruction_coverage"]
  path = H / spec["table_path"]
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), str(exc)) from exc
  try:
    table = json.loads(raw)
  except json.JSONDecodeError as exc:
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), str(exc)) from exc
  digest = hashlib.sha256(coverage_table_projection(table)).hexdigest()
  try:
    from .instruction_coverage import (
      InstructionCoverageError,
      audit_controlled_loops,
      coverage_report,
      verify_helper_sequence,
      verify_recurrence_fp_ops,
      verify_widen_counts,
    )
  except ImportError as exc:
    raise PackageError(
      "COVERAGE_MODULE_MISSING", "$.binding_manifest.kernels", "the shared decoder module is absent"
    ) from exc
  layout = _elf_layout(image_bytes)
  text_offset, text_len = layout["text_offset"], layout["text_bytes"]
  entry_addr, text_base = layout["entry"], layout["text_base"]
  assert (
    isinstance(text_offset, int)
    and isinstance(text_len, int)
    and isinstance(entry_addr, int)
    and isinstance(text_base, int)
  )
  if entry_addr != text_base:
    raise PackageError(
      "ENTRY_MISMATCH",
      "$.image.entry",
      f"rvv_frame entry {entry_addr:#x} != text_base {text_base:#x}",
    )
  text = image_bytes[text_offset : text_offset + text_len]
  for index, kernel in rvv:
    pin = kernel["instruction_coverage"]
    ppath = f"$.binding_manifest.kernels[{index}].instruction_coverage"
    authority: Mapping[str, Any] = table
    if pin["table_sha256"] != digest:
      if pin["table_sha256"] != _C049_CLASS_PIN:
        raise PackageError("COVERAGE_TABLE_MISMATCH", f"{ppath}.table_sha256", "unknown class table")
      authority = c049_coverage_table(table)
    try:
      report = coverage_report(text, authority)
      loop_report = audit_controlled_loops(text, authority, entry_offset=0, require_terminal=True)
      # Both the reachable straight-line sequence (entry 0 through first TASK_RET) and the
      # whole segment's helper sequence must equal the declared helper table (forbids skipped
      # pre-entry helpers and extra post-TASK_RET helpers alike).
      verify_helper_sequence(
        {"helper_sequence": loop_report["reachable_helper_sequence"]}, kernel["helpers"]
      )
      verify_helper_sequence(report, kernel["helpers"])
      verify_recurrence_fp_ops(loop_report, kernel)
      verify_widen_counts(loop_report, kernel)
    except InstructionCoverageError as exc:
      raise PackageError(exc.code, "$.image.text", str(exc)) from exc
    if report["instruction_count"] != pin["instruction_count"]:
      raise PackageError(
        "COVERAGE_COUNT_MISMATCH",
        f"{ppath}.instruction_count",
        f"{pin['instruction_count']} pinned, {report['instruction_count']} decoded",
      )


def verify_image(package: dict[str, Any], image_bytes: bytes) -> memoryview:
  """The image identity is its bytes, and the manifest's execution metadata must be what those bytes are.

  ``image.bytes_sha256`` authenticates the bytes but ``entry`` and ``link_layout`` are not under the
  package hash, so each is checked against the actual ELF (entry point, executable segment address and
  length, data segment address and extent). Changing one of them without relinking is refused here.
  """
  image = package["image"]
  actual = hashlib.sha256(image_bytes).hexdigest()
  if actual != image["bytes_sha256"]:
    raise PackageError(
      "IMAGE_BYTES_MISMATCH", "$.image.bytes_sha256", f"image bytes hash to {actual[:12]}…"
    )
  kernels = package.get("binding_manifest", {}).get("kernels", ())
  cu = any(k.get("entry_class") == "cu_frame" for k in kernels)
  elf = _elf_layout(image_bytes, text_only=cu)
  layout = image["link_layout"]
  checks = (
    ("$.image.entry", image["entry"], elf["entry"], "ENTRY_MISMATCH", "e_entry"),
    (
      "$.image.link_layout.text_base",
      layout["text_base"],
      elf["text_base"],
      "LAYOUT_MISMATCH",
      "text base",
    ),
    ("$.image.text_bytes", image["text_bytes"], elf["text_bytes"], "TEXT_BYTES_MISMATCH", "text length"),
  )
  for field, claimed, linked, code, what in checks:
    if claimed != linked:
      raise PackageError(code, field, f"manifest {claimed}, linked ELF {what} {linked}")
  offset = elf["text_offset"]
  assert offset is not None
  text = memoryview(image_bytes)[offset : offset + image["text_bytes"]]
  resource = package["resource_manifest"]
  if elf["data_base"] is None:
    if layout["data_bytes"] or resource["static_data_bytes"] or (not cu and resource["stack_bytes"]):
      raise PackageError(
        "LAYOUT_MISMATCH",
        "$.image.link_layout.data_base",
        "the manifest declares data the ELF does not load",
      )
    return text
  if layout["data_base"] != elf["data_base"]:
    raise PackageError(
      "LAYOUT_MISMATCH",
      "$.image.link_layout.data_base",
      f"manifest {layout['data_base']}, linked ELF data base {elf['data_base']}",
    )
  assert elf["data_filesz"] is not None and elf["data_memsz"] is not None
  if elf["data_filesz"] > layout["data_bytes"]:
    raise PackageError(
      "LAYOUT_MISMATCH",
      "$.image.link_layout.data_bytes",
      f"the ELF ships {elf['data_filesz']} initialized data bytes, "
      f"the manifest declares {layout['data_bytes']}",
    )
  need = layout["data_bytes"] + resource["stack_bytes"] + resource["scratch_bytes"]
  if need > elf["data_memsz"]:
    raise PackageError(
      "LAYOUT_MISMATCH",
      "$.image.link_layout.data_bytes",
      f"declared data + proven stack + scratch is {need}, the linked data region is {elf['data_memsz']}",
    )
  return text
