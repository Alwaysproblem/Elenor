"""Publish a cu_frame W5 program only after both independent fixed-slot Loader replays."""

from __future__ import annotations

import hashlib
import json
import re
import struct
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import measure_kernel as mk
import rvv_kernel_build as rvv
import scalar_kernel_build as scalar
import vme_kernel_build as vme
import yaml
from cu_carriers import OPERATION_CSR, CarrierError, allocate, operation_address
from package_build_state import STATES, BuildError

from pipeline_validator.compiled_program import serialize_compiled_program
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding
from pipeline_validator.package import PackageError, encode, load_file, seal
from pipeline_validator.package.binding_ir import H, _fields, canonical, slot_program_id_map
from pipeline_validator.package.cu_frame import (
  bind_progress,
  check_cu_launch,
  derive_cu_frame,
  target_fingerprint,
)
from pipeline_validator.package.cu_policy_contract import (
  OPERATION_SCHEMA,
  R5_SCHEMA,
  SCHEMA,
  V4_SCHEMA,
  V4_TARGETS,
  validate_setup_policy,
)
from pipeline_validator.package.cu_progress import _PARENTS, _form, audit_cu_progress, report_digest
from pipeline_validator.package.instruction_coverage import decode_form
from pipeline_validator.package.seal import elf_exec_symbols
from pipeline_validator.package.slot_freeze import freeze_digest, verify_slot_freeze
from pipeline_validator.workload_ir import parse_workload_ir

LIB = H / "kernels/library"


def _write(path: Path, obj: Any) -> None:
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def _linked_operations(
  text: bytes, address: int | None, operations: Any, *, r5: bool = False
) -> list[dict]:
  """Seal each authored row's smallest half-open span of actual adjacent parent sites.

  With no selector on N=1, a unique step identifies the row. Loader replay checks
  the actual parent, phase, mode and every dynamic use on either path.
  """
  if r5 and operations == []:
    return []
  if not isinstance(operations, list) or not 1 <= len(operations) <= 32:
    raise PackageError("CU_TABLE_EXTENT", "operations")
  linked = []
  fields = ["chain", "step", "mode"]
  if not r5:
    fields.append("operand_group")
  by_step: dict[str, int] = {}
  for i, row in enumerate(operations):
    _fields(row, fields, f"operations[{i}]")
    if address is None:
      step = row["step"]
      if not isinstance(step, str) or step not in _PARENTS.values():
        raise PackageError("CU_OPERATION_STEP", f"operations[{i}].step")
      if step in by_step:
        raise PackageError("CU_N1_AMBIGUOUS_PARENT", f"operations[{i}].step")
      by_step[step] = i
    linked.append({**row, "pc_begin": len(text), "pc_end": 0})
  if len(text) % 4:
    raise PackageError("CU_ENTRY", "ELF.text", "unaligned CU image")
  selector = None if address is None else address << 20 | 5 << 12 | 0x73
  for i, (word,) in enumerate(struct.iter_unpack("<I", text)):
    if selector is None:
      op = _form(word, False)
      if op is None or op not in _PARENTS:
        continue
      index = by_step.get(_PARENTS[op], len(linked))
      parent = i * 4
    else:
      if word & 0xFFF07FFF != selector:
        continue
      index = (word >> 15) & 31
      parent = (i + 1) * 4
    if index >= len(linked):
      raise PackageError("CU_SELECT_ROW", f"ELF.text+{4 * i:#x}")
    permission = linked[index]
    permission["pc_begin"] = min(permission["pc_begin"], parent)
    permission["pc_end"] = parent + 4
  for i, row in enumerate(linked):
    if not row["pc_end"]:
      raise PackageError("CU_OPERATION_UNUSED", f"operations[{i}]")
  return linked


def _linked_r5_views(text_bytes: int, views: Any) -> list[dict]:
  """Both bounds may be omitted for a whole-text view; never repair a partial window."""
  if not isinstance(views, list) or not 1 <= len(views) <= 32:
    raise PackageError("CU_TABLE_EXTENT", "views")
  linked = []
  for i, row in enumerate(views):
    if not isinstance(row, dict) or ("pc_begin" in row) != ("pc_end" in row):
      raise PackageError("CU_VIEW_PC", f"views[{i}]", "both bounds or neither")
    linked.append(row if "pc_begin" in row else {**row, "pc_begin": 0, "pc_end": text_bytes})
  return linked


