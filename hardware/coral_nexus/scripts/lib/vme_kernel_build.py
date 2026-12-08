"""Measure C048 leaf kernels and publish audited, fixed-slot native variants.

The leaf has no privileged carrier. Only the native variant may publish, after checking
the declaration sequence, linked ranges, compiled Frame and per-slot policy and identity.

Authority, none of it duplicated here:

* paths (binding, source, library dir) come from ``kernels/bindings/cs1_reference.yaml`` rows;
* identity/version/family/class/mode_table/launch_rule come from the sealed W5 contract's
  ``binding_manifest.supported_kernels`` registration (``binding_ir.kernel_registration``);
* views, shapes, dtypes, permissions, scratch and the declaration come from the binding manifest;
* the Frame map and resource bytes come from the ACTUAL compiled control plane (Arena layout,
  role actuals, global inputs) and from the linked images (section sizes, objdump CSR count and
  last instruction), never from a Python table;
* the sealed mode-table rows come from ``binding_ir.mode_tables()`` (contract refs).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import sys
from pathlib import Path
from typing import Any

import yaml

LIB = Path(__file__).resolve().parent
H = LIB.parents[1]
REPO = H.parents[1]
sys.path.insert(0, str(LIB))

import measure_kernel as mk  # noqa: E402
import scalar_kernel_build as scalar  # noqa: E402

from pipeline_validator.package import binding_ir  # noqa: E402

MeasureError = mk.MeasureError

MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"
MABI = "ilp32"
# The host scenario's launch-binding convention (a release parameter, not an identity): the three
# views are placed in0/in1/out at these HBM bases; the sizes and permissions come from the compiled
# program and the binding views.
HOST_BASES = (0x100000, 0x120000, 0x200000)
# Release placement of the two program images in the Group HBM (a release parameter, not an identity):
# slot A at 0x300000, slot B one 4 KiB slot up. The scenario names them per slot as hbm_iova.
HBM_PROGRAM_BASE = 0x300000
HELPER_ORDER = ("region_start", "chain_first", "chain_continue", "chain_final", "region_end")
HELPER_CSR = {
  "region_start": "nexus.mregion.start",
  "chain_first": "nexus.mregion.first",
  "chain_continue": "nexus.mregion.continue",
  "chain_final": "nexus.mregion.final",
  "region_end": "nexus.mregion.end",
}
ALLOWED_CLOBBER = {
  "t0",
  "t1",
  "t2",
  "t3",
  "t4",
  "t5",
  "t6",
  "s0",
  "s1",
  "v4",
  "v5",
  "v6",
  "v7",
  "v8",
  "v9",
  "v12",
  "v13",
  "v16",
  "v17",
  "v20",
  "v21",
  "v24",
  "v25",
}
REQUIRED_TARGET = {"tensor_input_bytes": 2, "accumulator_bytes": 4, "tensor_output_bytes": 2}
_RE_MTYPE_EQU = re.compile(r"^\.equ\s+(VME_MTYPE_[A-Z0-9_]+)\s*,\s*(\d+)", re.M)
_RE_MTYPE_LI = re.compile(r"\bli\s+\w+\s*,\s*(VME_MTYPE_[A-Z0-9_]+)")


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------------------------
# paths: the collection is the one path table
# ---------------------------------------------------------------------------------------------------
FRAME_CLASSES = {"vme_frame": "vme", "rvv_frame": "rvv"}


def contract_variant_map(wanted_rules: set[str] | None = None) -> dict[str, tuple[str, str]]:
  """Authoritative kernel_id -> (family, variant) bijection from the sealed W5 contract.

  Every registered frame family has exactly one full id (not ending in ``-TAIL``) and one tail id
  (``<full_id>-TAIL``); vme_frame further requires ``mode_table == 'reference'`` for full and
  ``'c048_tm12'`` for tail. Never trusts the collection's own ``variant`` label to prove itself.
  """
  rules = set(FRAME_CLASSES) if wanted_rules is None else set(wanted_rules)
  by_family: dict[str, list[dict[str, Any]]] = {}
  for entry in binding_ir.contract()["binding_manifest"]["supported_kernels"]:
    if entry.get("launch_rule") in rules:
      by_family.setdefault(str(entry["family"]), []).append(entry)
  mapping: dict[str, tuple[str, str]] = {}
  for family, entries in sorted(by_family.items()):
    fulls = [e for e in entries if not str(e["id"]).endswith("-TAIL")]
    tails = [e for e in entries if str(e["id"]).endswith("-TAIL")]
    if len(fulls) != 1 or len(tails) != 1 or f"{fulls[0]['id']}-TAIL" != tails[0]["id"]:
      raise MeasureError(
        "REGISTRATION_MISMATCH",
        f"family {family!r} contract registrations do not form a unique (full, -TAIL) pair",
      )
    if fulls[0].get("launch_rule") == "vme_frame":
      if fulls[0].get("mode_table") != "reference" or tails[0].get("mode_table") != "c048_tm12":
        raise MeasureError(
          "REGISTRATION_MISMATCH",
          f"vme family {family!r} full/tail mode tables do not match reference/c048_tm12",
        )
    mapping[str(fulls[0]["id"])] = (family, "full")
    mapping[str(tails[0]["id"])] = (family, "tail")
  return mapping


def collection_rows(
  collection: Path = H / "kernels/bindings/cs1_reference.yaml", launch_rule: str | None = "vme_frame"
) -> list[dict[str, Any]]:
  """Resolve and validate cs1_reference rows: required families/variants, real files, ids.

  ``launch_rule`` selects the class slice (the default keeps the C048 callers unchanged); ``None``
  resolves every frame row against its own registration, which is what a full-collection build
  needs. Families/variants are checked over the whole collection (a missing row is never silent),
  each row's variant is bound to its contract registration identity (swapping full/tail is refused),
  every referenced source/library file must exist pre-compile, and each class slice must cover
  exactly its own registered kernels once.
  """
  if launch_rule is not None and launch_rule not in FRAME_CLASSES:
    raise MeasureError("BAD_COLLECTION", f"unknown launch rule {launch_rule!r}")
  doc = yaml.safe_load(Path(collection).read_text())
  if not isinstance(doc, dict) or doc.get("schema") != "cn_binding_collection/v1":
    raise MeasureError("BAD_COLLECTION", "schema must be cn_binding_collection/v1")
  rows = doc.get("bindings") or []
  base = Path(collection).parent
  all_variants = contract_variant_map()
  seen: dict[tuple[str, str], dict[str, Any]] = {}
  resolved = []
  for row in rows:
    for key in ("kernel", "binding", "source", "library", "kernel_id", "family", "variant", "mode_table"):
      if key not in row:
        raise MeasureError("BAD_COLLECTION", f"row lacks {key}: {row!r}")
    registration = binding_ir.kernel_registration(row["kernel_id"])
    if registration is None:
      raise MeasureError("UNREGISTERED_KERNEL", row["kernel_id"])
    if row["kernel_id"] in all_variants:
      reg_family, reg_variant = all_variants[row["kernel_id"]]
      if row["family"] != reg_family:
        raise MeasureError("REGISTRATION_MISMATCH", f"{row['kernel_id']}: family={row['family']!r}")
      if row["variant"] != reg_variant:
        raise MeasureError(
          "VARIANT_MISMATCH",
          f"{row['kernel_id']}: registered variant is {reg_variant!r}, "
          f"collection states {row['variant']!r}",
        )
    if (row["family"], row["variant"]) in seen:
      raise MeasureError("BAD_COLLECTION", f"duplicate {row['family']}/{row['variant']}")
    seen[(row["family"], row["variant"])] = row
    row_rule = registration.get("launch_rule")
    if launch_rule is None:
      if row_rule not in FRAME_CLASSES:
        raise MeasureError(
          "REGISTRATION_MISMATCH", f"{row['kernel_id']}: a collection row is a frame kernel"
        )
    elif row_rule != launch_rule:
      continue
    binding_path = base / row["binding"]
    source_path = H / "kernels/library" / row["source"]
    library_dir = H / "kernels/library" / row["library"]
    if not binding_path.is_file():
      raise MeasureError("BAD_COLLECTION", f"binding {binding_path} is absent")
    if not source_path.is_file():
      raise MeasureError("NO_SOURCE", f"source {source_path} is absent")
    if source_path.stem != row["kernel"]:
      raise MeasureError(
        "IDENTITY_MISMATCH",
        f"{row['kernel']}: collection source {row['source']!r} stem disagrees with kernel",
      )
    if not library_dir.is_dir():
      raise MeasureError("NO_SOURCE", f"library {library_dir} is absent")
    want_class = FRAME_CLASSES[row_rule]
    for key, want in (("family", row["family"]), ("class", want_class), ("mode_table", row["mode_table"])):
      if registration.get(key) != want:
        raise MeasureError("REGISTRATION_MISMATCH", f"{row['kernel_id']}: {key}={registration.get(key)!r}")
    resolved.append(
      {
        **row,
        "binding_path": binding_path,
        "source_path": source_path,
        "library_dir": library_dir,
        "registration": registration,
      }
    )
  for family in doc.get("required_families", []):
    for variant in doc.get("variants", ["full", "tail"]):
      if (family, variant) not in seen:
        raise MeasureError("MISSING_FAMILY", f"{family}/{variant} is absent from the collection")
  wanted_rules = set(FRAME_CLASSES) if launch_rule is None else {launch_rule}
  expected_ids = {
    k["id"]
    for k in binding_ir.contract()["binding_manifest"]["supported_kernels"]
    if k.get("launch_rule") in wanted_rules
  }
  if {r["kernel_id"] for r in resolved} != expected_ids:
    raise MeasureError(
      "MISSING_FAMILY", f"the collection must cover every registered {sorted(wanted_rules)} kernel once"
    )
  return resolved


def row_for(binding: dict[str, Any], collection: Path | None = None) -> dict[str, Any]:
  """The collection row of this binding's kernel id (paths live only in the collection)."""
  kernel_id = binding["manifest_kernel"].get("kernel_id", "")
  col_rows = collection_rows() if collection is None else collection_rows(collection)
  rows = [row for row in col_rows if row["kernel_id"] == kernel_id]
  if len(rows) != 1:
    raise MeasureError(
      "NOT_IN_COLLECTION", f"{kernel_id!r} has {len(rows)} row(s) in cs1_reference.yaml (need exactly one)"
    )
  return rows[0]


