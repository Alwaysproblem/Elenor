"""CS1 C2 native VME acceptance. Inputs enter HBM; only RTL can write the result Frame."""

from __future__ import annotations

import hashlib
import json
import struct
import sys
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
from .incomplete import write_incomplete
from .program_prepare import load_program_release, prepare_program_release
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
  _residual_pending,
  _sha256_file,
  _write_json,
  compare_bytes_exact,
  drive_group,
  trusted_vme_setup_for,
)
from .w3_trace_capture import CosimTraceSession, probe_env, trace_summary

SCHEMA = "cn_vme_onetile/v1"


def _path(value: Any) -> Path:
  if not isinstance(value, str) or not value or Path(value).is_absolute():
    raise CosimInputError("VME plan requires repo-relative input paths")
  path = (REPO_ROOT / value).resolve()
  if not path.is_relative_to(REPO_ROOT):
    raise CosimInputError(f"VME input path outside repository: {value}")
  return path


def grade_output(
  expected: bytes,
  actual: bytes | None,
  expected_flags: tuple[int, int],
  actual_flags: tuple[int, int] | None,
) -> list[str]:
  errors = list(compare_bytes_exact(expected, actual))
  if actual_flags is None:
    errors.append("missing task-owned DUT flag snapshot")
  else:
    for name, want, got in zip(("VME OF/NV", "RVV IEEE"), expected_flags, actual_flags, strict=True):
      if want != got:
        errors.append(f"{name} flags: got {got:#04x}, expected {want:#04x}")
  return errors