_CN_OP_MARKER = re.compile(r"^__cn_op_(begin|end)_(\d+)$")
_CN_VIEW_MARKER = re.compile(r"^__cn_view_(begin|end)_(\d+)$")
_CN_LOAD_MARKER = re.compile(r"^__cn_load_([ab])_(begin|end)_(\d+)$")


def _extract_v4_markers(
  elf: bytes,
  *,
  n_ops: int,
  n_views: int,
  chains: Any,
  use_selector: bool,
  task_pairs: int,
) -> tuple[
  dict[int, tuple[int, int]],
  dict[int, tuple[int, int]],
  dict[tuple[int, str], tuple[int, int]],
]:
  """Extract and validate all exec-backed __cn_* PC markers from a linked CU v4 slot ELF."""
  exec_syms, text_bytes = elf_exec_symbols(elf)
  op_raw: dict[int, dict[str, int]] = {}
  view_raw: dict[int, dict[str, int]] = {}
  load_raw: dict[tuple[int, str], dict[str, int]] = {}

  for name, rel in exec_syms.items():
    if not name.startswith("__cn_"):
      continue
    m_op = _CN_OP_MARKER.match(name)
    if m_op:
      bound, idx = m_op.group(1), int(m_op.group(2))
      if use_selector or task_pairs == 0 or idx >= n_ops:
        raise PackageError("CU_OPERATION_PC", "operations", f"illegal or orphan marker {name!r}")
      op_raw.setdefault(idx, {})[bound] = rel
      continue
    m_view = _CN_VIEW_MARKER.match(name)
    if m_view:
      bound, idx = m_view.group(1), int(m_view.group(2))
      if idx >= n_views:
        raise PackageError("CU_VIEW_PC", "views", f"orphan view marker {name!r}")
      view_raw.setdefault(idx, {})[bound] = rel
      continue
    m_load = _CN_LOAD_MARKER.match(name)
    if m_load:
      side, bound, idx = m_load.group(1), m_load.group(2), int(m_load.group(3))
      if (
        not isinstance(chains, list)
        or idx >= len(chains)
        or not isinstance(chains[idx], dict)
        or chains[idx].get("source") != "preload"
      ):
        raise PackageError("CU_PRELOAD_PC", "chains", f"illegal or orphan preload marker {name!r}")
      load_raw.setdefault((idx, side), {})[bound] = rel
      continue
    raise PackageError("CU_OPERATION_PC", "$.image", f"unrecognized CU marker symbol {name!r}")

  def _close_pairs(
    raw: dict[Any, dict[str, int]], code: str, field: str
  ) -> dict[Any, tuple[int, int]]:
    out: dict[Any, tuple[int, int]] = {}
    for key, pair in raw.items():
      if set(pair) != {"begin", "end"}:
        raise PackageError(code, field, f"marker {key!r} requires both begin and end symbols")
      b, e = pair["begin"], pair["end"]
      if (b | e) & 3 or not 0 <= b < e <= text_bytes:
        raise PackageError(code, field, f"marker {key!r} span [{b},{e}) invalid in [0,{text_bytes}]")
      out[key] = (b, e)
    return out

  return (
    _close_pairs(op_raw, "CU_OPERATION_PC", "operations"),
    _close_pairs(view_raw, "CU_VIEW_PC", "views"),
    _close_pairs(load_raw, "CU_PRELOAD_PC", "chains"),
  )