# ---------------------------------------------------------------------------------------------------
# compiled control plane: layout, role actuals, global objects
# ---------------------------------------------------------------------------------------------------
def compile_control(binding: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
  """Compile the family MLIR and prove it against the binding views; return the real geometry."""
  return _compile_control_program(binding, row)[0]


def _compile_control_program(
  binding: dict[str, Any], row: dict[str, Any]
) -> tuple[dict[str, Any], Any, Any, Any, dict[str, Any]]:
  """As ``compile_control`` but also return the wrapped program and its launch environment."""
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.execution_ir import ExecGroupActionOp, ExecTileGroupTask, GlobalBinding
  from pipeline_validator.loader import load_program
  from pipeline_validator.package.seal import check_vme_launch
  from pipeline_validator.workload_ir import parse_workload_ir

  mlir = row["library_dir"] / f"{binding['kernel']}.mlir"
  if not mlir.is_file():
    raise MeasureError("NO_SOURCE", f"control plane {mlir} is absent")
  manifest = binding["manifest_kernel"]
  views = [*manifest["ins"], *manifest["outs"]]
  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  program = compile_program(parse_workload_ir(mlir.read_text()), hw, sim)
  try:
    role = check_vme_launch(manifest, program.entry)
  except binding_ir.PackageError as exc:
    raise MeasureError(exc.code, str(exc)) from exc
  layout = role.tile_program.layout
  assert isinstance(program.entry, ExecTileGroupTask) and layout is not None
  rows = layout.buffer_layouts
  by_id = {r.buffer_id: r for r in rows}
  globals_ = program.entry.global_inputs
  # The authored external name binds HBM to this particular L2 operand, not merely
  # to a global of the same shape and permission. A/B can have identical shapes.
  dma_pairs = []
  for action in program.entry.actions:
    if action.op in (ExecGroupActionOp.DMA_PREFETCH, ExecGroupActionOp.DMA_STORE):
      xfer = action.args[1]
      dma_pairs.append((xfer.src.base, xfer.dst.base, xfer.bytes))
  expected_dma = []
  if len(globals_) != len(views):
    raise MeasureError("VME_VIEWS_MISMATCH", "the program does not name one global per view")
  bindings = {}
  regions = []
  operand_ids = {view["actual_view"] for view in views}
  for base, view, grow in zip(HOST_BASES, views, globals_, strict=True):
    buffer = by_id[view["actual_view"]]
    size = buffer.logical_bytes
    if (view.get("external"), tuple(view["shape"]), view["dtype"], size) != (
      grow.name,
      grow.dims,
      grow.dtype,
      grow.size_bytes,
    ):
      raise MeasureError("VME_VIEWS_MISMATCH", f"global view does not match {view['handle']}")
    global_id = f"global:{grow.name}"
    src, dst = (global_id, view["handle"]) if view["permission"] == "r" else (view["handle"], global_id)
    expected_dma.append((src, dst, size))
    regions.append((buffer.arena_offset, size, grow.name))
    bindings[grow.name] = GlobalBinding(grow.name, base, size, view["permission"])
  if sorted(dma_pairs) != sorted(expected_dma):
    raise MeasureError("VME_VIEWS_MISMATCH", "HBM/L2 transfer disagrees with the named external operand")
  scratch_buffers = [r for r in rows if r.buffer_id not in operand_ids]
  load_program(program, hw, sim, actual_bindings=bindings)
  control = {
    "fields": {
      "schema_version": program.schema_version,
      "compiler_abi": program.compiler_abi,
      "artifact_hash": program.artifact_hash,
      "source_hash": program.source_hash,
    },
    "mlir": str(mlir),
    "regions": regions,
    "scratch_buffers": [
      {"id": row.buffer_id, "offset": int(row.arena_offset), "bytes": int(row.logical_bytes)}
      for row in scratch_buffers
    ],
    "globals": {
      grow.name: size for grow, size in zip(globals_, (region[1] for region in regions), strict=True)
    },
    "reserved_bytes": int(layout.reserved_bytes),
    "per_bank_bytes": [int(x) for x in layout.per_bank_bytes],
  }
  return control, program, hw, sim, bindings


# ---------------------------------------------------------------------------------------------------
# authored rules
# ---------------------------------------------------------------------------------------------------
NATIVE_REGION = {
  "start": True,
  "end": True,
  "chains": [{"id": 0, "steps": ["CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL"]}],
}


def verify_manifest(binding: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """Every authored rule that needs no collection row or compiled program; refusals name the input."""
  if binding.get("layout") != ["A", "B"]:
    raise MeasureError("BAD_LAYOUT", "the C048 kernels use the two fixed slots [A, B]")
  if binding["target"].get("context_count") != config["constraints"]["context_count"]:
    raise MeasureError("TARGET_MISMATCH", "binding context_count != config")
  for key, want in REQUIRED_TARGET.items():
    if binding["target"].get(key) != want:
      raise MeasureError(
        "TARGET_MISMATCH", f"target.{key} must stay {want} (BF16 in / FP32 acc / BF16 out)"
      )
  if binding["target"].get("rvv_vlen") != 128:
    raise MeasureError("TARGET_MISMATCH", "rvv_vlen must stay 128")
  if binding.get("numeric_profile_id") != "w3_bf16_fp32_rod_v1":
    raise MeasureError("NUMERIC_PROFILE_MISMATCH", str(binding.get("numeric_profile_id")))

  manifest = binding["manifest_kernel"]
  registration = binding_ir.kernel_registration(manifest.get("kernel_id", ""))
  if registration is None:
    raise MeasureError(
      "UNREGISTERED_KERNEL", f"{manifest.get('kernel_id')!r} is not in the sealed contract"
    )
  if manifest.get("kernel_version") != registration.get("version"):
    raise MeasureError("KERNEL_VERSION_MISMATCH", f"{manifest.get('kernel_version')!r}")
  if manifest.get("mode_table") != registration.get("mode_table"):
    raise MeasureError(
      "MODE_TABLE_MISMATCH", f"{manifest.get('mode_table')!r} != {registration.get('mode_table')!r}"
    )
  if registration.get("launch_rule") != "vme_frame" or registration.get("class") != "vme":
    raise MeasureError("REGISTRATION_MISMATCH", "the registration is not a vme_frame entry")
  for side in ("ins", "outs"):
    if side not in manifest:
      raise MeasureError("MISSING_FIELD", f"manifest_kernel.{side} is required (nothing is inferred)")
    if not isinstance(manifest[side], list) or not manifest[side]:
      raise MeasureError("MISSING_VIEWS", f"manifest_kernel.{side} must declare its actual views")

  ins = len(manifest["ins"])
  for index, view in enumerate([*manifest["ins"], *manifest["outs"]]):
    side = "ins" if index < ins else "outs"
    shape = view.get("shape")
    if not isinstance(shape, list) or not shape or not all(type(d) is int and d > 0 for d in shape):
      raise MeasureError("BAD_SHAPE", f"{side}[{index}].shape")
    if view.get("dtype") != "bf16":
      raise MeasureError(
        "EXTERNAL_DTYPE_FORBIDDEN" if side == "outs" else "BAD_DTYPE", f"{side}[{index}].dtype"
      )
    if view.get("permission") != ("r" if side == "ins" else "w"):
      raise MeasureError("BAD_PERMISSION", f"{side}[{index}].permission")
    if view.get("actual_view") != f"l1:{index}":
      raise MeasureError("VME_VIEWS_MISMATCH", f"views[{index}].actual_view must be l1:{index}")
  scratch = manifest.get("scratch")
  if not isinstance(scratch, list):
    raise MeasureError("WRONG_TYPE", "manifest_kernel.scratch")
  for index, entry in enumerate(scratch):
    if set(entry) != {"name", "bytes", "bound_source"} or entry["bound_source"] != "static_analysis":
      raise MeasureError(
        "BAD_SCRATCH", f"scratch[{index}] must be {{name, bytes, bound_source: static_analysis}}"
      )
    if not isinstance(entry["bytes"], int) or entry["bytes"] <= 0:
      raise MeasureError("BAD_SCRATCH", f"scratch[{index}].bytes")
  if manifest.get("patch_mask") != []:
    raise MeasureError("PATCH_UNDECLARED", "a C048 kernel patches nothing")
  extra = set(manifest.get("clobber") or []) - ALLOWED_CLOBBER
  if extra:
    raise MeasureError("CLOBBER_UNBOUNDED", f"clobber {sorted(extra)} is outside the controlled set")
  helpers = manifest.get("helpers")
  if not isinstance(helpers, list):
    raise MeasureError("WRONG_TYPE", "manifest_kernel.helpers")
  if helpers and [h["name"] for h in helpers] != list(HELPER_ORDER):
    raise MeasureError("HELPER_ORDER", f"a VME declaration emits exactly {list(HELPER_ORDER)} or none")
  for helper in helpers:
    if helper["csr"] != HELPER_CSR[helper["name"]] or helper["params"] != []:
      raise MeasureError("HELPER_CSR_MISMATCH", f"{helper['name']} must name {HELPER_CSR[helper['name']]}")
  if manifest.get("region") not in (NATIVE_REGION, {"start": False, "end": False, "chains": []}):
    raise MeasureError(
      "REGION_MISMATCH",
      "the binding declares either the native FIRST/CONTINUE/FINAL chain or the leaf truth "
      "{start: false, end: false, chains: []}",
    )
  if not isinstance(manifest.get("events"), dict) or "completion" not in manifest["events"]:
    raise MeasureError("MISSING_EVENT", "completion event is required")

  return {"manifest": manifest, "registration": registration, "scratch": scratch}


def verify_compiled(binding: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
  """The control-plane half: compile the family MLIR and prove the binding views against it."""
  if binding["kernel"] != row["kernel"] or row["source_path"].stem != row["kernel"]:
    raise MeasureError("IDENTITY_MISMATCH", "binding kernel and collection source must name the same image")
  if binding["manifest_kernel"].get("kernel_id") != row["kernel_id"]:
    raise MeasureError(
      "IDENTITY_MISMATCH", f"{binding['manifest_kernel'].get('kernel_id')!r} != {row['kernel_id']!r}"
    )
  control = compile_control(binding, row)
  frame = frame_geometry(binding, row, control, binding["manifest_kernel"].get("scratch") or [])
  return {"control": control, "frame": frame, "row": row}


def frame_geometry(
  binding: dict[str, Any], row: dict[str, Any], control: dict[str, Any], scratch: list[dict[str, Any]]
) -> dict[str, Any]:
  """Frame regions from the ACTUAL compiled Arena layout (operands + scratch buffers), envelope =
  max(offset+size), non-overlap enforced. The binding's scratch entries must be exactly the
  non-operand buffers the layout allocates (a count/byte mismatch is a precise refusal)."""
  regions = [
    {"offset": offset, "bytes": size, "name": name, "from": "compiled_layout"}
    for offset, size, name in control["regions"]
  ]
  layout_scratch = control["scratch_buffers"]
  if len(scratch) != len(layout_scratch):
    raise MeasureError(
      "FRAME_REGIONS_MISMATCH",
      f"the binding declares {len(scratch)} scratch region(s) but the compiled Frame allocates "
      f"{len(layout_scratch)}; the leaf's real scratch must be in manifest_kernel.scratch AND in "
      "the control plane's tile allocs",
    )
  for entry, buffer in zip(scratch, layout_scratch, strict=True):
    size = int(entry["bytes"])
    if size != buffer["bytes"]:
      raise MeasureError(
        "FRAME_REGIONS_MISMATCH",
        f"scratch {entry['name']!r} is {size} B in the binding and {buffer['bytes']} B in the layout",
      )
    regions.append(
      {"offset": buffer["offset"], "bytes": size, "name": entry["name"], "from": "compiled_layout"}
    )
  envelope = 0
  for region in regions:
    if region["offset"] < 0 or region["bytes"] <= 0:
      raise MeasureError("BAD_FRAME_REGION", f"{binding['kernel']}: {region}")
    envelope = max(envelope, region["offset"] + region["bytes"])
  ordered = sorted(regions, key=lambda item: item["offset"])
  from itertools import pairwise

  for left, right in pairwise(ordered):
    if left["offset"] + left["bytes"] > right["offset"]:
      raise MeasureError("FRAME_REGION_OVERLAP", f"{binding['kernel']}: {left} overlaps {right}")
  return {
    "regions": ordered,
    "envelope_bytes": envelope,
    "reserved_bytes": control["reserved_bytes"],
    "covered": envelope <= control["reserved_bytes"],
  }


# ---------------------------------------------------------------------------------------------------
# the real build: leaf host-only evidence, then a stable refusal
# ---------------------------------------------------------------------------------------------------
def slot_table(config: dict[str, Any]) -> list[dict[str, Any]]:
  c = config["constraints"]
  slots = []
  for index, name in enumerate(("A", "B")):
    text_bytes = c["itcm_bytes"] // c["program_slots"]
    data_bytes = c["dtcm_bytes"] // c["program_slots"]
    text_base = mk.ITCM_ORIGIN + index * text_bytes
    data_base = mk.DTCM_ORIGIN + index * data_bytes
    slots.append(
      {
        "name": name,
        "program_id": binding_ir.slot_program_id_map()[name],
        "entry": text_base,
        "text_base": text_base,
        "data_base": data_base,
        "text_bytes_per_slot": text_bytes,
        "data_bytes_per_slot": data_bytes,
        "itcm_region": [text_base, text_base + text_bytes],
        "dtcm_region": [data_base, data_base + data_bytes],
      }
    )
  return slots


def check_link_scripts(row: dict[str, Any], slots: list[dict[str, Any]]) -> None:
  for slot in slots:
    path = row["library_dir"] / f"slot_{slot['name'].lower()}.ld"
    if not path.is_file():
      raise MeasureError("NO_SOURCE", f"link script {path} is absent")
    scalar.check_link_script(path.read_text(), slot, path)


def _modes_used(source: Path) -> set[int]:
  text = source.read_text() + "\n" + (H / "kernels/library/vme_zvt.inc").read_text()
  defines = {name: int(value) for name, value in _RE_MTYPE_EQU.findall(text)}
  return {defines[name] for name in _RE_MTYPE_LI.findall(text) if name in defines}


def _dis(elf: Path, tool: Path) -> str:
  return mk._run([str(tool / "llvm-objdump"), "-d", elf.name], cwd=elf.parent)


def host_only(
  binding: dict[str, Any], config: dict[str, Any], resolved: dict[str, Any], out: Path
) -> dict[str, Any]:
  """Assemble and measure what exists on both slots; write host-only evidence, publish nothing."""
  row = resolved["row"]
  source = row["source_path"]
  if not source.is_file():
    raise MeasureError("NO_SOURCE", f"{source} is absent: no authored image exists")
  if not mk.TOOLCHAIN.is_dir():
    raise MeasureError("NO_TOOLCHAIN", f"{mk.TOOLCHAIN} missing (cn env seed pulls the locked archive)")
  slots = slot_table(config)
  check_link_scripts(row, slots)
  mode_table = row["registration"]["mode_table"]
  sealed = {
    int(mode["mtype"])
    for mode in binding_ir.mode_tables().get(mode_table, {}).get("modes", [])
    if mode.get("enabled", True)
  }
  used = _modes_used(source)
  unsealed = sorted(used - sealed)
  if unsealed:
    raise MeasureError(
      "MODE_NOT_SEALED", f"the source names mtypes {unsealed} outside the sealed table {mode_table}"
    )
  hdir = out / "host_only"
  hdir.mkdir(parents=True, exist_ok=True)
  tool = mk.TOOLCHAIN
  images = []
  bodies: dict[str, bytes] = {}
  for slot in slots:
    build = hdir / slot["name"]
    build.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, build / source.name)
    shutil.copyfile(row["library_dir"] / f"slot_{slot['name'].lower()}.ld", build / "slot.ld")
    shutil.copyfile(H / "kernels/library/vme_zvt.inc", build / "vme_zvt.inc")
    obj = f"{source.stem}.o"
    mk._run(
      [
        str(tool / "clang"),
        "--target=riscv32-unknown-elf",
        f"-march={MARCH}",
        f"-mabi={MABI}",
        "-mcmodel=medany",
        "-ffreestanding",
        "-fno-builtin",
        "-Wa,--no-warn",
        "-I.",
        "-c",
        source.name,
        "-o",
        obj,
      ],
      cwd=build,
    )
    readelf = str(tool / "riscv64-unknown-elf-readelf")
    object_report = mk._run([readelf, "-SW", obj], cwd=build)
    scalar.text_bytes_of(
      scalar.section_table(object_report),
      slot,
      f"slot {slot['name']} object",
      binding["manifest_kernel"]["kernel_id"],
    )
    image = f"{source.stem}.elf"
    try:
      mk._run(
        [
          str(tool / "riscv64-unknown-elf-ld.bfd"),
          "-m",
          "elf32lriscv",
          "-T",
          "slot.ld",
          f"--entry={source.stem}",
          "-o",
          image,
          obj,
        ],
        cwd=build,
      )
    except mk.MeasureError as exc:
      raise MeasureError("LINK_FAILED", f"slot {slot['name']}: {exc.detail}") from exc
    sections = mk._run([readelf, "-SW", "-l", image], cwd=build)
    elf = (build / image).read_bytes()
    body = scalar.check_image(elf, slot, sections, binding["manifest_kernel"]["kernel_id"])
    bodies[slot["name"]] = body
    dis = _dis(build / image, tool)
    (build / f"{source.stem}.dis").write_text(dis)
    csr = sum(
      (word & 0x7F) == 0x73 and (word >> 12 & 7) in (1, 2, 3, 5, 6, 7)
      for (word,) in struct.iter_unpack("<I", body)
    )
    if csr or body[-4:] != b"\x67\x80\x00\x00":
      raise MeasureError("NOT_COMPUTE_LEAF", f"{source.stem} must return and must not issue a CSR")
    images.append(
      {
        "slot": slot["name"],
        "elf": f"{slot['name']}/{image}",
        "image_sha256": _sha(elf),
        "text_bytes": len(body),
        "csr_instructions": csr,
        "last_instruction": "ret",
      }
    )
  if len(set(bodies.values())) != 1:
    raise MeasureError("IMAGE_DIFFERS_BETWEEN_SLOTS", "the slots' text differs")
  report = {
    "schema": "cn_vme_host_only_report/v1",
    "kernel": binding["kernel"],
    "kernel_id": binding["manifest_kernel"]["kernel_id"],
    "native_publish": "refused",
    "declaration": {
      "helpers": [helper["name"] for helper in binding["manifest_kernel"].get("helpers", [])],
      "region": binding["manifest_kernel"].get("region"),
      "launch_descriptors": "forbidden by binding_manifest.vme",
    },
    "source_mtypes": sorted(used),
    "mode_table": mode_table,
    "frame": resolved["frame"],
    "globals": resolved["control"]["globals"],
    "control_plane": {
      "mlir": resolved["control"]["mlir"],
      "artifact_hash": resolved["control"]["fields"]["artifact_hash"],
    },
    "measured": images,
    "slots_identical_text": True,
  }
  path = hdir / "host_resource_report.json"
  path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
  return report


# ---------------------------------------------------------------------------------------------------
# native entry: controlled build variant, declaration audit, sealed package publication
# ---------------------------------------------------------------------------------------------------
NATIVE_MACRO = "CN_VME_NATIVE"
DECL_CSR_NAMES = (
  "nexus.mregion.start",
  "nexus.mregion.end",
  "nexus.mregion.first",
  "nexus.mregion.continue",
  "nexus.mregion.final",
)
TASK_RET_CSR = "nexus.task.ret"
CSR_KIND = {
  "nexus.mregion.start": "REGION_START",
  "nexus.mregion.end": "REGION_END",
  "nexus.mregion.first": "CHAIN_FIRST",
  "nexus.mregion.continue": "CHAIN_CONTINUE",
  "nexus.mregion.final": "CHAIN_FINAL",
}
CHAIN_KINDS = ("CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL")
UPSTREAM_PARAMS = H / "configs/params.d/upstream_coralnpu.json"
_RE_CSR_DEFINE = re.compile(r"^#define (CN_CSR_NEXUS_[A-Z0-9_]+) (0x[0-9a-f]+)$", re.M)
_RE_SYMBOL = re.compile(
  r"^\s*\d+:\s+([0-9a-fA-F]+)\s+\d+\s+\S+\s+\S+\s+\S+\s+\S+\s+(\S+)\s*$", re.M
)
_RE_OBJDUMP = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f]+)\s+(.+?)\s*$", re.M)


