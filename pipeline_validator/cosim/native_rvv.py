"""C049 RVV-class C2 native acceptance. Inputs enter HBM; only RTL can write the result bytes.

This driver is the ONLY place a run's observations meet the oracle expectations (the oracle
module produces expectations; it never grades). The launch path is deliberately the production
one: Loader-verified release -> trusted v2 setup (NO VME policy/mover/region: the rvv class has
none) -> fresh compile of the sealed control plane -> admission descriptors derived from the
compiled roles -> one RTL Tile -> natural completion.

Grading:
  - output bytes at the Y binding are compared EXACTLY against the oracle blob;
  - the observed RVV IEEE ledger is the OR of the per-retirement ``fflags`` deltas over
    retirements owned by the admitted task whose pc/instruction match the sealed text (the
    legitimate per-native-parent-tag observation; the RVV class emits no task-level VME
    snapshot, and ``replace_fflags`` must stay 0: the kernel never writes the CSR);
  - every declared key-op witness must retire EXACTLY its pinned count (opcode matchers come
    from the DUT's own decode tables);
  - the real phase aggregates (input_released BEFORE compute, output_ready after the output
    move), cold install, MFE descriptor moves, credit/sequence closure and an empty residual
    set are all required; a run without them is not PASS.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..compiled_program import parse_compiled_program
from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
from ..loader import load_program
from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package import binding_ir
from ..tile_group import TileGroup
from ..workload_ir import parse_workload_ir
from . import rvv_store_guard as store_guard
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
  trusted_setup_for,
)
from .w3_trace_capture import CosimTraceSession, trace_summary

SCHEMA = "cn_rvv_onetile/v1"
FULL_SCHEMA = "cn_w5_rvv_kernel_smoke/v1"
SOFTMAX_SCHEMA = "cn_softmax_onetile/v1"
SOFTMAX_FULL_SCHEMA = "cn_w5_softmax_kernel_smoke/v1"
RECURRENCE_SCHEMA = "cn_recurrence_onetile/v1"
RECURRENCE_FULL_SCHEMA = "cn_w5_recurrence_kernel_smoke/v1"
_SCHEMA_ORACLE_PAIR = {
  SCHEMA: FULL_SCHEMA,
  FULL_SCHEMA: FULL_SCHEMA,
  SOFTMAX_SCHEMA: SOFTMAX_FULL_SCHEMA,
  SOFTMAX_FULL_SCHEMA: SOFTMAX_FULL_SCHEMA,
  RECURRENCE_SCHEMA: RECURRENCE_FULL_SCHEMA,
  RECURRENCE_FULL_SCHEMA: RECURRENCE_FULL_SCHEMA,
}


def _unfreeze(value: Any) -> Any:
  if isinstance(value, Mapping):
    return {k: _unfreeze(v) for k, v in value.items()}
  if isinstance(value, (list, tuple)):
    return [_unfreeze(v) for v in value]
  return value


def grade_output(
  expected: bytes, actual: bytes | None, expected_ledger: int, observed_ledger: int | None
) -> list[str]:
  errors = list(compare_bytes_exact(expected, actual))
  if observed_ledger is None:
    errors.append("missing task-owned RVV ledger snapshot")
  elif observed_ledger != expected_ledger:
    errors.append(f"RVV IEEE ledger: got {observed_ledger:#04x}, expected {expected_ledger:#04x}")
  return errors


def grade_recurrence_fp_steps(
  retired_forms: Sequence[str], *, steps: int, fp_ops_per_step: Mapping[str, int]
) -> tuple[list[str], dict[str, Any]]:
  """Grade retired recurrence/scan FP operations both in total and per output-store step.

  Each retired output store (`vse16.v` / `vse16.v.masked`) closes one step window. Every step must
  retire the exact declared `fp_ops_per_step` counts (rejecting skipped/batched `[0, 2]` updates)
  and zero recurrence FP ops may retire after the final output store.
  """
  want_per_step = {str(k): int(v) for k, v in fp_ops_per_step.items()}
  expected_total = {op: steps * cnt for op, cnt in want_per_step.items()}
  per_step_counts: list[dict[str, int]] = []
  cur: Counter[str] = Counter()
  total: Counter[str] = Counter()
  for form in retired_forms:
    if form in want_per_step:
      cur[form] += 1
      total[form] += 1
    elif form in ("vse16.v", "vse16.v.masked"):
      per_step_counts.append({op: int(cur.get(op, 0)) for op in want_per_step})
      cur = Counter()
  trailing = {op: int(cur[op]) for op in want_per_step if cur[op]}
  observed_total = {op: int(total.get(op, 0)) for op in want_per_step}
  errors: list[str] = []
  if not all(observed_total[op] == expected_total[op] > 0 for op in want_per_step):
    errors.append(f"recurrence retired FP totals {observed_total} != expected {expected_total}")
  if len(per_step_counts) != steps:
    errors.append(f"recurrence output-store step count {len(per_step_counts)} != declared steps {steps}")
  bad_steps = [(idx, got) for idx, got in enumerate(per_step_counts) if got != want_per_step]
  if bad_steps:
    errors.append(
      f"per-step recurrence FP op retire counts violated at step(s) {bad_steps[:4]} "
      f"(expected {want_per_step} per output store)"
    )
  if trailing:
    errors.append(f"recurrence FP ops retired after final output store: {trailing}")
  audit = {
    "steps": steps,
    "fp_ops_per_step": want_per_step,
    "expected_total_fp_ops": expected_total,
    "observed_retired_fp_ops": observed_total,
    "observed_output_steps": len(per_step_counts),
    "per_step_fp_ops_match": (len(per_step_counts) == steps and not bad_steps),
    "trailing_fp_ops_after_last_store": trailing,
    "verified": len(errors) == 0,
  }
  return errors, audit


def _path(value: Any) -> Path:
  if not isinstance(value, str) or not value or Path(value).is_absolute():
    raise CosimInputError("RVV plan requires repo-relative input paths")
  path = (REPO_ROOT / value).resolve()
  if not path.is_relative_to(REPO_ROOT):
    raise CosimInputError(f"RVV input path outside repository: {value}")
  return path


def _frame_out_range(case: Any) -> tuple[int, int]:
  """Normalized (a0-relative) Frame range of the Y store: sealed descriptor offset + extent.

  Frame-store byte enables live in Frame space; the HBM ``base_iova`` is a different address
  space and must never be compared against them.
  """
  return int(case.frame["out_offset"]), len(case.expected_output_bytes)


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
  if kernel["kernel_id"] != case.kernel:
    raise CosimInputError(f"{case.name}: package kernel {kernel['kernel_id']!r} is not the case's")
  registration = binding_ir.kernel_registration(str(kernel["kernel_id"]))
  case_variant = getattr(case, "variant", "tail" if case.name.endswith("_tail") else "full")
  if (
    registration is None
    or registration.get("family") != case.family
    or kernel["kernel_id"].endswith("-TAIL") != (case_variant == "tail")
  ):
    raise CosimInputError(
      f"{case.name}: package kernel {kernel['kernel_id']!r} disagrees with "
      f"case identity ({case.family}/{case_variant})"
    )
  if kernel.get("mode_table") != "none" or "native_entry" in kernel:
    raise CosimInputError(f"{case.name}: rvv class must carry no VME mode table / native entry")
  if "policy_pin" in kernel or "slot_pin" in kernel:
    raise CosimInputError(f"{case.name}: rvv class must carry no VME policy/slot pin")
  if getattr(image.vme_policy, "is_vme", False):
    raise CosimInputError(f"{case.name}: rvv class package carries a VME policy stream")
  setup = trusted_setup_for(image)
  bindings = {
    b.name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions) for b in case.bindings
  }
  if bindings != release.bindings:
    raise CosimInputError(f"{case.name}: release bindings differ from the oracle scenario")
  for name, blob in case.input_bytes.items():
    if bindings[name].size_bytes != len(blob):
      raise CosimInputError(f"{case.name}: input {name} blob does not fill its exact window")
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if image.view["control_plane"]["artifact_hash"] != sealed.artifact_hash:
    raise CosimInputError(f"{case.name}: control plane changed after package validation")
  hw, sim = HardwareConfig().with_overrides(num_tiles=1), SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=bindings)
  loaded = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  if not isinstance(loaded, ExecTileGroupTask):
    raise CosimInputError(f"{case.name}: sealed control plane is not a standalone group task")
  entry: ExecTileGroupTask = loaded
  (role,) = entry.role_bindings.values()
  raw_descriptors = tuple(launch_descriptors(role))
  if not isinstance(sealed.entry, ExecTileGroupTask):
    raise CosimInputError(f"{case.name}: sealed control plane is not a standalone group task")
  sealed_role = next(iter(sealed.entry.role_bindings.values()))
  sealed_descriptors = tuple(launch_descriptors(sealed_role))
  if raw_descriptors != sealed_descriptors or role.tile_program.layout != sealed_role.tile_program.layout:
    raise CosimInputError(f"{case.name}: target recompile changed the sealed Frame placement or moves")
  # The package declares its launch descriptor table; compare the ORIGINAL records (handle
  # included) against it -- never a stripped view, never a guessed frame placement.
  declared = tuple(dict(entry) for entry in kernel.get("launch_descriptors", ()))
  if raw_descriptors != declared:
    raise CosimInputError(f"{case.name}: compiled descriptors differ from the sealed kernel table")
  binary = any(b.name == "B" for b in case.bindings)
  handles = ["x", "b", "y"] if binary else ["x", "y"]
  names = [b.name for b in case.bindings if b.name != "Y"] + ["Y"]
  expected = []
  for index, (handle, name) in enumerate(zip(handles, names)):
    binding = bindings[name]
    if name == "Y":
      # unary families place the output in the second stripe, binary in the third
      expected.append(
        {
          "index": index,
          "direction": "frame_to_l2",
          "handle": handle,
          "bytes": binding.size_bytes,
          "frame_offset": 2048 if binary else 1024,
          "slot_offset": 0,
        }
      )
    else:
      expected.append(
        {
          "index": index,
          "direction": "l2_to_frame",
          "handle": handle,
          "bytes": binding.size_bytes,
          "frame_offset": 0 if index == 0 else 1024,
          "slot_offset": 0,
        }
      )
  if list(raw_descriptors) != expected:
    raise CosimInputError(f"{case.name}: sealed descriptor table differs from the scenario frame map")
  # Frame placement and scratch reservation: the compiled layout puts the output in the
  # second stripe (unary) or third (binary) and the scratch at the start of the NEXT stripe.
  expected_frame = {
    "in0_offset": 0,
    "in1_offset": 1024 if binary else None,
    "out_offset": 2048 if binary else 1024,
    "scratch_offset": (2048 if binary else 1024) + 1024,
    "scratch_bytes": sum(int(row["bytes"]) for row in kernel.get("scratch", ())),
  }
  if case.frame != expected_frame:
    raise CosimInputError(f"{case.name}: sealed Frame/scratch layout differs from the scenario frame block")
  if case.family == "rope":
    ts = kernel.get("table_source")
    # The Loader-verified view exposes an immutable mapping; compare by value.
    if not isinstance(ts, Mapping) or dict(ts) != case.table_source:
      raise CosimInputError(f"{case.name}: sealed table_source differs from the scenario pin")
    blob = bytes.fromhex(ts["bytes_hex"])
    if blob != case.input_bytes["B"] or hashlib.sha256(blob).hexdigest() != ts["sha256"]:
      raise CosimInputError(f"{case.name}: the operand B fed to the DUT is not the pinned table bytes")
  if getattr(case, "approximation", None) is not None:
    if _unfreeze(kernel.get("approximation")) != case.approximation:
      raise CosimInputError(f"{case.name}: sealed approximation differs from the scenario pin")
  if getattr(case, "reduction_bounds", None) is not None:
    if _unfreeze(kernel.get("reduction_bounds")) != case.reduction_bounds:
      raise CosimInputError(f"{case.name}: sealed reduction_bounds differs from the scenario pin")
  if getattr(case, "recurrence_bounds", None) is not None:
    if _unfreeze(kernel.get("recurrence_bounds")) != case.recurrence_bounds:
      raise CosimInputError(f"{case.name}: sealed recurrence_bounds differs from the scenario pin")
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
      "release_sha256": _sha256_file(root / "release.yaml"),
      "source_hash": sealed.source_hash,
      "descriptors": list(raw_descriptors),
      "inputs": {k: hashlib.sha256(v).hexdigest() for k, v in case.input_bytes.items()},
    },
  )
  store = ByteStore()
  probe_dir = out / "probe"
  trace = CosimTraceSession(
    out_dir=out / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"rvv_{case.name}",
    window_id="w0",
    scenario_id=case.name,
    t_id="T-31",
    notes=f"native_rvv {case.name} family={case.family}",
  )
  port = RtlTileBackend(0, library=library, is_unit_stub=False, setups=(setup,), incomplete_out_dir=out)
  owners: dict[tuple[int, int], dict[str, Any]] = {}
  phases_seen: dict[str, set[str]] = {}
  pending: list[dict[str, Any]] = []
  install: dict[str, Any] = {}
  phases: dict[str, list[str]] = {}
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
      entry.binding_id, role_id=role.role_id, identity=identity, descriptors=raw_descriptors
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
      for grid, state in getattr(machine, "_grid_signals", {}).items():
        phases_seen.setdefault(str(grid), set()).update(state.completed_phases)

    window = drive_group(group, ports, cycle, min(budget, case.max_cycles), after_step=sample_owner)
    if window.incomplete is None:
      pending = _residual_pending(group, ports)
      install = prepared.service.stats
      phases = {grid: sorted(done) for grid, done in phases_seen.items()}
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
  # The RVV ledger is observed ONLY from retirements owned by the admitted task and matching
  # the sealed text; per-instruction fflags deltas accumulate by OR (the CSR never replaces).
  ledger_valid = True
  observed = 0
  forms: Counter[str] = Counter()
  rec_bounds = getattr(case, "recurrence_bounds", None)
  rec_tracked_forms = (
    frozenset((*rec_bounds["fp_ops_per_step"], "vse16.v", "vse16.v.masked"))
    if rec_bounds is not None
    else frozenset()
  )
  retired_forms_in_order: list[str] = []
  retired_vse: set[tuple[int, int, int, int, int]] = set()
  text = image.text
  text_base = int(setup.text_base)
  for tile, record in window.retirements:
    pc, word = record.field("pc"), record.field("instruction")
    off = pc - text_base
    if (
      tile
      or (record.field("ctx_slot"), record.field("ctx_generation")) not in owners
      or record.field("trap")
      or off < 0
      or off + 4 > len(text)
      or off % 4
      or int.from_bytes(text[off : off + 4], "little") != word
    ):
      ledger_valid = False
      break
    if record.field("replace_fflags"):
      ledger_valid = False
      break
    if record.field("flags_valid"):
      observed |= record.field("fflags") & 0x1F
    from ..package.instruction_coverage import decode_form

    form = decode_form(word)
    if form is not None:
      forms[form] += 1
      if form in rec_tracked_forms:
        retired_forms_in_order.append(form)
      if form in ("vse16.v", "vse16.v.masked"):
        retired_vse.add(
          (
            record.field("ctx_slot"),
            record.field("ctx_generation"),
            record.field("op_seq"),
            record.field("subop_id"),
            record.field("pc"),
          )
        )
  observed_ledger: int | None = observed if ledger_valid else None
  witness_counts = {name: forms.get(name, 0) for name in case.witness}
  guard_status = "failed"
  guard_errors: list[str] = []
  observed_writes = 0
  frame_base: int | None = None
  issue_sha256: str | None = None
  try:
    stream = store_guard.parse_sidecar(probe_dir)
  except store_guard.ProbeSidecarError as exc:
    guard_status, guard_errors = "failed", [str(exc)]
  else:
    issue_sha256 = stream.sha256
    writes = stream.writes
    observed_writes = len(writes)
    if len(owners) != 1:
      guard_status, guard_errors = "failed", ["store guard needs exactly one admitted task"]
    else:
      (owner_key,) = owners
      out_offset, out_extent = _frame_out_range(case)
      freeze = json.loads((root / "slot_freeze.json").read_text(encoding="utf-8"))
      dtcm_origin, _reservation = store_guard.frame_geometry(freeze)
      # One Frame base for both contexts: launch_ctl FRAME_CPU_BASE == slot_geometry.dtcm_origin.
      guard_errors, frame_base = store_guard.verify_store_enables(
        writes,
        owner=owner_key,
        out_offset=out_offset,
        out_extent=out_extent,
        declared_ranges=store_guard.declared_ranges_for(case.family, case.n, out_offset),
        frame_base_expected=store_guard.frame_base_origin(dtcm_origin),
      )
      probe_keys = {
        (w.ctx_slot, w.ctx_generation, w.op_seq, w.subop_id, w.pc)
        for w in writes
        if (w.ctx_slot, w.ctx_generation) == owner_key
      }
      if probe_keys != retired_vse:
        guard_errors = [
          *guard_errors,
          "probe store identities differ from retired vse16: "
          f"only-probe={sorted(probe_keys - retired_vse)[:4]} "
          f"only-retire={sorted(retired_vse - probe_keys)[:4]}",
        ]
      guard_status = "verified" if not guard_errors else "failed"
      observed_writes = len(writes)
  errors = grade_output(case.expected_output_bytes, actual, case.rvv_flags_delta, observed_ledger)
  errors.extend(guard_errors)
  if pending:
    errors.append("native launch completed with residual pending work")
  if (
    len(owners) != 1 or not group.sequencer.done or group.sequencer.faulted or group.fault_ring.write_count
  ):
    errors.append("expected one accepted task and clean natural completion")
  if witness_counts != case.witness:
    errors.append(f"op retire witnesses {witness_counts} != pinned {case.witness}")
  recurrence_fp_audit: dict[str, Any] | None = None
  if rec_bounds is not None:
    steps = int(getattr(case, "steps", kernel["ins"][0]["shape"][0]))
    fp_errors, recurrence_fp_audit = grade_recurrence_fp_steps(
      retired_forms_in_order, steps=steps, fp_ops_per_step=rec_bounds["fp_ops_per_step"]
    )
    errors.extend(fp_errors)
  want_phases = ["input_released", "output_ready"]
  if len(phases) != 1:
    errors.append(f"expected exactly one dispatch grid with phase aggregates, saw {len(phases)}")
  else:
    (completed,) = phases.values()
    missing = [p for p in want_phases if p not in completed]
    if missing:
      errors.append(f"real phase aggregates missing: {missing}")
  if (
    install["ready"] != 1 or install["install_acks"] != 1 or install["text_bytes_served"] != len(image.text)
  ):
    errors.append("cold install not observed for the complete image")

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
      "phases": phases,
      "descriptors": list(raw_descriptors),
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
      "observed_ledger": observed_ledger,
      # Guard scope: the C049 evidence is probe-MANDATORY. The committed Frame-store byte
      # enables are graded from the passive probe (real SRAM write edge, grouped by native
      # store identity, one Frame base, exact per-store masks and exact Y coverage). A case
      # without a valid stream or with any enable violation FAILS -- there is no unguarded PASS.
      "store_guard": {
        "status": guard_status,
        "observed_writes": observed_writes,
        "frame_base": frame_base,
        "issue_sha256": issue_sha256,
        "errors": guard_errors,
      },
      "unverified_guards": (
        [] if guard_status == "verified" else ["frame_store_width_past_exact_y_extent"]
      ),
      "verified_guards": [
        "masked vfncvtbf16 (packing): sNaN sentinel raises NV on a dropped mask",
        "exact HBM output bytes, per-op retire witnesses, RVV IEEE ledger, phase aggregates",
        *(["committed Frame-store byte enables (passive probe)"] if guard_status == "verified" else []),
      ],
      "witness_counts": witness_counts,
      "expected_witness": case.witness,
      **({"recurrence_fp_audit": recurrence_fp_audit} if recurrence_fp_audit is not None else {}),
      "expected_output_sha256": hashlib.sha256(case.expected_output_bytes).hexdigest(),
      "actual_output_sha256": hashlib.sha256(actual).hexdigest() if actual is not None else None,
      "expected_rvv_flags": case.rvv_flags_delta,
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
  import sys

  import yaml

  schema = doc.get("schema")
  if schema not in _SCHEMA_ORACLE_PAIR:
    raise CosimInputError(f"unsupported RVV native scenario schema: {schema!r}")
  full_suite = schema in (FULL_SCHEMA, SOFTMAX_FULL_SCHEMA, RECURRENCE_FULL_SCHEMA)
  want_oracle_schema = _SCHEMA_ORACLE_PAIR[schema]
  if not full_suite and set(doc) != {"schema", "oracle_scenario", "package_root", "cases", "max_cycles"}:
    raise CosimInputError("invalid RVV native scenario fields")
  if target["name"] != "cs1_c2" or mask != 1 or target["constraints"]["tile_count"] != 1:
    raise CosimInputError("RVV native acceptance requires the C2 oneTile target and mask 0x1")
  canonical_config = REPO_ROOT / "hardware/coral_nexus/configs/cs1_c2.yaml"
  if config.read_bytes() != canonical_config.read_bytes():
    raise CosimInputError("RVV evidence requires the canonical C2 target")
  oracle_path = scenario if full_suite else _path(doc["oracle_scenario"])
  if not full_suite:
    if not oracle_path.is_file():
      raise CosimInputError(f"RVV oracle scenario not found: {doc['oracle_scenario']}")
    try:
      oracle_raw = yaml.safe_load(oracle_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
      raise CosimInputError(f"invalid RVV oracle scenario: {exc}") from exc
    oracle_schema = oracle_raw.get("schema") if isinstance(oracle_raw, Mapping) else None
    if oracle_schema != want_oracle_schema:
      raise CosimInputError(
        f"oracle scenario schema {oracle_schema!r} does not match wrapper {schema!r} "
        f"(expected {want_oracle_schema!r})"
      )
  oracle_dir = str(REPO_ROOT / "hardware/coral_nexus/verification/oracle")
  if oracle_dir not in sys.path:
    sys.path.insert(0, oracle_dir)
  if want_oracle_schema == SOFTMAX_FULL_SCHEMA:
    from softmax_norm_scenarios import ScenarioError, load_cases
  elif want_oracle_schema == RECURRENCE_FULL_SCHEMA:
    from recurrence_scenarios import ScenarioError, load_cases
  else:
    from rvv_kernel_scenarios import ScenarioError, load_cases

  try:
    cases = {c.name: c for c in load_cases(oracle_path)}
  except (OSError, ScenarioError) as exc:
    raise CosimInputError(f"invalid RVV oracle scenario: {exc}") from exc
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
    raise CosimInputError("invalid or duplicate RVV cases, or invalid run budget")
  if not set(names) <= cases.keys():
    raise CosimInputError("unknown RVV case")

  if library is None:
    raise CosimInputError("pass --library with the native C2 oneTile build")
  if not library.is_file():
    raise CosimInputError("pass --library with the native C2 oneTile build")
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
    # The only production C2 library carrying the RVV core is the vme_c2 build; this driver
    # attaches v2 trusted setups only (no VME policy/extension), so library capability does
    # not make the package a VME-class kernel.
    raise CosimInputError("library build receipt does not match the production C2 target")
  manifest = {
    "target": target["name"],
    "rtl_tile_mask": mask,
    "backend": "rtl",
    "scenario_sha256": _sha256_file(scenario),
    "oracle_sha256": _sha256_file(oracle_path),
    "library_sha256": digest,
    "config_sha256": _sha256_file(config),
  }
  receipts: dict[str, Any] = {}
  rc = EXIT_PASS
  for name in names:
    directory = out / name
    # C049 evidence is probe-mandatory: arm CN041_PROBE_DIR=<case>/probe for the session,
    # then restore the caller's environment. A missing sidecar fails the case (no silent PASS).
    with store_guard.probe_session(directory / "probe"):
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
    {"schema": "cn_rvv_case_results/v1", "cases": receipts, "pass": rc == EXIT_PASS},
  )
  return rc