def _linked_v4_operations(
  text: bytes,
  address: int | None,
  operations: Any,
  chains: Any,
  op_markers: dict[int, tuple[int, int]],
) -> list[dict]:
  """Link v4 operations per slot: N>=2 via SELECT + step check; N==1 via disjoint windows/markers."""
  if operations == []:
    return []
  if not isinstance(operations, list) or not 1 <= len(operations) <= 32:
    raise PackageError("CU_TABLE_EXTENT", "operations")
  if not isinstance(chains, list):
    raise PackageError("CU_TABLE", "chains")
  if len(text) % 4:
    raise PackageError("CU_ENTRY", "ELF.text", "unaligned CU image")
  words = [w for (w,) in struct.iter_unpack("<I", text)]

  if address is not None:
    linked: list[dict] = []
    for i, row in enumerate(operations):
      _fields(row, ["chain", "step", "mode"], f"operations[{i}]")
      linked.append({**row, "pc_begin": len(text), "pc_end": 0})
    selector = address << 20 | 5 << 12 | 0x73
    for i, word in enumerate(words):
      if word & 0xFFF07FFF != selector:
        continue
      if i + 1 >= len(words):
        raise PackageError("CU_SELECT_PENDING", f"ELF.text+{4 * i:#x}", "SELECT at end of text")
      index = (word >> 15) & 31
      if index >= len(linked):
        raise PackageError("CU_SELECT_ROW", f"ELF.text+{4 * i:#x}")
      next_form = _form(words[i + 1], True)
      if next_form is None or _PARENTS.get(next_form) != linked[index]["step"]:
        raise PackageError(
          "CU_SELECT_MISMATCH",
          f"ELF.text+{4 * (i + 1):#x}",
          f"instruction after SELECT ({next_form!r}) does not match step {linked[index]['step']!r}",
        )
      parent_pc = (i + 1) * 4
      linked[index]["pc_begin"] = min(linked[index]["pc_begin"], parent_pc)
      linked[index]["pc_end"] = parent_pc + 4
    for i, row in enumerate(linked):
      if not row["pc_end"]:
        raise PackageError("CU_OPERATION_UNUSED", f"operations[{i}]")
    return linked

  # N == 1 (no SELECT CSR): forbid selector instruction, decode all parent sites, verify disjointness.
  all_parents: dict[int, str] = {}
  for i, word in enumerate(words):
    op = _form(word, True)
    if op == "nexus.cu.chain.select":
      raise PackageError("CU_N1_SELECTOR_FORBIDDEN", f"ELF.text+{4 * i:#x}", "N=1 forbids SELECT CSR")
    if op in _PARENTS:
      all_parents[4 * i] = _PARENTS[op]

  step_counts = Counter(
    row["step"] for row in operations if isinstance(row, dict) and isinstance(row.get("step"), str)
  )
  linked = []
  raw_spans_by_key: dict[tuple[int, str], list[tuple[int, int]]] = {}
  tight_spans_by_key: dict[tuple[int, str], list[tuple[int, int]]] = {}
  for i, row in enumerate(operations):
    _fields(
      row,
      ["chain", "step", "mode"],
      f"operations[{i}]",
      allowed=["chain", "step", "mode", "pc_begin", "pc_end"],
    )
    has_b, has_e = "pc_begin" in row, "pc_end" in row
    if has_b != has_e:
      raise PackageError("CU_OPERATION_PC", f"operations[{i}]", "both pc_begin and pc_end or neither")
    if has_b and i in op_markers:
      raise PackageError(
        "CU_OPERATION_PC", f"operations[{i}]", "dual authority: both explicit pc bounds and ELF markers"
      )
    c_idx = row["chain"]
    if (
      type(c_idx) is not int
      or not 0 <= c_idx < len(chains)
      or not isinstance(chains[c_idx], dict)
      or type(chains[c_idx].get("phase")) is not int
    ):
      raise PackageError("CU_RANGE", f"operations[{i}].chain")
    step = row["step"]
    if not isinstance(step, str) or step not in _PARENTS.values():
      raise PackageError("CU_OPERATION_STEP", f"operations[{i}].step")
    if has_b:
      raw_b, raw_e = row["pc_begin"], row["pc_end"]
      if (
        type(raw_b) is not int
        or type(raw_e) is not int
        or (raw_b | raw_e) & 3
        or not 0 <= raw_b < raw_e <= len(text)
      ):
        raise PackageError("CU_OPERATION_PC", f"operations[{i}]", "invalid explicit N=1 pc window")
    elif i in op_markers:
      raw_b, raw_e = op_markers[i]
    elif step_counts[step] == 1:
      raw_b, raw_e = 0, len(text)
    else:
      raise PackageError(
        "CU_N1_AMBIGUOUS_PARENT",
        f"operations[{i}].step",
        "N=1 multiple rows for same step require disjoint pc windows or __cn_op markers",
      )
    matched = [pc for pc, st in all_parents.items() if raw_b <= pc < raw_e and st == step]
    if not matched:
      raise PackageError("CU_OPERATION_UNUSED", f"operations[{i}]", "no matching parent in N=1 window")
    tight_b, tight_e = min(matched), max(matched) + 4
    key = (int(chains[c_idx]["phase"]), step)
    for spans, span in ((raw_spans_by_key, (raw_b, raw_e)), (tight_spans_by_key, (tight_b, tight_e))):
      for prev_b, prev_e in spans.setdefault(key, []):
        if span[0] < prev_e and prev_b < span[1]:
          raise PackageError(
            "CU_N1_AMBIGUOUS_PARENT",
            f"operations[{i}]",
            f"overlapping N=1 spans {span} and {(prev_b, prev_e)} for {key}",
          )
      spans[key].append(span)
    linked.append(
      {"chain": c_idx, "step": step, "mode": row["mode"], "pc_begin": tight_b, "pc_end": tight_e}
    )

  for pc, st in all_parents.items():
    if not any(row["step"] == st and row["pc_begin"] <= pc < row["pc_end"] for row in linked):
      raise PackageError("CU_SELECT_ROW", f"ELF.text+{pc:#x}", f"unclaimed N=1 {st} parent instruction")
  return linked