def _generated_native_csrs() -> dict[str, dict[str, Any]]:
  """The six carrier CSRs by logical name: layout address + header macro must agree (C017 output)."""
  try:
    layout = {
      str(entry["name"]): int(entry["address"])
      for entry in json.loads((H / "protocol/generated/cn_layout.json").read_text())["csr"]
    }
    macros = dict(_RE_CSR_DEFINE.findall((H / "protocol/generated/cn_messages.h").read_text()))
  except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
    raise MeasureError(
      "GENERATED_CSR_MISSING", f"the generated CSR artifacts are unreadable ({exc})"
    ) from exc
  out: dict[str, dict[str, Any]] = {}
  for name in (*DECL_CSR_NAMES, TASK_RET_CSR):
    if name not in layout:
      raise MeasureError("GENERATED_CSR_MISSING", f"{name} is not allocated by C017")
    macro = f"CN_CSR_{scalar._ident(name)}"
    if macro not in macros or int(macros[macro], 16) != layout[name]:
      raise MeasureError(
        "HELPER_CSR_MISMATCH",
        f"{macro} is {macros.get(macro)} in cn_messages.h but {layout[name]:#05x} in cn_layout.json",
      )
    out[name] = {"address": layout[name], "macro": macro}
  return out


def native_source(binding: dict[str, Any], row: dict[str, Any]) -> Path:
  """Use the source from the validated W5 collection; a leaf alone is never installable."""
  if binding["kernel"] != row["kernel"] or binding["manifest_kernel"]["kernel_id"] != row["kernel_id"]:
    raise MeasureError("IDENTITY_MISMATCH", "native image must match its W5 collection row")
  source = row["source_path"]
  if not source.is_file():
    raise MeasureError("NO_SOURCE", f"{source} is absent")
  if f"#ifdef {NATIVE_MACRO}" not in source.read_text():
    raise MeasureError("NATIVE_SOURCE_UNAVAILABLE", f"{source} carries no {NATIVE_MACRO} variant")
  return source


