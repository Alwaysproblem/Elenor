"""C053 / W3-05 native VME E2E driver (`schema: cn_w3_vme_e2e/v1`).

Supports four explicit real-RTL oneTile scenario kinds:
  - ``malignant_numeric``: directed BF16 malignant vectors from the C047 pure-integer oracle
    (`w3_malignant_scenarios.py`) on unmodified sealed C052 packages (`matmul_kblock` under
    `reference`, `matmul_kblock_tail` under `c048_tm12`).
  - ``cancel_in_flight``: legal-interface ``group.admission.cancel`` issued after observing a real
    retired VME instruction inside the region (`VME_DECL_FIRST` or `VTFMM_ALT`); never fabricates
    completion or lease release.
  - ``runtime_fault_bad_digest``: deterministic 1-byte HBM text corruption on sealed
    `matmul_kblock` exercising real RTL install digest fault -> fail-stop -> ordered reset.
  - ``runtime_fault_missing_mset``: Loader-verified `matmul_kblock` whose block-1 `MSETMTYPE`/
    `MSETTN` restore preamble is replaced with `nop` (`0x00000013`) under a matching test-image
    digest so installation succeeds and real RTL `vme_decl_front` trips hardware
    `PFLT_MISSING_RESTORE_PREAMBLE` (F8) -> `policy_reject_trap` -> `FAULT_REPORT` -> fail-stop.

Exit codes strictly follow `cosim.run` (0 PASS, 1 FAIL/FAULT/CANCELLED, 2 INCOMPLETE, 3 input error).
Negative scenarios record `"outcome_satisfied": true` in `report.json` when the exact real RTL
fault/cancel + post-reset quiescence contract holds.
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..compiled_program import parse_compiled_program
from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
from ..loader import load_program
from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package.seal import check_vme_launch
from ..tile_group import TileGroup
from ..workload_ir import parse_workload_ir
from .abi import CN_RETIRE_WORD_NAMES
from .incomplete import write_incomplete
from .native_vme import grade_output
from .program_prepare import PreparedPrograms, load_program_release, prepare_program_release
from .program_service import ProgramImage, ProgramService, TrustedVmeProgramSetup
from .rtl_backend import RtlTileBackend
from .run import (
  EXIT_FAIL,
  EXIT_INCOMPLETE,
  EXIT_PASS,
  MANIFEST_SCHEMA,
  REPO_ROOT,
  REPORT_SCHEMA,
  RUN_END_SCHEMA,
  CosimInputError,
  _fault_records,
  _post_reset_closure,
  _residual_pending,
  _sha256_file,
  _write_json,
  drive_group,
  trusted_vme_setup_for,
)
from .w3_trace_capture import CosimTraceSession, probe_env, trace_summary

SCHEMA = "cn_w3_vme_e2e/v1"
KINDS = ("malignant_numeric", "cancel_in_flight", "runtime_fault_bad_digest", "runtime_fault_missing_mset")

# Sealed opcodes from hardware/coral_nexus/kernels/library/vme_zvt.inc & cn_layout.json.
RISCV_NOP = 0x00000013
VTFMM_MASK, VTFMM_MATCH = 0xFE0070FF, 0xF20010F7
MSETMTYPE_MASK, MSETMTYPE_MATCH = 0xFE00707F, 0x84007057
MSETTN_MASK, MSETTN_MATCH = 0xFE00707F, 0x88007057
CSR_MREGION_START = 1994
CSR_MREGION_END = 1995
CSR_MREGION_FIRST = 1996
CSR_MREGION_CONTINUE = 1997
CSR_MREGION_FINAL = 1998


def _is_csrrwi_x0(word: int, csr: int) -> bool:
  return (word & 0xFFF07FFF) == ((csr << 20) | (0b101 << 12) | 0x73)


def is_vme_decl_first(word: int) -> bool:
  return _is_csrrwi_x0(word, CSR_MREGION_FIRST)


def is_vme_decl_end(word: int) -> bool:
  return _is_csrrwi_x0(word, CSR_MREGION_END)


def is_vtfmm(word: int) -> bool:
  return (word & VTFMM_MASK) == VTFMM_MATCH


def strip_block_mset_preamble(
  text: bytes, asm_ranges: tuple[tuple[int, int], ...], block_index: int = 1
) -> tuple[bytes, list[dict[str, Any]]]:
  """Replace `MSETMTYPE`/`MSETTN` inside `asm_ranges[block_index]` with RISC-V NOP (`0x00000013`)."""
  if block_index < 0 or block_index >= len(asm_ranges):
    raise CosimInputError(f"asm_ranges has {len(asm_ranges)} blocks; cannot strip block {block_index}")
  begin, end = asm_ranges[block_index]
  buf = bytearray(text)
  patched: list[dict[str, Any]] = []
  for off in range(begin, end, 4):
    word = struct.unpack_from("<I", buf, off)[0]
    kind = None
    if (word & MSETMTYPE_MASK) == MSETMTYPE_MATCH:
      kind = "msetmtype"
    elif (word & MSETTN_MASK) == MSETTN_MATCH:
      kind = "msettn"
    if kind is not None:
      struct.pack_into("<I", buf, off, RISCV_NOP)
      patched.append({"offset": off, "kind": kind, "original_word": word, "patched_word": RISCV_NOP})
  if len(patched) < 2:
    raise CosimInputError(
      f"expected at least msetmtype+msettn in asm block {block_index} [{begin:#x},{end:#x}), "
      f"found {len(patched)}"
    )
  return bytes(buf), patched


def _path(value: Any) -> Path:
  if not isinstance(value, str) or not value or Path(value).is_absolute():
    raise CosimInputError("W3 VME scenario requires repo-relative input paths")
  path = (REPO_ROOT / value).resolve()
  if not path.is_relative_to(REPO_ROOT):
    raise CosimInputError(f"W3 VME input path outside repository: {value}")
  return path


def _verify_c2_library(
  target: dict[str, Any], config: Path, library: Path | None, mask: int
) -> tuple[Path, str]:
  if target["name"] != "cs1_c2" or mask != 1 or target["constraints"]["tile_count"] != 1:
    raise CosimInputError("W3 VME acceptance requires the C2 oneTile target and mask 0x1")
  canonical_config = REPO_ROOT / "hardware/coral_nexus/configs/cs1_c2.yaml"
  if config.read_bytes() != canonical_config.read_bytes():
    raise CosimInputError("W3 VME evidence requires the canonical C2 target")
  if library is None or not library.is_file():
    raise CosimInputError("pass --library with the native C2 VME oneTile build")
  meta = json.loads((library.parent / "build_meta.json").read_text())
  digest = _sha256_file(library)
  if (
    meta.get("schema") != "cn_cosim_build/v1"
    or meta.get("vme_native") is not True
    or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_vme_c2.so"
    or (
      meta.get("target"),
      meta.get("context_count"),
      meta.get("constraints_sha256"),
      meta.get("library_sha256"),
    )
    != (target["name"], 2, target["fingerprints"]["constraints_sha256"], digest)
    or "mutation" in meta
  ):
    raise CosimInputError("library build receipt does not match the native C2 target")
  return library, digest


def _compile_sealed_vme_entry(
  root: Path, slot: str, config: Path, expected_kernel: str, expected_mode_table: str
):
  release = load_program_release(root / "release.yaml", root, config_path=config)
  image = release.packages[slot]
  (kernel,) = image.view["binding_manifest"]["kernels"]
  if (
    kernel["kernel_id"] != expected_kernel
    or kernel["mode_table"] != expected_mode_table
    or "native_entry" not in kernel
  ):
    raise CosimInputError(f"{root.name}: package kernel/mode_table mismatch")
  setup = trusted_vme_setup_for(image)
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if image.view["control_plane"]["artifact_hash"] != sealed.artifact_hash:
    raise CosimInputError(f"{root.name}: control plane changed after package validation")
  hw, sim = HardwareConfig().with_overrides(num_tiles=1), SimConfig(fidelity="full_memory", context_count=2)
  bindings = dict(release.bindings)
  program = compile_program(parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  role = check_vme_launch(kernel, entry)
  sealed_role = check_vme_launch(kernel, sealed.entry)
  descriptors = launch_descriptors(role)
  if (
    descriptors != launch_descriptors(sealed_role)
    or role.tile_program.layout != sealed_role.tile_program.layout
  ):
    raise CosimInputError(f"{root.name}: target recompile changed sealed Frame placement or moves")
  assert isinstance(entry, ExecTileGroupTask)
  return release, image, kernel, setup, sealed, hw, sim, bindings, program, entry, role, descriptors


def _run_malignant_case(
  case: Any,
  package_root: Path,
  config: Path,
  library: Path,
  out: Path,
  budget: int,
  manifest: dict[str, Any],
) -> int:
  root = package_root / case.package_dir
  slot = case.launch_slot
  release, image, _kernel, setup, sealed, hw, sim, rel_bindings, program, entry, role, descriptors = (
    _compile_sealed_vme_entry(root, slot, config, case.kernel, case.mode_table)
  )
  bindings = {
    b.name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions) for b in case.bindings
  }
  if bindings != rel_bindings:
    raise CosimInputError(f"{case.name}: release bindings differ from malignant oracle scenario")
  out.mkdir(parents=True, exist_ok=True)
  _write_json(
    out / "manifest.json",
    {
      **manifest,
      "schema": MANIFEST_SCHEMA,
      "kind": "malignant_numeric",
      "case": case.name,
      "package_dir": case.package_dir,
      "kernel": case.kernel,
      "mode_table": case.mode_table,
      "slot": slot,
      "package_hash": image.package_hash,
      "image_sha256": image.view["image"]["bytes_sha256"],
      "policy_sha256": setup.policy_sha256,
      "asm_ranges": [list(r) for r in setup.asm_ranges],
      "release_sha256": _sha256_file(root / "release.yaml"),
      "source_hash": sealed.source_hash,
      "kd01_cells": case.kd01_cells,
      "kd01_divergent_cells": list(case.kd01_divergent_cells),
      "inputs": {k: hashlib.sha256(v).hexdigest() for k, v in case.input_bytes.items()},
    },
  )
  store = ByteStore()
  probe_dir = out / "probe"
  trace = CosimTraceSession(
    out_dir=out / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"w3_{case.name}",
    window_id="w0",
    scenario_id=case.name,
    t_id="T-29",
    notes=f"w3 malignant_numeric {case.name} mode_table={case.mode_table}",
  )
  owners: dict[tuple[int, int], dict[str, Any]] = {}
  result = None
  extra_result = None
  installed: dict[str, Any] = {}
  pending: list[dict[str, Any]] = []
  with probe_env(probe_dir):
    port = RtlTileBackend(
      0, library=library, is_unit_stub=False, vme_setups=(setup,), incomplete_out_dir=out
    )
    try:
      ports = {0: port}
      group = TileGroup(
        hw,
        tracer=trace.tracer,
        fidelity=sim.fidelity,
        context_count=2,
        memory_trace=True,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
      )
      trace.bind(ports)
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= budget:
          raise CosimInputError("profile initialization exceeded run budget")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, bindings)
      prepared = prepare_program_release(release, hbm=group.hbm)
      identity = prepared.attach(group.program_table, 0)[slot]
      group.admission.register_launch(
        entry.binding_id, role_id=role.role_id, identity=identity, descriptors=tuple(descriptors)
      )
      for name, data in case.input_bytes.items():
        store.seed_hbm(bindings[name].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=bindings)

      def sample_owner(cur_cycle: int, machine: TileGroup) -> None:
        trace.step(cur_cycle, machine)
        for t in machine.admission.tickets.values():
          if t.accepted and (t.ctx_slot, t.ctx_generation) not in owners:
            owners[t.ctx_slot, t.ctx_generation] = dict(t.key.to_wire_fields())

      window = drive_group(group, ports, cycle, min(budget, case.max_cycles), after_step=sample_owner)
      if window.incomplete is None:
        result = port.read_vme_result()
        extra_result = port.read_vme_result() if result is not None else None
        installed = port.snapshot()["vme"]
        pending = _residual_pending(group, ports)
    finally:
      port.close()

  if window.incomplete is not None:
    trace_res = trace.finish(end_cycle=window.end_cycle, fault_segment=True, run_checkers=True)
    (out / "retirements.jsonl").write_bytes(window.retire_bytes())
    _write_json(
      out / "native_diagnosis.json",
      {
        "accepted_tasks": list(owners.values()),
        "program": prepared.service.stats,
        "fault_records": _fault_records(group),
        "reset_stage": group.reset_domain.state.name,
        "tile_reset": group.reset_domain.tile_reset_observation(0),
        "backend": window.status,
        "trace": trace_summary(trace_res),
        "manifest_sha256": _sha256_file(out / "manifest.json"),
        "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      },
    )
    write_incomplete(out, window.incomplete)
    return EXIT_INCOMPLETE

  try:
    actual = store.read_hbm(bindings[case.output_binding].base_iova, len(case.expected_output_bytes))
  except MemoryInvariantError:
    actual = None
  trace_res = trace.finish(
    end_cycle=window.end_cycle,
    fault_segment=bool(group.sequencer.faulted),
    final_memory=actual,
    run_checkers=True,
  )
  flags = (
    (result.vme_flags, result.rvv_flags)
    if result is not None and result.flags_valid and result.vme_valid
    else None
  )
  errors = grade_output(
    case.expected_output_bytes, actual, (case.vme_flags_delta, case.rvv_flags_delta), flags
  )
  if pending:
    errors.append("native launch completed with residual pending work")
  if extra_result is not None:
    errors.append("more than one terminal flags snapshot for one launch")
  if result is not None:
    key = owners.get((result.ctx_slot, result.ctx_generation))
    if (
      key is None
      or result.task_key is None
      or result.task_key.to_wire_fields() != key
      or (
        result.program_id,
        result.program_version,
        result.program_epoch,
        result.slot_address,
        result.package_hash,
      )
      != (setup.program_id, setup.version, setup.program_epoch, setup.slot_address, setup.package_hash)
    ):
      errors.append("flags snapshot does not belong to the admitted task and installed image")
  if (
    len(owners) != 1 or not group.sequencer.done or group.sequencer.faulted or group.fault_ring.write_count
  ):
    errors.append("expected one accepted task and clean natural completion")
  mask_bit = 1 << ("A", "B").index(slot)
  if (
    installed["policy_active"] != mask_bit
    or installed["ranges_active"] != mask_bit
    or installed["policy_words_handshaken"] != len(setup.vme_policy_words)
    or installed["range_beats_handshaken"] != len(setup.asm_ranges)
    or installed["policy_streams_complete"] != 1
    or installed["range_streams_complete"] != 1
  ):
    errors.append("DUT did not activate the complete policy and ASM ranges for the installed slot")
  install = prepared.service.stats
  if (
    install["ready"] != 1 or install["install_acks"] != 1 or install["text_bytes_served"] != len(image.text)
  ):
    errors.append("cold install not observed for the complete image")
  macs = 0
  for tile, record in window.retirements:
    pc, word = record.field("pc"), record.field("instruction")
    off = pc - setup.text_base
    if (
      tile
      or (record.field("ctx_slot"), record.field("ctx_generation")) not in owners
      or record.field("trap")
      or off < 0
      or off + 4 > len(image.text)
      or off % 4
      or struct.unpack_from("<I", image.text, off)[0] != word
    ):
      errors.append("retirement does not match the admitted owner and sealed text")
      break
    macs += is_vtfmm(word)
  if macs != case.vtfmm_steps:
    errors.append(f"retired {macs} BF16 MAC instructions, expected {case.vtfmm_steps}")

  verdict = "FAIL" if errors else "PASS"
  (out / "retirements.jsonl").write_bytes(window.retire_bytes())
  if actual is not None:
    (out / "output.bin").write_bytes(actual)
  vme_region_raw_path = out / "probe" / "vme_region_raw.jsonl"
  vme_region_raw_sha = _sha256_file(vme_region_raw_path) if vme_region_raw_path.is_file() else None
  _write_json(
    out / "report.json",
    {
      "schema": REPORT_SCHEMA,
      "kind": "malignant_numeric",
      "verdict": verdict,
      "outcome_satisfied": verdict == "PASS",
      "failures": errors,
      "cycles": window.end_cycle,
      "mode_table": case.mode_table,
      "accepted_tasks": list(owners.values()),
      "install": install,
      "vme_install": installed,
      "credit_ok": window.credit_closed,
      "seq_closed": window.seq_closed,
      "unclosed": window.unclosed,
      "residual_pending": pending,
      "fault_records": _fault_records(group),
      "sequencer_faulted": group.sequencer.faulted,
      "reset_stage": group.reset_domain.state.name,
      "tile_reset": group.reset_domain.tile_reset_observation(0),
      "trace": trace_summary(trace_res),
      "vme_region_raw_sha256": vme_region_raw_sha,
      "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      "macs": macs,
      "kd01_cells": case.kd01_cells,
      "kd01_divergent_cells": list(case.kd01_divergent_cells),
      "expected_output_sha256": hashlib.sha256(case.expected_output_bytes).hexdigest(),
      "actual_output_sha256": hashlib.sha256(actual).hexdigest() if actual is not None else None,
      "expected_vme_flags": case.vme_flags_delta,
      "expected_rvv_flags": case.rvv_flags_delta,
      "observed_flags": None
      if result is None
      else {
        "ctx_slot": result.ctx_slot,
        "ctx_generation": result.ctx_generation,
        "program_id": result.program_id,
        "version": result.program_version,
        "program_epoch": result.program_epoch,
        "slot_address": result.slot_address,
        "package_hash": result.package_hash.hex(),
        "task_key": result.task_key.to_wire_fields() if result.task_key is not None else None,
        "edge": result.edge_ordinal,
        "flags_valid": result.flags_valid,
        "vme_valid": result.vme_valid,
        "vme": result.vme_flags,
        "rvv": result.rvv_flags,
      },
    },
  )
  _write_json(
    out / "run_end.json",
    {
      "schema": RUN_END_SCHEMA,
      "verdict": verdict,
      "controlled_completion": True,
      "manifest_sha256": _sha256_file(out / "manifest.json"),
      "report_sha256": _sha256_file(out / "report.json"),
    },
  )
  return EXIT_FAIL if errors else EXIT_PASS


def _run_negative_vme_case(
  doc: Mapping[str, Any],
  kind: str,
  package_root: Path,
  config: Path,
  library: Path,
  out: Path,
  budget: int,
  manifest: dict[str, Any],
) -> int:
  name = str(doc.get("name") or kind)
  pkg_dir = str(doc.get("package_dir") or "matmul_kblock")
  slot = str(doc.get("launch_slot") or "A")
  kernel_id = str(doc.get("kernel") or "K-MATMUL-KBLOCK")
  mode_table = str(doc.get("mode_table") or "reference")
  root = package_root / pkg_dir
  release, image, _kernel, setup, sealed, hw, sim, bindings, program, entry, role, descriptors = (
    _compile_sealed_vme_entry(root, slot, config, kernel_id, mode_table)
  )

  # Deterministic non-zero input bytes for MAT_A / MAT_B (1.0 in BF16 = 0x3F80).
  input_bytes = {
    bname: b"\x80\x3f" * (b.size_bytes // 2) for bname, b in bindings.items() if "r" in b.permissions
  }

  patched_info: list[dict[str, Any]] = []
  active_setup = setup
  patched_text: bytes | None = None
  corrupt_offset: int | None = None
  if kind == "runtime_fault_bad_digest":
    corrupt_offset = int(doc.get("corrupt_byte_offset", 0))
    if corrupt_offset < 0 or corrupt_offset >= len(image.text):
      raise CosimInputError(f"corrupt_byte_offset {corrupt_offset} outside text")
  elif kind == "runtime_fault_missing_mset":
    block_idx = int(doc.get("strip_asm_block", 1))
    patched_text, patched_info = strip_block_mset_preamble(image.text, setup.asm_ranges, block_idx)
    active_setup = TrustedVmeProgramSetup(
      program_id=setup.program_id,
      version=setup.version,
      package_hash=setup.package_hash,
      program_epoch=setup.program_epoch,
      slot_address=setup.slot_address,
      text_base=setup.text_base,
      text_bytes=len(patched_text),
      text_sha256=hashlib.sha256(patched_text).digest(),
      entry_pc=setup.entry_pc,
      vme_policy_words=setup.vme_policy_words,
      asm_ranges=setup.asm_ranges,
    )

  out.mkdir(parents=True, exist_ok=True)
  _write_json(
    out / "manifest.json",
    {
      **manifest,
      "schema": MANIFEST_SCHEMA,
      "kind": kind,
      "case": name,
      "package_dir": pkg_dir,
      "kernel": kernel_id,
      "mode_table": mode_table,
      "slot": slot,
      "package_hash": image.package_hash,
      "image_sha256": image.view["image"]["bytes_sha256"],
      "policy_sha256": active_setup.policy_sha256,
      "asm_ranges": [list(r) for r in active_setup.asm_ranges],
      "release_sha256": _sha256_file(root / "release.yaml"),
      "source_hash": sealed.source_hash,
      "injection": (
        {"kind": "cancel_in_flight", "trigger": "first_retired_vme_decl_first_or_vtfmm"}
        if kind == "cancel_in_flight"
        else (
          {"kind": "corrupt_program_text_byte", "slot": slot, "offset": corrupt_offset}
          if kind == "runtime_fault_bad_digest"
          else {"kind": "strip_mset_restore_preamble", "slot": slot, "patched_instructions": patched_info}
        )
      ),
      "inputs": {k: hashlib.sha256(v).hexdigest() for k, v in input_bytes.items()},
    },
  )

  store = ByteStore()
  probe_dir = out / "probe"
  t_id = "T-62" if kind != "runtime_fault_bad_digest" else "T-05"
  trace = CosimTraceSession(
    out_dir=out / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"w3_{name}",
    window_id="w0",
    scenario_id=name,
    t_id=t_id,
    config_refs={"inject_plan_ref": kind},
    notes=f"w3 {kind} {name} slot={slot}",
  )
  owners: dict[tuple[int, int], dict[str, Any]] = {}
  cancel_state: dict[str, Any] = {
    "issued": False,
    "cycle": None,
    "trigger_pc": None,
    "trigger_word": None,
    "trigger_edge": None,
  }
  seen_retire_count = 0
  installed: dict[str, Any] = {}
  pending: list[dict[str, Any]] = []
  results_drained: list[Any] = []

  with probe_env(probe_dir):
    port = RtlTileBackend(
      0, library=library, is_unit_stub=False, vme_setups=(active_setup,), incomplete_out_dir=out
    )
    try:
      ports = {0: port}
      group = TileGroup(
        hw,
        tracer=trace.tracer,
        fidelity=sim.fidelity,
        context_count=2,
        memory_trace=True,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
      )
      trace.bind(ports)
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= budget:
          raise CosimInputError("profile initialization exceeded run budget")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, bindings)

      if patched_text is not None:
        # Legally register the runtime-fault test image through ProgramService (no private hacks).
        service = ProgramService(hbm=group.hbm)
        images: dict[str, ProgramImage] = {}
        for s_name, loaded_pkg in release.packages.items():
          (k_row,) = loaded_pkg.view["binding_manifest"]["kernels"]
          pin = k_row["linked_slot"] if "linked_slot" in k_row else k_row["slot_pin"]
          text_blob = patched_text if s_name == slot else loaded_pkg.text
          img = ProgramImage(
            pin["program_id"],
            k_row["kernel_version"],
            bytes.fromhex(loaded_pkg.package_hash),
            0,
            text_blob,
            loaded_pkg.vme_policy.to_setup_words(),
            asm_ranges=tuple(tuple(r) for r in k_row.get("native_entry", {}).get("asm_ranges", ())),
          )
          service.register_image(img, hbm_iova=release.scenario["slots"][s_name]["hbm_iova"])
          images[s_name] = img
        prepared = PreparedPrograms(
          release.scenario, release.packages, images, group.hbm, service, release.storage
        )
      else:
        prepared = prepare_program_release(release, hbm=group.hbm)

      identity = prepared.attach(group.program_table, 0)[slot]
      group.admission.register_launch(
        entry.binding_id, role_id=role.role_id, identity=identity, descriptors=tuple(descriptors)
      )

      if corrupt_offset is not None:
        source_iova = int(release.scenario["slots"][slot]["hbm_iova"])
        addr = source_iova + corrupt_offset
        orig = store.read_hbm(addr, 1)
        store.seed_hbm(addr, bytes([orig[0] ^ 0xFF]))

      for bname, data in input_bytes.items():
        store.seed_hbm(bindings[bname].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=bindings)

      # Track real retired instructions as they arrive via passive observer on trace.observer._records
      # (drive_group pops port retirements before after_step, so reading trace.observer._records
      # inspects only real RTL-retired instructions without touching functional state).
      def after_step(cur_cycle: int, machine: TileGroup) -> None:
        nonlocal seen_retire_count
        trace.step(cur_cycle, machine)
        for t in machine.admission.tickets.values():
          if t.accepted and (t.ctx_slot, t.ctx_generation) not in owners:
            owners[t.ctx_slot, t.ctx_generation] = dict(t.key.to_wire_fields())
        if kind == "cancel_in_flight" and not cancel_state["issued"]:
          records = trace.observer._records
          while seen_retire_count < len(records):
            rec = records[seen_retire_count]
            seen_retire_count += 1
            if rec.get("kind") != "RETIRE_RECORD":
              continue
            payload = rec.get("payload_bytes")
            if not isinstance(payload, (bytes, bytearray)) or len(payload) < 64:
              continue
            # NativeRetirement word[5]=pc (u64 at w[4..5] or check Abi layout: use NativeRetirement fields)
            words = struct.unpack("<16I", payload[:64])
            pc = words[CN_RETIRE_WORD_NAMES.index("pc")]
            word = words[CN_RETIRE_WORD_NAMES.index("instruction")]
            if is_vme_decl_first(word) or is_vtfmm(word):
              rec_seq = rec.get("seq")
              rec_meta = next(
                (m for m in reversed(trace.observer._meta) if m.get("seq") == rec_seq),
                None,
              )
              dut_edge = rec_meta.get("edge_ordinal") if isinstance(rec_meta, dict) else None
              for (tid, tkey), ticket in tuple(machine.admission.tickets.items()):
                if ticket.accepted and ticket.completed_cycle is None:
                  machine.admission.cancel(tid, tkey, cur_cycle)
                  cancel_state.update(
                    issued=True,
                    cycle=cur_cycle,
                    trigger_group_cycle=cur_cycle,
                    trigger_record_seq=rec_seq,
                    trigger_edge_ordinal=dut_edge,
                    trigger_pc=pc,
                    trigger_word=word,
                  )
                  break
              if cancel_state["issued"]:
                break

      window = drive_group(group, ports, cycle, budget, after_step=after_step)
      while True:
        res = port.read_vme_result()
        if res is None:
          break
        results_drained.append(res)
      installed = port.snapshot()["vme"]
      pending = _residual_pending(group, ports)
    finally:
      port.close()

  if window.incomplete is not None:
    trace_res = trace.finish(end_cycle=window.end_cycle, fault_segment=True, run_checkers=True)
    (out / "retirements.jsonl").write_bytes(window.retire_bytes())
    _write_json(
      out / "native_diagnosis.json",
      {
        "kind": kind,
        "cancel_state": cancel_state,
        "accepted_tasks": list(owners.values()),
        "program": prepared.service.stats,
        "fault_records": _fault_records(group),
        "sequencer_done": bool(group.sequencer.done),
        "sequencer_faulted": bool(group.sequencer.faulted),
        "reset_stage": group.reset_domain.state.name,
        "tile_reset": group.reset_domain.tile_reset_observation(0),
        "backend": window.status,
        "trace": trace_summary(trace_res),
        "manifest_sha256": _sha256_file(out / "manifest.json"),
        "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      },
    )
    write_incomplete(out, window.incomplete)
    return EXIT_INCOMPLETE

  trace_res = trace.finish(end_cycle=window.end_cycle, fault_segment=True, run_checkers=True)
  fault_records = _fault_records(group)
  sequencer_faulted = bool(group.sequencer.faulted)
  fault_ring_writes = int(group.fault_ring.write_count)
  reset_stage = group.reset_domain.state.name
  tile_reset = group.reset_domain.tile_reset_observation(0)

  # Inspect real retired instructions & wire TASK_COMPLETION status.
  retired_end_count = 0
  retired_trap_count = 0
  retired_vtfmm_count = 0
  for _tile, record in window.retirements:
    word = record.field("instruction")
    if is_vme_decl_end(word):
      retired_end_count += 1
    if record.field("trap"):
      retired_trap_count += 1
    if is_vtfmm(word):
      retired_vtfmm_count += 1

  # Inspect wire records for TASK_COMPLETION & FAULT_REPORT & CANCEL_TASK & PHASE_SIGNAL(region_done).
  task_completion_statuses: list[Any] = []
  task_completion_fault_refs: list[int] = []
  cancel_wire_count = 0
  fault_report_wire_count = 0
  for rec in trace.observer._records:
    rkind = rec.get("kind")
    if rkind == "CANCEL_TASK" and rec.get("accepted"):
      cancel_wire_count += 1
    elif rkind == "FAULT_REPORT" and rec.get("accepted"):
      fault_report_wire_count += 1
    elif rkind == "TASK_COMPLETION" and rec.get("accepted"):
      from . import wire

      decoded = wire.unpack(rec["payload_bytes"], port=(wire.CHANNELS.index("CTRL"), 1))
      task_completion_statuses.append(decoded.values.get("status"))
      task_completion_fault_refs.append(int(decoded.values.get("first_fault_ref", 0)))

  reset_evidence = _post_reset_closure(group) if sequencer_faulted else None

  errors: list[str] = []
  if pending:
    errors.append(f"residual pending work: {pending}")
  if window.unclosed:
    errors.append(f"unclosed L2 objects: {window.unclosed}")
  if retired_end_count != 0:
    errors.append(f"spurious VME_DECL_END retired ({retired_end_count}) on negative run")

  if kind == "cancel_in_flight":
    if not cancel_state["issued"] or cancel_wire_count < 1:
      errors.append(
        f"CANCEL_TASK was not issued on wire (issued={cancel_state['issued']}, wire={cancel_wire_count})"
      )
    trig_edge = cancel_state.get("trigger_edge_ordinal")
    if not isinstance(trig_edge, int) or trig_edge <= 0:
      errors.append(f"cancel_state missing positive DUT trigger_edge_ordinal: {cancel_state}")
    if "DONE" in task_completion_statuses:
      errors.append(f"cancelled task reported DONE completion: {task_completion_statuses}")
    # Sealed C017 task_terminal is [DONE, ERROR, TIMEOUT, RESET]; CANCEL_TASK closes as TS_RESET
    # with first_fault_ref == 0 and zero tile-originated FAULT_REPORTs on the wire.
    if task_completion_statuses != ["RESET"]:
      errors.append(
        f"clean cancel must complete with sealed C017 ['RESET'], got {task_completion_statuses}"
      )
    if task_completion_fault_refs != [0]:
      errors.append(
        f"clean cancel must carry first_fault_ref == [0], got {task_completion_fault_refs}"
      )
    tile_faults = [r for r in fault_records if int(r.get("tile_id", -1)) >= 0]
    if fault_report_wire_count != 0 or tile_faults:
      errors.append(
        f"spurious tile FAULT_REPORT during clean cancel: wire={fault_report_wire_count}, "
        f"tile_faults={tile_faults}"
      )
    if len(results_drained) != 0:
      errors.append(f"cancelled task published {len(results_drained)} VME_RESULT snapshot(s)")
    if reset_evidence is not None and (
      not reset_evidence["reset_completed"] or reset_evidence["residual_after_reset"] != []
    ):
      errors.append(f"post-cancel reset incomplete: {reset_evidence}")
    verdict = "CANCELLED" if not errors else "FAIL"
  elif kind == "runtime_fault_bad_digest":
    if not sequencer_faulted or fault_ring_writes < 1 or fault_report_wire_count < 1:
      errors.append(
        f"expected real RTL install FAULT_REPORT (faulted={sequencer_faulted}, "
        f"ring={fault_ring_writes}, wire={fault_report_wire_count})"
      )
    if not fault_records or fault_records[0].get("code") != "INVALID_DESCRIPTOR":
      errors.append(f"expected INVALID_DESCRIPTOR fault record, got {fault_records}")
    if len(window.retirements) != 0:
      errors.append(f"bad-digest image retired {len(window.retirements)} instructions, expected 0")
    if (
      reset_evidence is None
      or not reset_evidence["reset_completed"]
      or reset_evidence["residual_after_reset"] != []
    ):
      errors.append(f"post-fault reset closure failed: {reset_evidence}")
    verdict = "FAULT" if not errors else "FAIL"
  else:  # runtime_fault_missing_mset
    if not sequencer_faulted or fault_ring_writes < 1 or fault_report_wire_count < 1:
      errors.append(
        f"expected real RTL missing-mset FAULT_REPORT (faulted={sequencer_faulted}, "
        f"ring={fault_ring_writes}, wire={fault_report_wire_count})"
      )
    if not fault_records:
      errors.append("missing-mset fault produced empty fault_records")
    else:
      fr0 = fault_records[0]
      if (
        fr0.get("context_id") != 0
        or fr0.get("severity") != 1
        or fr0.get("source") != 8
        or fr0.get("engine_id") != 6
        or fr0.get("code") != "ENGINE_INTERNAL_FAULT"
      ):
        errors.append(
          f"missing-mset FAULT_REPORT misattributed: got {fr0}, expected "
          "context_id=0, severity=1, source=8, engine_id=6, code=ENGINE_INTERNAL_FAULT"
        )
    if len(window.retirements) == 0:
      errors.append("missing-mset fault never retired block-0 instructions before trapping")
    if retired_trap_count < 1:
      errors.append("missing-mset fault retired zero trapped instructions")
    if (
      reset_evidence is None
      or not reset_evidence["reset_completed"]
      or reset_evidence["residual_after_reset"] != []
    ):
      errors.append(f"post-fault reset closure failed: {reset_evidence}")
    verdict = "FAULT" if not errors else "FAIL"

  vme_region_raw_path = out / "probe" / "vme_region_raw.jsonl"
  vme_region_raw_sha = _sha256_file(vme_region_raw_path) if vme_region_raw_path.is_file() else None

  outcome_satisfied = len(errors) == 0
  (out / "retirements.jsonl").write_bytes(window.retire_bytes())
  _write_json(
    out / "report.json",
    {
      "schema": REPORT_SCHEMA,
      "kind": kind,
      "verdict": verdict,
      "outcome_satisfied": outcome_satisfied,
      "failures": errors,
      "cycles": window.end_cycle,
      "mode_table": mode_table,
      "accepted_tasks": list(owners.values()),
      "cancel_state": cancel_state,
      "cancel_wire_count": cancel_wire_count,
      "fault_report_wire_count": fault_report_wire_count,
      "task_completion_statuses": task_completion_statuses,
      "task_completion_fault_refs": task_completion_fault_refs,
      "retired_total": len(window.retirements),
      "retired_vtfmm": retired_vtfmm_count,
      "retired_end_count": retired_end_count,
      "retired_trap_count": retired_trap_count,
      "vme_results_count": len(results_drained),
      "install": prepared.service.stats,
      "vme_install": installed,
      "credit_ok": window.credit_closed,
      "seq_closed": window.seq_closed,
      "unclosed": window.unclosed,
      "residual_pending": pending,
      "fault_ring_writes": fault_ring_writes,
      "fault_records": fault_records,
      "sequencer_faulted": sequencer_faulted,
      "reset_stage": reset_stage,
      "tile_reset": tile_reset,
      "reset_closure": reset_evidence,
      "trace": trace_summary(trace_res),
      "vme_region_raw_sha256": vme_region_raw_sha,
      "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
    },
  )
  _write_json(
    out / "run_end.json",
    {
      "schema": RUN_END_SCHEMA,
      "verdict": verdict,
      "controlled_completion": True,
      "manifest_sha256": _sha256_file(out / "manifest.json"),
      "report_sha256": _sha256_file(out / "report.json"),
    },
  )
  # Match cn_one_tile_scalar_smoke/v1 contract: non-PASS (FAULT/CANCELLED/FAIL) exits 1.
  return EXIT_FAIL


def run_plan(
  doc: dict[str, Any],
  scenario: Path,
  config: Path,
  target: dict[str, Any],
  library: Path | None,
  mask: int,
  out: Path,
) -> int:
  if doc.get("schema") != SCHEMA:
    raise CosimInputError(f"unsupported W3 VME scenario schema: {doc.get('schema')!r}")
  kind = doc.get("kind")
  if kind not in KINDS:
    raise CosimInputError(f"unsupported W3 VME scenario kind: {kind!r}")
  library_path, digest = _verify_c2_library(target, config, library, mask)
  package_root = _path(doc.get("package_root"))
  budget = doc.get("max_cycles")
  if type(budget) is not int or budget < 1:
    raise CosimInputError(f"invalid W3 VME max_cycles: {budget!r}")
  manifest = {
    "target": target["name"],
    "rtl_tile_mask": mask,
    "backend": "rtl",
    "scenario_sha256": _sha256_file(scenario),
    "library_sha256": digest,
    "config_sha256": _sha256_file(config),
  }

  if kind == "malignant_numeric":
    oracle_dir = str(REPO_ROOT / "hardware/coral_nexus/verification/oracle")
    if oracle_dir not in sys.path:
      sys.path.insert(0, oracle_dir)
    from w3_malignant_scenarios import ScenarioError, load_w3_malignant_cases

    try:
      cases = load_w3_malignant_cases(scenario)
    except (OSError, ScenarioError) as exc:
      raise CosimInputError(f"invalid malignant VME scenario: {exc}") from exc
    receipts: dict[str, Any] = {}
    rc = EXIT_PASS
    for case in cases:
      directory = out / case.name
      code = _run_malignant_case(case, package_root, config, library_path, directory, budget, manifest)
      rc = max(rc, code)
      receipts[case.name] = {
        "exit_code": code,
        "sha256": _sha256_file(
          directory / ("incomplete.json" if code == EXIT_INCOMPLETE else "run_end.json")
        ),
      }
    _write_json(
      out / "cs1_manifest.json",
      {"schema": "cn_w3_vme_e2e_results/v1", "kind": kind, "cases": receipts, "pass": rc == EXIT_PASS},
    )
    return rc

  # Single-case negative/cancel scenario writes directly into `out`.
  return _run_negative_vme_case(doc, kind, package_root, config, library_path, out, budget, manifest)