def _linked_v4_views(
  text_bytes: int, views: Any, view_markers: dict[int, tuple[int, int]]
) -> list[dict]:
  """Link v4 views from ELF markers, explicit bounds, or whole text; reject dual/half bounds."""
  if not isinstance(views, list) or not 1 <= len(views) <= 32:
    raise PackageError("CU_TABLE_EXTENT", "views")
  linked: list[dict] = []
  for i, row in enumerate(views):
    if not isinstance(row, dict) or ("pc_begin" in row) != ("pc_end" in row):
      raise PackageError("CU_VIEW_PC", f"views[{i}]", "both bounds or neither")
    if "pc_begin" in row and i in view_markers:
      raise PackageError(
        "CU_VIEW_PC", f"views[{i}]", "dual authority: both explicit pc bounds and ELF markers"
      )
    if i in view_markers:
      b, e = view_markers[i]
      linked.append({**row, "pc_begin": b, "pc_end": e})
    elif "pc_begin" in row:
      linked.append(dict(row))
    else:
      linked.append({**row, "pc_begin": 0, "pc_end": text_bytes})
  return linked


def _linked_v4_chains(
  text: bytes, chains: Any, load_markers: dict[tuple[int, str], tuple[int, int]]
) -> list[dict]:
  """Link v4 PRELOAD load_a/load_b PC windows per slot and decode-verify actual vle16.v sites."""
  if not isinstance(chains, list):
    raise PackageError("CU_TABLE", "chains")
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  linked: list[dict] = []
  for c_idx, row in enumerate(chains):
    if not isinstance(row, dict):
      raise PackageError("CU_TABLE", f"chains[{c_idx}]")
    if row.get("source") != "preload":
      linked.append(dict(row))
      continue
    out_row = dict(row)
    for side in ("a", "b"):
      kb, ke = f"load_{side}_begin", f"load_{side}_end"
      has_b, has_e = kb in out_row, ke in out_row
      if has_b != has_e:
        raise PackageError("CU_PRELOAD_PC", f"chains[{c_idx}].{kb}", "both load bounds or neither")
      has_m = (c_idx, side) in load_markers
      if has_b and has_m:
        raise PackageError(
          "CU_PRELOAD_PC",
          f"chains[{c_idx}].{kb}",
          "dual authority: both explicit load bounds and ELF markers",
        )
      if has_m:
        rb, re_pc = load_markers[(c_idx, side)]
        vle_pcs = [pc for pc in range(rb, re_pc, 4) if decode_form(words[pc // 4]) == "vle16.v"]
        if not vle_pcs:
          raise PackageError("CU_PRELOAD_PC", f"chains[{c_idx}].{kb}", "no vle16.v inside marked span")
        out_row[kb] = min(vle_pcs)
        out_row[ke] = max(vle_pcs) + 4
      elif has_b:
        rb, re_pc = out_row[kb], out_row[ke]
        if (
          type(rb) is not int
          or type(re_pc) is not int
          or (rb | re_pc) & 3
          or not 0 <= rb < re_pc <= len(text)
        ):
          raise PackageError("CU_PRELOAD_PC", f"chains[{c_idx}].{kb}", "invalid explicit preload span")
        vle_pcs = [pc for pc in range(rb, re_pc, 4) if decode_form(words[pc // 4]) == "vle16.v"]
        if not vle_pcs:
          raise PackageError("CU_PRELOAD_PC", f"chains[{c_idx}].{kb}", "no vle16.v inside explicit span")
      else:
        raise PackageError(
          "CU_PRELOAD_PC", f"chains[{c_idx}].{kb}", "preload chain requires load bounds or ELF markers"
        )
    linked.append(out_row)
  return linked


def build(binding: dict, config: dict, out: Path) -> dict:
  # The public dispatcher has already selected the entry class, not a kernel allow-list.

  state = "AUTHORED"
  try:
    if not isinstance(config, dict):
      raise PackageError("CU_TARGET", "$.target")
    fp = target_fingerprint(config)
    required = [
      "schema",
      "kernel",
      "layout",
      "numeric_profile_id",
      "target",
      "patch_mask",
      "manifest_kernel",
    ]
    _fields(binding, required, "$", allowed=[*required, "assembly"])
    stem = binding["kernel"]
    assembly = binding.get("assembly", stem)
    authored = binding["manifest_kernel"]
    _fields(
      authored,
      ["entry_class", "kernel_id", "kernel_version", "source_node", "ins", "outs", "setup_policy"],
      "$.manifest_kernel",
    )
    if binding["schema"] != "cn_binding/v1":
      raise PackageError("CU_BINDING", "$.schema", "expected cn_binding/v1")
    if authored["entry_class"] != "cu_frame":
      raise PackageError("CU_ENTRY_CLASS", "$.manifest_kernel.entry_class")
    if (
      any(
        not isinstance(s, str) or not re.fullmatch(r"[A-Za-z_]\w*", s, re.ASCII) for s in (stem, assembly)
      )
      or binding["layout"] != ["A", "B"]
      or binding["patch_mask"] != []
    ):
      raise PackageError(
        "CU_BINDING", "$", "two fixed slots, a source stem and no runtime patching are required"
      )
    if (
      binding["target"] != config["name"]
      or binding["numeric_profile_id"] != config["capabilities"]["numeric_profile_id"]
    ):
      raise PackageError("CU_TARGET", "$.target")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
      raise PackageError("OUTPUT_NOT_EMPTY", str(out))
    directory = LIB / "cu"
    # Different schedules can share a control plane. The linked text, its inputs
    # and the freshly derived selector windows are still independently sealed.
    source = directory / f"{assembly}.S"
    mlir = directory / f"{stem}.mlir"
    slots_config = {
      "constraints": {
        **config["memory"],
        "context_count": fp["context_count"],
        "program_slots": len(slot_program_id_map()),
      }
    }
    slots = vme.slot_table(slots_config)
    vme.check_link_scripts({"library_dir": directory}, slots)
    tool = rvv._toolchain()
    hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
    state = "COMPILED"
    mlir_bytes = mlir.read_bytes()
    prog = compile_program(parse_workload_ir(mlir_bytes.decode("utf-8")), hw, sim)
    task = prog.entry
    if not isinstance(task, ExecTileGroupTask) or len(task.role_bindings) != 1:
      raise PackageError("CU_CONTROL_PLANE", str(mlir))
    role = next(iter(task.role_bindings.values()))
    frame = derive_cu_frame(role)
    target_hash = fp["capabilities_sha256"]
    bindings = {}
    views = []
    limits = []
    gs = {g.name: g for g in task.global_inputs}
    for side in ("ins", "outs"):
      if not isinstance(authored[side], list) or not authored[side]:
        raise PackageError("CU_VIEW", side)
      for j, v in enumerate(authored[side]):
        if not isinstance(v, dict) or not isinstance(v.get("external"), str) or v["external"] not in gs:
          raise PackageError("CU_MOVE_UNBOUND", side)
        g = gs[v["external"]]
        access = "r" if side == "ins" else "w"
        if (
          g.name in bindings
          or v.get("permission") != access
          or not isinstance(v.get("shape"), list)
          or tuple(v["shape"]) != g.dims
          or v.get("dtype") != g.dtype
        ):
          raise PackageError("CU_MOVE_UNBOUND", side)
        bindings[g.name] = GlobalBinding(
          g.name, rvv.HBM_BASE[side] + j * rvv.HBM_STRIDE, g.size_bytes, access
        )
        limits.append({"name": g.name, "byte_length": g.size_bytes, "access": access})
        views.append({k: x for k, x in v.items() if k != "external"})
    setup = authored["setup_policy"]
    if not isinstance(setup, dict):
      raise PackageError("WRONG_TYPE", "$.manifest_kernel.setup_policy", "expected an object")
    operation = setup.get("schema") == OPERATION_SCHEMA
    r5 = setup.get("schema") == R5_SCHEMA
    v4 = setup.get("schema") == V4_SCHEMA
    if v4:
      if config["name"] not in V4_TARGETS:
        raise PackageError("CU_TARGET", "$.target", "v4 requires cu_c2_n1..4")
      for key in ("values", "chain_inputs", "last_use"):
        if key not in setup:
          raise PackageError(
            "CU_POLICY_VERSION",
            f"$.manifest_kernel.setup_policy.{key}",
            "v4 setup_policy requires values, chain_inputs and last_use",
          )
    required_setup = ["task_pairs", "actions", "events"]
    if operation or r5 or v4:
      required_setup.extend(("schema", "operations"))
    elif "schema" in setup:
      raise PackageError("CU_POLICY_VERSION", "$.manifest_kernel.setup_policy.schema")
    if r5:
      required_setup.extend(("views", "chains", "outputs"))
    if v4:
      required_setup.extend(("views", "chains", "values", "chain_inputs", "outputs", "last_use"))
    _fields(setup, required_setup, "$.manifest_kernel.setup_policy")
    policy = {
      "schema": SCHEMA,
      **setup,
      "target_sha256": target_hash,
      "frame_bytes": frame["reserved_bytes"],
      "bindings": limits,
    }
    if r5 or v4:
      policy["entry_class"] = "cu_frame"
    if not operation and not r5 and not v4:
      validate_setup_policy(
        policy, target=config, expected_sha256=hashlib.sha256(canonical(policy)).hexdigest()
      )
    ni = len(authored["ins"])
    entry = {
      **authored,
      "ins": views[:ni],
      "outs": views[ni:],
      "setup_policy": policy,
      "frame_envelope": frame,
    }
    if not operation and not r5 and not v4:
      check_cu_launch(entry, task)
    field_pin = {
      "schema_version": prog.schema_version,
      "compiler_abi": prog.compiler_abi,
      "artifact_hash": prog.artifact_hash,
      "source_hash": prog.source_hash,
    }
    compiled = serialize_compiled_program(prog)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix=".cu-package-") as temp:
      stage = Path(temp) / "release"
      stage.mkdir()
      images = {}
      reports = {}
      policies = {}
      rows = []
      csrs, _ = allocate()
      use_selector = operation or ((r5 or v4) and config["capabilities"]["physical_instance_count"] >= 2)
      selector = operation_address() if use_selector else None
      if selector is not None:
        csrs.append({"name": OPERATION_CSR, "address": selector})
      csr_text = "".join(
        f"#define CN_CSR_{r['name'].upper().replace('.', '_')} {r['address']}\n"
        for r in csrs
        if r["name"].startswith("nexus.cu.")
      )
      source_bytes = source.read_bytes()
      source_text = source_bytes.decode("utf-8")
      includes = [LIB / "vme_zvt.inc", LIB / "c049_rvv.inc"]
      includes.extend(p for p in directory.glob("*.inc") if f'"{p.name}"' in source_text)
      slot_scripts = {s["name"]: directory / f"slot_{s['name'].lower()}.ld" for s in slots}
      raw_files: dict[Path, bytes] = {source: source_bytes, mlir: mlir_bytes}
      for p in (*includes, *slot_scripts.values(), H / "protocol/generated/cn_messages.h"):
        if p not in raw_files:
          raw_files[p] = p.read_bytes()
      hashes = {p.name: hashlib.sha256(raw_files[p]).hexdigest() for p in raw_files}
      hashes["cu_csrs.inc"] = hashlib.sha256(csr_text.encode()).hexdigest()
      provenance = {
        "builder": json.loads((H / "env/image.lock").read_bytes())["tag"],
        "toolchain_lock_sha256": json.loads((H / "env/tools.lock").read_bytes())["rv32_toolchain"][
          "sha256"
        ],
        "source_sha256": hashlib.sha256(canonical(hashes)).hexdigest(),
      }
      state = "MEASURED"
      for slot in slots:
        label = slot["name"]
        work = stage / "measure" / label
        work.mkdir(parents=True)
        dest = stage / label
        dest.mkdir()
        (work / source.name).write_bytes(raw_files[source])
        (work / "slot.ld").write_bytes(raw_files[slot_scripts[label]])
        scalar._cut_csrs(work)
        (work / "cu_csrs.inc").write_text(csr_text)
        for inc in includes:
          (work / inc.name).write_bytes(raw_files[inc])
        elf, text = rvv.link_slot_text(source, work, slot, authored["kernel_id"], tool)
        linked = policy
        if v4:
          op_markers, view_markers, load_markers = _extract_v4_markers(
            elf,
            n_ops=len(setup["operations"]) if isinstance(setup["operations"], list) else 0,
            n_views=len(setup["views"]) if isinstance(setup["views"], list) else 0,
            chains=setup["chains"],
            use_selector=use_selector,
            task_pairs=setup["task_pairs"] if type(setup["task_pairs"]) is int else 0,
          )
          linked = {
            **policy,
            "operations": _linked_v4_operations(
              text, selector, setup["operations"], setup["chains"], op_markers
            ),
            "views": _linked_v4_views(len(text), setup["views"], view_markers),
            "chains": _linked_v4_chains(text, setup["chains"], load_markers),
          }
        elif operation or r5:
          linked = {**policy, "operations": _linked_operations(text, selector, setup["operations"], r5=r5)}
          if r5:
            linked["views"] = _linked_r5_views(len(text), setup["views"])
        rep = audit_cu_progress(text, entry_offset=0, policy=linked, frame_envelope=frame, target=config)
        if operation or r5 or v4:
          check_cu_launch({**entry, "setup_policy": linked}, task)
        policies[label] = linked
        reports[label] = rep
        images[label] = elf
        (dest / "image.elf").write_bytes(elf)
        (dest / "compiled_program.json").write_text(compiled)
        rows.append(
          {
            "name": label,
            "program_id": slot["program_id"],
            "entry": slot["text_base"],
            "text_base": slot["text_base"],
            "text_bytes": len(text),
            "data_base": slot["data_base"],
            "data_bytes": 0,
            "image_sha256": hashlib.sha256(elf).hexdigest(),
          }
        )
      state = "RECHECKED"
      live = max(r["offset"] + r["size_bytes"] for r in frame["regions"])
      banks = scalar.bank_proof(slots_config, live, reserved_bytes=frame["reserved_bytes"])
      memory = config["memory"]
      geom = {
        "itcm_origin": mk.ITCM_ORIGIN,
        "dtcm_origin": mk.DTCM_ORIGIN,
        "itcm_bytes": memory["itcm_bytes"],
        "dtcm_bytes": memory["dtcm_bytes"],
        "program_slots": len(slots),
        "text_bytes_per_slot": slots[0]["text_bytes_per_slot"],
        "data_bytes_per_slot": slots[0]["data_bytes_per_slot"],
      }
      freeze = {
        "schema": "cn_slot_freeze/v1",
        "kernel": stem,
        "kernel_id": entry["kernel_id"],
        "kernel_version": entry["kernel_version"],
        "slots": rows,
        "slot_geometry": geom,
        "bank_capacity": banks,
        "provenance": provenance,
      }
      pin = freeze_digest(freeze)
      loaded = {}
      index = {}
      encoded_packages: dict[str, str] = {}
      scratch = sum(r["size_bytes"] for r in frame["regions"] if r["kind"] == "scratch")
      for row in rows:
        state = "RECHECKED"
        label = row["name"]
        layout = {k: row[k] for k in ("text_base", "text_bytes", "data_base", "data_bytes")}
        link = {k: v for k, v in row.items() if k != "name"} | {"slot": label, "freeze_sha256": pin}
        rep = bind_progress(
          reports[label],
          policy=policies[label],
          link=link,
          control=field_pin,
          kernel_version=authored["kernel_version"],
          frame=frame,
        )
        _write(stage / label / "cu_progress.json", rep)
        k = {
          **entry,
          "setup_policy": policies[label],
          "linked_slot": link,
          "cu_progress": {"version": rep["version"], "sha256": report_digest(rep)},
        }
        body = {
          "package_schema": "cn_package/v1",
          "control_plane": field_pin,
          "image": {
            "bytes_sha256": row["image_sha256"],
            "entry": row["entry"],
            "text_bytes": row["text_bytes"],
            "link_layout": layout,
            "provenance": provenance,
          },
          "target_fingerprint": fp,
          "numeric_profile_id": binding["numeric_profile_id"],
          "binding_manifest": {"kernels": [k]},
          "patch_mask": [],
          "resource_manifest": {
            "text_bytes": row["text_bytes"],
            "static_data_bytes": 0,
            "stack_bytes": rep["stack_bytes"],
            "scratch_bytes": scratch - rep["stack_bytes"],
            "bound_source": "static_analysis",
          },
        }
        state = "SEALED"
        pkg = seal(
          body,
          compiled_text=compiled,
          hw=hw,
          sim=sim,
          actual_bindings=bindings,
          slot_freeze=freeze,
          image_bytes=images[label],
          target=config,
        )
        encoded = encode(pkg)
        encoded_packages[label] = encoded
        (stage / label / "package.json").write_text(encoded)
        index[label] = {
          "path": f"{label}/package.json",
          "program_id": row["program_id"],
          "version": entry["kernel_version"],
          "package_hash": pkg["package_hash"],
          "image_sha256": row["image_sha256"],
        }
      freeze["packages"] = index
      _write(stage / "slot_freeze.json", freeze)
      state = "LOADED"
      for label in index:
        dest = stage / label
        loaded[label] = load_file(
          dest / "package.json",
          compiled_path=dest / "compiled_program.json",
          hw=hw,
          sim=sim,
          actual_bindings=bindings,
          image_path=dest / "image.elf",
          target=config,
          slot_freeze=freeze,
        )
      verify_slot_freeze(freeze, loaded)
      release = {
        "schema": "cn_program_scenario/v1",
        "name": stem,
        "slot_freeze": "slot_freeze.json",
        "slots": {
          r["name"]: {
            "package": index[r["name"]]["path"],
            "package_hash": index[r["name"]]["package_hash"],
            "hbm_iova": rvv.HBM_PROGRAM_BASE + r["text_base"],
          }
          for r in rows
        },
        "launch_bindings": {
          n: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
          for n, b in bindings.items()
        },
        "release": {"freeze_sha256": pin, "image_sha256": {r["name"]: r["image_sha256"] for r in rows}},
      }
      (stage / "release.yaml").write_text(yaml.safe_dump(release, sort_keys=False))
      report = {
        "schema": "cn_cu_package_build/v1",
        "states": list(STATES),
        "packages": index,
        "reload_identical": all(encode(p.to_dict()) == encoded_packages[s] for s, p in loaded.items()),
        "target_sha256": target_hash,
      }
      if not report["reload_identical"]:
        raise PackageError("CU_RELOAD_MISMATCH", "$.slots")
      _write(stage / "cu_build_report.json", report)
      stage.rename(out)
      return report
  except PackageError as exc:
    raise BuildError(state, exc.code, str(exc)) from exc
  except (mk.MeasureError, CarrierError) as exc:
    raise BuildError(state, exc.code, exc.detail) from exc
  except OSError as exc:
    raise BuildError(state, "CU_BUILD_IO", str(exc)) from exc