def _read_symbols(elf: Path, tool: Path) -> dict[str, int]:
  report = mk._run([str(tool / "riscv64-unknown-elf-readelf"), "-sW", elf.name], cwd=elf.parent)
  symbols = {}
  for match in _RE_SYMBOL.finditer(report):
    symbols[match.group(2)] = int(match.group(1), 16)
  return symbols


def asm_ranges_from_symbols(
  symbols: dict[str, int], text_base: int, text_bytes: int
) -> list[list[int]]:
  """The sealed ranges come from the linked image's own __cn_asm_begin_<n>/__cn_asm_end_<n> symbols."""
  begins, ends = {}, {}
  for name, value in symbols.items():
    if name.startswith("__cn_asm_begin_"):
      begins[int(name.rsplit("_", 1)[1])] = value
    elif name.startswith("__cn_asm_end_"):
      ends[int(name.rsplit("_", 1)[1])] = value
  if sorted(begins) != list(range(len(begins))) or sorted(ends) != list(range(len(ends))):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "asm-block symbols are numbered 0..N-1 contiguously")
  if not begins or set(begins) != set(ends):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "each controlled block needs one begin and one end symbol")
  ranges = []
  previous_end = 0
  for index in range(len(begins)):
    begin, end = begins[index] - text_base, ends[index] - text_base
    if begin < 0 or end <= begin or end > text_bytes:
      raise MeasureError("NATIVE_ENTRY_MISMATCH", f"asm block {index} [{begin}, {end}) is outside the text")
    if begin % 4 or end % 4:
      raise MeasureError(
        "NATIVE_ENTRY_MISMATCH", f"asm block {index} endpoints are not instruction boundaries"
      )
    if begin < previous_end:
      raise MeasureError("NATIVE_ENTRY_MISMATCH", f"asm block {index} is not ordered/non-overlapping")
    previous_end = end
    ranges.append([begin, end])
  return ranges