def _run_case(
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
  release = load_program_release(root / "release.yaml", root, config_path=config)
  image = release.packages[slot]
  (kernel,) = image.view["binding_manifest"]["kernels"]
  if (
    kernel["kernel_id"] != case.kernel
    or kernel["mode_table"] != case.mode_table
    or "native_entry" not in kernel
  ):
    raise CosimInputError(f"{case.name}: not the case's verified native VME entry")
  setup = trusted_vme_setup_for(image)
  bindings = {
    b.name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions) for b in case.bindings
  }
  if bindings != release.bindings:
    raise CosimInputError(f"{case.name}: release bindings differ from the oracle scenario")
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if image.view["control_plane"]["artifact_hash"] != sealed.artifact_hash:
    raise CosimInputError(f"{case.name}: control plane changed after package validation")
  hw, sim = HardwareConfig().with_overrides(num_tiles=1), SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  role = check_vme_launch(kernel, entry)
  sealed_role = check_vme_launch(kernel, sealed.entry)
  descriptors = launch_descriptors(role)
  if (
    descriptors != launch_descriptors(sealed_role)
    or role.tile_program.layout != sealed_role.tile_program.layout
  ):
    raise CosimInputError(f"{case.name}: target recompile changed the sealed Frame placement or moves")
  assert isinstance(entry, ExecTileGroupTask)
  out.mkdir(parents=True, exist_ok=True)
  _write_json(
    out / "manifest.json",
    {
      **manifest,
      "schema": MANIFEST_SCHEMA,
      "case": case.name,
      "slot": slot,
      "package_hash": image.package_hash,
      "image_sha256": image.view["image"]["bytes_sha256"],
      "policy_sha256": setup.policy_sha256,
      "asm_ranges": setup.asm_ranges,
      "release_sha256": _sha256_file(root / "release.yaml"),
      "source_hash": sealed.source_hash,
      "inputs": {k: hashlib.sha256(v).hexdigest() for k, v in case.input_bytes.items()},
    },
  )
  store = ByteStore()
  probe_dir = out / "probe"
  trace = CosimTraceSession(
    out_dir=out / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"vme_{case.name}",
    window_id="w0",
    scenario_id=case.name,
    t_id="T-29",
    notes=f"native_vme {case.name} slot={slot}",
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
    # Preserve the actual pre-timeout history. No run_end/PASS seal exists on this path.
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
  mask = 1 << ("A", "B").index(slot)
  if (
    installed["policy_active"] != mask
    or installed["ranges_active"] != mask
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
    # OP-VE, funct6=111100, vm=1, funct3=001, alt=1. Registers and destination tile may vary.
    macs += (word & 0xFE0070FF) == 0xF20010F7
  if macs != case.vtfmm_steps:
    errors.append(f"retired {macs} BF16 MAC instructions, expected {case.vtfmm_steps}")

  verdict = "FAIL" if errors else "PASS"
  (out / "retirements.jsonl").write_bytes(window.retire_bytes())
  if actual is not None:
    (out / "output.bin").write_bytes(actual)
  _write_json(
    out / "report.json",
    {
      "schema": REPORT_SCHEMA,
      "verdict": verdict,
      "failures": errors,
      "cycles": window.end_cycle,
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
      "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      "macs": macs,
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


def run_plan(
  doc: dict[str, Any],
  scenario: Path,
  config: Path,
  target: dict[str, Any],
  library: Path | None,
  mask: int,
  out: Path,
) -> int:
  full_suite = doc.get("schema") == "cn_w5_vme_kernel_smoke/v1"
  if not full_suite and set(doc) != {"schema", "oracle_scenario", "package_root", "cases", "max_cycles"}:
    raise CosimInputError("invalid native VME scenario fields")
  if target["name"] != "cs1_c2" or mask != 1 or target["constraints"]["tile_count"] != 1:
    raise CosimInputError("native VME acceptance requires the C2 oneTile target and mask 0x1")
  canonical_config = REPO_ROOT / "hardware/coral_nexus/configs/cs1_c2.yaml"
  if config.read_bytes() != canonical_config.read_bytes():
    raise CosimInputError("native VME evidence requires the canonical C2 target")
  oracle_path = scenario if full_suite else _path(doc["oracle_scenario"])
  if library is None:
    library = REPO_ROOT / "out/coral_nexus/C048/native-matmul/build/libcn_cosim.so"
  if not library.is_file():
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
  oracle_dir = str(REPO_ROOT / "hardware/coral_nexus/verification/oracle")
  if oracle_dir not in sys.path:
    sys.path.insert(0, oracle_dir)
  from vme_kernel_scenarios import ScenarioError, load_cases

  try:
    cases = {c.name: c for c in load_cases(oracle_path)}
  except (OSError, ScenarioError) as exc:
    raise CosimInputError(f"invalid VME oracle scenario: {exc}") from exc
  root = _path(doc["package_root"])
  names = list(cases) if full_suite else doc["cases"]
  budget = doc["budget"]["max_cycles"] if full_suite else doc["max_cycles"]
  if (
    type(budget) is not int
    or budget < 1
    or not isinstance(names, list)
    or not names
    or not all(isinstance(n, str) for n in names)
    or len(names) != len(set(names))
  ):
    raise CosimInputError("invalid or duplicate native VME cases, or invalid run budget")
  if not set(names) <= cases.keys():
    raise CosimInputError("unknown native VME case")
  manifest = {
    "target": target["name"],
    "rtl_tile_mask": mask,
    "backend": "rtl",
    "scenario_sha256": _sha256_file(scenario),
    "oracle_sha256": _sha256_file(oracle_path),
    "library_sha256": digest,
    "config_sha256": _sha256_file(config),
  }
  receipts = {}
  rc = EXIT_PASS
  for name in names:
    directory = out / name
    code = _run_case(cases[name], root, config, library, directory, budget, manifest)
    rc = max(rc, code)
    receipts[name] = {
      "exit_code": code,
      "sha256": _sha256_file(
        directory / ("incomplete.json" if code == EXIT_INCOMPLETE else "run_end.json")
      ),
    }
  _write_json(
    out / "cs1_manifest.json",
    {"schema": "cn_vme_case_results/v1", "cases": receipts, "pass": rc == EXIT_PASS},
  )
  return rc