def _is_vtfmm(word: int) -> bool:
  return (
    word & 0x7F == 0x77
    and (word >> 12) & 0x7 == 0b001
    and (word >> 26) & 0x3F == 0b111100
    and (word >> 25) & 1 == 1
  )


def _is_vtzero(word: int) -> bool:
  return (word & ~0xF00) == 0x43E06057


def _is_vtmv_vt(word: int) -> bool:
  return (word & ~0xF8780) == 0x43F06057


def _is_msetmtype(word: int) -> bool:
  return (word & 0x7F) == 0x57 and (word >> 12) & 7 == 7 and (word >> 25) & 0x7F == 0b1000010


def _is_msettn(word: int) -> bool:
  return (word & 0x7F) == 0x57 and (word >> 12) & 7 == 7 and (word >> 25) & 0x7F == 0b1000100


def audit_native(
  body: bytes,
  disassembly: str,
  csrs: dict[str, dict[str, Any]],
  chain_ids: set[int],
  ranges: list[list[int]],
  text_base: int,
) -> dict[str, Any]:
  """Audit the real linked bytes: declaration form/operands/order, seed, chain-per-MAC, drain, END, STOP."""
  words = [word for (word,) in struct.iter_unpack("<I", body)]
  by_address = {int(match.group(1), 16): match.group(3) for match in _RE_OBJDUMP.finditer(disassembly)}
  name_of = {info["address"]: name for name, info in csrs.items()}
  decls: list[tuple[int, str, int]] = []
  for index, word in enumerate(words):
    opcode, funct3, rd = word & 0x7F, (word >> 12) & 7, (word >> 7) & 31
    if opcode == 0x67:
      raise MeasureError("NATIVE_ENTRY_MISMATCH", f"{index * 4:#x}: a task image must STOP, not ret")
    if opcode != 0x73 or funct3 not in (1, 2, 3, 5, 6, 7):
      continue
    csr, uimm = word >> 20, (word >> 15) & 31
    name = name_of.get(csr)
    if name is None or funct3 != 5 or rd != 0:
      raise MeasureError(
        "DECL_ACCESS_FORM",
        f"{index * 4:#x}: a declaration is csrrwi x0, <named CSR>, uimm (got funct3={funct3}, rd={rd})",
      )
    kind = "TASK_RET" if name == TASK_RET_CSR else CSR_KIND[name]
    if kind in ("REGION_START", "REGION_END", "TASK_RET") and uimm != 0:
      raise MeasureError("DECL_OPERAND_OUT_OF_DOMAIN", f"{index * 4:#x}: {kind} uimm={uimm}")
    if kind in CHAIN_KINDS and uimm not in chain_ids:
      raise MeasureError(
        "DECL_OPERAND_OUT_OF_DOMAIN", f"{index * 4:#x}: chain id {uimm} is not in the sealed chain table"
      )
    decls.append((index, kind, uimm))
  kinds = [kind for _i, kind, _u in decls]
  for kind in (*CHAIN_KINDS, "REGION_START", "REGION_END", "TASK_RET"):
    if kinds.count(kind) != 1:
      raise MeasureError(
        "NATIVE_ENTRY_MISMATCH", f"expected exactly one {kind} declaration, found {kinds.count(kind)}"
      )
  position = {kind: index for index, kind, _uimm in decls}
  vtfmm = [index for index, word in enumerate(words) if _is_vtfmm(word)]
  if len(vtfmm) != 3:
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH",
      f"the controlled template is first/continue-site/final (found {len(vtfmm)} MAC sites)",
    )
  for index, kind in zip(vtfmm, CHAIN_KINDS, strict=True):
    if index == 0 or [item[1] for item in decls if item[0] == index - 1] != [kind]:
      raise MeasureError(
        "NATIVE_ENTRY_MISMATCH", f"the VTFMM at {index * 4:#x} is not immediately preceded by {kind}"
      )
  if not (vtfmm[0] < vtfmm[1] < vtfmm[2]):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "the three MAC sites are not in execution text order")
  seeds = [index for index, word in enumerate(words) if _is_vtzero(word)]
  if len(seeds) != 1:
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH", f"exactly one explicit vtzero seed is required (found {len(seeds)})"
    )
  seed = seeds[0]
  start = position["REGION_START"]
  if not (start < seed < vtfmm[0]) or seed != start + 1:
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH",
      "START must precede the explicit seed and be consumed by it, before the first MAC",
    )
  seed_mode_msets = [index for index in range(start) if _is_msetmtype(words[index])]
  if not seed_mode_msets or not _is_msettn(words[start - 1]):
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH", "START must follow the legal seed-mode mset preamble (msetmtype + msettn)"
    )
  if not (position["CHAIN_FIRST"] < position["CHAIN_CONTINUE"] < position["CHAIN_FINAL"] < vtfmm[2]):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "FIRST/CONTINUE/FINAL are not in text order")
  final = position["CHAIN_FINAL"]
  vtmv = [index for index, word in enumerate(words) if _is_vtmv_vt(word) and index > final]
  narrow = sorted(
    (address - text_base) // 4
    for address, text in by_address.items()
    if (address - text_base) // 4 > final and text.startswith("vfncvtbf16.f.f.w")
  )
  stores = sorted(
    (address - text_base) // 4
    for address, text in by_address.items()
    if (address - text_base) // 4 > final and text.startswith("vse16.v")
  )
  if not vtmv or not narrow or not stores:
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH", "the controlled drain (vtmv.v.t -> vfncvtbf16 -> vse16.v) is missing"
    )
  if not (min(vtmv) < min(narrow) < min(stores) and max(stores) > final):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "the controlled drain is not ordered after FINAL")
  end = position["REGION_END"]
  if end <= max(stores):
    raise MeasureError("NATIVE_ENTRY_MISMATCH", "END precedes the final output store")
  task = position["TASK_RET"]
  if task <= end or task != len(words) - 1:
    raise MeasureError(
      "NATIVE_ENTRY_MISMATCH", "task_ret is a separate STOP after END and is the last instruction"
    )
  vset_sites = [
    index * 4
    for index, word in enumerate(words)
    if (word & 0x7F) == 0x57 and (word >> 12) & 7 == 7 and (word >> 25) & 0x7F not in (0x42, 0x44)
  ]
  for site in vset_sites:
    for begin, stop in ranges:
      if begin <= site < stop:
        raise MeasureError(
          "VSET_INSIDE_ASM_BLOCK",
          f"vset* at {site:#x} lies inside the sealed asm range [{begin:#x}, {stop:#x})",
        )
  return {
    "declarations": [
      {"offset": index * 4, "kind": kind, "uimm": uimm} for index, kind, uimm in decls
    ],
    "mac_sites_offsets": [index * 4 for index in vtfmm],
    "seed_offset": seed * 4,
    "vset_offsets": vset_sites,
    "end_offset": end * 4,
    "task_ret_offset": task * 4,
    "text_bytes": len(body),
  }


def independent_target(binding_target: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """The Loader's target: rvv_vlen from the pinned upstream record, context_count from the config."""
  params = {p["name"]: p["value"] for p in json.loads(UPSTREAM_PARAMS.read_text())["params"]}
  return {
    **binding_target,
    "rvv_vlen": params["rvv_vlen_bits"],
    "context_count": config["constraints"]["context_count"],
  }


def _provenance(source: Path) -> dict[str, str]:
  inputs = {
    "source": source.read_text(),
    "vme_zvt.inc": (H / "kernels/library/vme_zvt.inc").read_text(),
    "cn_layout.json": (H / "protocol/generated/cn_layout.json").read_text(),
    "cn_messages.h": (H / "protocol/generated/cn_messages.h").read_text(),
    "carrier": (H / "protocol/w3_vme_decl_carrier_v2.json").read_text(),
  }
  if '#include "vme_tensor_native.inc"' in inputs["source"]:
    inputs["vme_tensor_native.inc"] = (H / "kernels/library/vme_tensor_native.inc").read_text()
  return {
    "builder": json.loads((H / "env/image.lock").read_text())["tag"],
    "toolchain_lock_sha256": json.loads((H / "env/tools.lock").read_text())["rv32_toolchain"]["sha256"],
    "source_sha256": _sha(
      json.dumps(
        {name: _sha(text.encode()) for name, text in inputs.items()}, sort_keys=True
      ).encode()
    ),
  }


def build_native(
  binding: dict[str, Any], config: dict[str, Any], resolved: dict[str, Any], out: Path
) -> dict[str, Any]:
  """Build, audit, seal, reload and release both fixed slots of a native VME kernel."""
  from pipeline_validator.compiled_program import serialize_compiled_program
  from pipeline_validator.package import PackageError, binding_ir, encode, load_file, seal, vme_policy
  from pipeline_validator.package.slot_freeze import freeze_digest, verify_slot_freeze

  row = resolved["row"]
  source = native_source(binding, row)
  slots = slot_table(config)
  check_link_scripts(row, slots)
  csrs = _generated_native_csrs()
  chain_ids = {int(chain["id"]) for chain in binding["manifest_kernel"]["region"]["chains"]}
  if not chain_ids or any(not 0 <= cid <= 31 for cid in chain_ids):
    raise MeasureError("DECL_OPERAND_OUT_OF_DOMAIN", f"chain ids {sorted(chain_ids)} are not 5-bit")
  control, program, hw, sim, actual_bindings = _compile_control_program(binding, row)
  compiled_text = serialize_compiled_program(program)
  if not mk.TOOLCHAIN.is_dir():
    raise MeasureError("NO_TOOLCHAIN", f"{mk.TOOLCHAIN} missing (cn env seed pulls the locked archive)")
  tool = mk.TOOLCHAIN
  out.mkdir(parents=True, exist_ok=True)

  images: dict[str, dict[str, Any]] = {}
  measured: dict[str, bytes] = {}
  for slot in slots:
    build = out / "native" / slot["name"]
    build.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, build / source.name)
    shutil.copyfile(row["library_dir"] / f"slot_{slot['name'].lower()}.ld", build / "slot.ld")
    shutil.copyfile(H / "kernels/library/vme_zvt.inc", build / "vme_zvt.inc")
    shutil.copyfile(H / "kernels/library/vme_tensor_native.inc", build / "vme_tensor_native.inc")
    scalar._cut_csrs(build)
    obj = f"{source.stem}.o"
    elf_name = f"{source.stem}.elf"
    mk._run(
      [
        str(tool / "clang"),
        "--target=riscv32-unknown-elf",
        f"-march={MARCH}",
        f"-mabi={MABI}",
        "-mcmodel=medany",
        "-ffreestanding",
        "-fno-builtin",
        "-Wa,--no-warn",
        "-I.",
        f"-D{NATIVE_MACRO}=1",
        "-c",
        source.name,
        "-o",
        obj,
      ],
      cwd=build,
    )
    readelf = str(tool / "riscv64-unknown-elf-readelf")
    scalar.text_bytes_of(
      scalar.section_table(mk._run([readelf, "-SW", obj], cwd=build)),
      slot,
      f"slot {slot['name']} native object",
      binding["manifest_kernel"]["kernel_id"],
    )
    try:
      mk._run(
        [
          str(tool / "riscv64-unknown-elf-ld.bfd"),
          "-m",
          "elf32lriscv",
          "-T",
          "slot.ld",
          "--entry=_start",
          "-o",
          elf_name,
          obj,
        ],
        cwd=build,
      )
    except MeasureError as exc:
      raise MeasureError("LINK_FAILED", f"slot {slot['name']}: {exc.detail}") from exc
    sections = mk._run([readelf, "-SW", "-l", elf_name], cwd=build)
    elf = (build / elf_name).read_bytes()
    body = scalar.check_image(elf, slot, sections, binding["manifest_kernel"]["kernel_id"])
    measured[slot["name"]] = body
    dis = _dis(build / elf_name, tool)
    (build / f"{source.stem}.dis").write_text(dis)
    ranges = asm_ranges_from_symbols(_read_symbols(build / elf_name, tool), slot["text_base"], len(body))
    audit = audit_native(body, dis, csrs, chain_ids, ranges, slot["text_base"])
    images[slot["name"]] = {
      "slot": slot,
      "elf": elf,
      "body": body,
      "ranges": ranges,
      "audit": audit,
    }
  if len(set(measured.values())) != 1:
    raise MeasureError("IMAGE_DIFFERS_BETWEEN_SLOTS", "the native slots' text differs")

  constraints = config["constraints"]
  freeze = {
    "schema": "cn_slot_freeze/v1",
    "kernel": binding["kernel"],
    "slots": [
      {
        "name": slot["name"],
        "program_id": slot["program_id"],
        "entry": slot["text_base"],
        "text_base": slot["text_base"],
        "text_bytes": len(images[slot["name"]]["body"]),
        "data_base": slot["data_base"],
        "data_bytes": 0,
        "image_sha256": _sha(images[slot["name"]]["elf"]),
        # DTCM slot usage. Tensor staging is in the compiled per-Context Frame, not this slot.
        "stack_bytes": 0,
        "scratch_bytes": 0,
        "spill_bytes": 0,
        "instruction_count": len(images[slot["name"]]["body"]) // 4,
        "elf": f"{slot['name']}/image.elf",
      }
      for slot in slots
    ],
    "slot_geometry": {
      "program_slots": constraints["program_slots"],
      "itcm_bytes": constraints["itcm_bytes"],
      "dtcm_bytes": constraints["dtcm_bytes"],
      "itcm_origin": mk.ITCM_ORIGIN,
      "dtcm_origin": mk.DTCM_ORIGIN,
      "text_bytes_per_slot": slots[0]["text_bytes_per_slot"],
      "data_bytes_per_slot": slots[0]["data_bytes_per_slot"],
      "rule": (
        "slot k owns the k-th equal part of ITCM and DTCM; the link scripts state exactly these regions"
      ),
    },
  }
  commitment = freeze_digest(freeze)
  mode_table = binding["manifest_kernel"]["mode_table"]
  table_sha = binding_ir.mode_table_sources()[mode_table]["sha256"]
  reports: dict[str, dict[str, Any]] = {}
  loaded: dict[str, Any] = {}
  for slot in slots:
    image = images[slot["name"]]
    manifest = binding["manifest_kernel"]
    entry = {
      **manifest,
      "ins": [{k: v for k, v in view.items() if k != "external"} for view in manifest["ins"]],
      "outs": [{k: v for k, v in view.items() if k != "external"} for view in manifest["outs"]],
      "policy_pin": {"table_sha256": table_sha, "policy_sha256": "0" * 64},
      "slot_pin": {
        "slot": slot["name"],
        "program_id": slot["program_id"],
        "freeze_sha256": commitment,
      },
      "native_entry": {"asm_ranges": image["ranges"]},
    }
    package = {
      "package_schema": "cn_package/v1",
      "control_plane": control["fields"],
      "image": {
        "bytes_sha256": _sha(image["elf"]),
        "text_bytes": len(image["body"]),
        "entry": slot["text_base"],
        "link_layout": {
          "text_base": slot["text_base"],
          "text_bytes": len(image["body"]),
          "data_base": slot["data_base"],
          "data_bytes": 0,
        },
        "provenance": _provenance(source),
      },
      "binding_manifest": {"kernels": [entry]},
      "resource_manifest": {
        "text_bytes": len(image["body"]),
        "static_data_bytes": 0,
        "stack_bytes": 0,
        "scratch_bytes": 0,
        "bound_source": "static_analysis",
      },
      "target_fingerprint": binding["target"],
      "numeric_profile_id": binding["numeric_profile_id"],
      "patch_mask": [],
    }
    payload = vme_policy.policy_payload_for(package)
    entry["policy_pin"]["policy_sha256"] = payload.policy_sha256()
    if not payload.is_vme:
      raise MeasureError("POLICY_NOT_VME", f"{binding['kernel']}: the compiled policy is not a VME policy")
    try:
      sealed = seal(
        package,
        compiled_text=compiled_text,
        hw=hw,
        sim=sim,
        actual_bindings=actual_bindings,
        slot_freeze=freeze,
      )
    except PackageError as exc:
      raise MeasureError("SEAL_REFUSED", f"{exc.code}: {exc.detail}") from exc
    slot_dir = out / slot["name"]
    slot_dir.mkdir(parents=True, exist_ok=True)
    (slot_dir / "image.elf").write_bytes(image["elf"])
    (slot_dir / "compiled_program.json").write_text(compiled_text)
    (slot_dir / "package.json").write_text(encode(sealed))
    try:
      loaded[slot["name"]] = load_file(
        slot_dir / "package.json",
        compiled_path=slot_dir / "compiled_program.json",
        hw=hw,
        sim=sim,
        actual_bindings=actual_bindings,
        image_path=slot_dir / "image.elf",
        target=independent_target(binding["target"], config),
        slot_freeze=freeze,
      )
    except PackageError as exc:
      raise MeasureError("LOAD_REFUSED", f"{exc.code}: {exc.detail}") from exc
    reports[slot["name"]] = {
      "package": f"{slot['name']}/package.json",
      "image": f"{slot['name']}/image.elf",
      "package_hash": sealed["package_hash"],
      "image_sha256": sealed["image"]["bytes_sha256"],
      "image_entry": sealed["image"]["entry"],
      "text_bytes": sealed["image"]["text_bytes"],
      "native_entry": sealed["binding_manifest"]["kernels"][0]["native_entry"],
      "policy_sha256": sealed["binding_manifest"]["kernels"][0]["policy_pin"]["policy_sha256"],
    }
  freeze["packages"] = {
    slot["name"]: {
      "path": f"{slot['name']}/package.json",
      "program_id": slot["program_id"],
      "version": binding["manifest_kernel"]["kernel_version"],
      "package_hash": reports[slot["name"]]["package_hash"],
      "image_sha256": reports[slot["name"]]["image_sha256"],
    }
    for slot in slots
  }
  verify_slot_freeze(freeze, loaded)
  (out / "slot_freeze.json").write_text(json.dumps(freeze, indent=2, sort_keys=True) + "\n")
  release = {
    "schema": "cn_program_scenario/v1",
    "name": f"{binding['kernel']}_native",
    "slot_freeze": "slot_freeze.json",
    "slots": {
      slot["name"]: {
        "package": f"{slot['name']}/package.json",
        "package_hash": reports[slot["name"]]["package_hash"],
        "hbm_iova": HBM_PROGRAM_BASE + slot["text_base"],
      }
      for slot in slots
    },
    "launch_bindings": {
      name: {
        "base_iova": binding_.base_iova,
        "size_bytes": binding_.size_bytes,
        "permissions": binding_.permissions,
      }
      for name, binding_ in actual_bindings.items()
    },
    "release": {
      "freeze_sha256": commitment,
      "image_sha256": {slot["name"]: reports[slot["name"]]["image_sha256"] for slot in slots},
    },
  }
  (out / "release.yaml").write_text(yaml.safe_dump(release, sort_keys=False))
  audit_report = {
    "schema": "cn_vme_native_build_report/v1",
    "kernel": binding["kernel"],
    "kernel_id": binding["manifest_kernel"]["kernel_id"],
    "source": str(source.relative_to(H)),
    "frame": resolved["frame"],
    "macro": NATIVE_MACRO,
    "chain_ids": sorted(chain_ids),
    "slots": {
      name: {**images[name]["audit"], "asm_ranges": images[name]["ranges"]} for name in images
    },
    "packages": reports,
    "slot_freeze": {"sha256": commitment, "file": "slot_freeze.json"},
  }
  (out / "native_build_report.json").write_text(json.dumps(audit_report, indent=2, sort_keys=True) + "\n")
  return {
    "packages": reports,
    "release": str(out / "release.yaml"),
    "slot_freeze": str(out / "slot_freeze.json"),
  }
