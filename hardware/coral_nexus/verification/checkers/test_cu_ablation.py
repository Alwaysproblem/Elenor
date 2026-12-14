"""T013 fixed-N four-cell ablation RTL runner, offline replay CLI, and negative unit tests.

CLI usage:
  # Paired normal/passive RTL execution on cu_c2_n3 (inside locked container):
  python -B -m hardware.coral_nexus.verification.checkers.test_cu_ablation \
    --packages <packages_n3_dir> --library <build_n3/libcn_cosim.so> --out <out_dir>

  # Offline replay (no RTL invocation):
  python -B -m hardware.coral_nexus.verification.checkers.test_cu_ablation \
    --packages <packages_n3_dir> --library <build_n3/libcn_cosim.so> --out <out_dir> --replay
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_ablation_check import (
  ABLATION_CELLS,
  grade_ablation_cell,
  grade_ablation_suite,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import retirement_identity
from pipeline_validator.cosim import abi, wire
from pipeline_validator.cosim.cu_capture import (
  N1_LIMITS,
  admission_record,
  capture_inputs,
  file_sha256,
  save_window,
  start_passive,
)
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu
from pipeline_validator.cosim.cu_tasks import (
  binding_inputs,
  check_chain_reference,
  check_reservation,
  check_task_events,
  task_flags,
)
from pipeline_validator.cosim.native_vme import grade_output
from pipeline_validator.cosim.native_vme_dual import check_retirements
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
)
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import parse_strict
from pipeline_validator.package.cu_progress import report_digest

H = REPO_ROOT / "hardware/coral_nexus"
N3_CONFIG = H / "configs/cu_c2_n3.yaml"
ORACLE_PATH = H / "verification/scenarios/cu_multi_oracle.yaml"

CELL_PACKAGES: dict[str, str] = {
  "serial": "cu_ablation_serial",
  "operand_double_only": "cu_ablation_op_double",
  "am_double_only": "cu_ablation_am_double",
  "both_double": "cu_pipeline3",
}


class _AblationPort(RtlTileBackend):
  """Read-only boundary observer capturing exact admission and final Y remote L2-ACK DUT edges."""

  def __init__(self, program: CuProgram, library: Path, out: Path) -> None:
    self.requests: list[dict[str, Any]] = []
    self.task_events: list[dict[str, Any]] = []
    self.admission_edge: int | None = None
    self.final_l2_ack_edge: int | None = None
    self._y_write_txns: set[int] = set()
    self._cycle = 0
    super().__init__(
      0,
      library=library,
      is_unit_stub=False,
      exec_projections=program.projections,
      exec_target=program.target,
      incomplete_out_dir=out,
    )
    self.attach_observer(self._observe)

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    for beat in tick.g2t_accepted:
      if beat.message_type == "TASK_COMMIT" and beat.beat_index == 0 and self.admission_edge is None:
        self.admission_edge = tick.posedge
      elif beat.message_type == "MEM_RSP" and beat.beat_index == 0:
        fields = wire.unpack(beat.beat).values
        txn = fields.get("txn_id")
        if txn in self._y_write_txns:
          self.final_l2_ack_edge = tick.posedge

  def pop_inbound(self):
    msg = super().pop_inbound()
    if msg is not None and msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
      if bool(msg.fields.get("mem_op")):
        self._y_write_txns.add(int(msg.fields["txn_id"]))
    elif msg is not None and msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      raise CaptureError("INCOMPLETE", "missing CU endpoint observation")
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)


def _load_oracle_case() -> Any:
  oracle_dir = str(H / "verification/oracle")
  if oracle_dir not in sys.path:
    sys.path.insert(0, oracle_dir)
  from cu_scenarios import load_task_case

  return load_task_case(ORACLE_PATH, "cu_pipeline3", 0, quad=False)


def _prepare_cell(
  cell: str, packages_root: Path, library: Path, target: dict[str, Any], case: Any
) -> tuple[CuProgram, dict[str, Any], dict[str, Any], dict[str, bytes], dict[str, Any]]:
  pkg_dir = packages_root / CELL_PACKAGES[cell]
  program = compile_cu(pkg_dir, "A", N3_CONFIG, target, 0, pins=(0,))
  kernel = program.image.to_dict()["binding_manifest"]["kernels"][0]
  progress = parse_strict((pkg_dir / "A/cu_progress.json").read_text(encoding="utf-8"))
  if report_digest(progress) != kernel["cu_progress"]["sha256"]:
    raise CaptureError("input_error", f"{cell}: progress digest mismatch")
  inputs = binding_inputs(program, {0: case}, kernel)
  check_chain_reference(case, 3)
  scenario_id = {
    "schema": "cn_cu_ablation_run/v1",
    "cell": cell,
    "package": CELL_PACKAGES[cell],
    "package_hash": program.image.package_hash,
    "schedule_sha256": program.program.source_hash,
    "instances": 3,
    "pins": [0],
  }
  identity = capture_inputs(library, N3_CONFIG, pkg_dir, 0, inputs, scenario_id, ORACLE_PATH)
  return program, kernel, progress, inputs, identity


def _run_once(
  program: CuProgram,
  library: Path,
  case: Any,
  identity: dict[str, Any],
  inputs: dict[str, bytes],
  dest: Path,
  normal_dir: Path | None,
  budget: int = 120000,
) -> dict[str, Any]:
  dest.mkdir(parents=True)
  port = _AblationPort(program, library, dest)
  store = ByteStore()
  try:
    first = int(port.abi.status().posedge_count) + 1
    if normal_dir is not None:
      limits = N1_LIMITS | {
        "max_edge_records": 3 * N1_LIMITS["max_edge_records"],
        "max_total_bytes": 3 * N1_LIMITS["max_total_bytes"],
        "max_row_bytes": 3 * N1_LIMITS["max_row_bytes"],
      }
      start_passive(port.abi, dest, normal_dir, identity, limits)
    group, _prepared, cycle = program.launch(port, store, inputs, budget)
    admissions: dict[tuple[int, int], dict[str, Any]] = {}

    def observe(_cycle: int, machine: Any) -> None:
      for ticket in machine.admission.tickets.values():
        key = (ticket.ctx_slot, ticket.ctx_generation)
        if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
          rec = admission_record(ticket)
          admissions[key] = rec
          live = machine.admission.cu_budget_snapshot(ticket.tile_id)
          check_reservation(live, rec["owner"], program.setup, program.target, 1, ticket.txn_id)

    window = drive_group(
      group, {0: port}, cycle, budget, after_step=observe, closure_pending=port.closure_pending
    )
    if window.incomplete is not None:
      raise CaptureError("INCOMPLETE", f"incomplete ablation window: {window.incomplete}")
    faults = _fault_records(group)
    residual = _residual_pending(group, {0: port})
    if faults or residual or port.observer_errors or len(admissions) != 1:
      raise CaptureError("FAIL", f"ablation faults/residual: {faults} {residual}")
    image = program.image
    stats, errs = check_retirements(
      window.retirements, admissions, image.text, image.view["image"]["link_layout"]["text_base"]
    )
    if errs or set(stats) != {0}:
      raise CaptureError("FAIL", f"ablation retirement check failed: {errs}")
    results = []
    while (res := port.read_vme_result()) is not None:
      results.append(res)
    flags = task_flags(results, admissions, {0: program.setup})
    check_task_events(port.task_events, admissions)
    b_y = program.bindings["Y"]
    actual_y = store.read_hbm(b_y.base_iova, b_y.size_bytes)
    snap = flags[0]
    g_errs = grade_output(
      case.outputs["Y"], actual_y, (case.vme_flags, case.rvv_flags), (snap["vme"], snap["rvv"])
    )
    if g_errs:
      raise CaptureError("FAIL", f"ablation output mismatch: {g_errs[:3]}")
    if port.admission_edge is None or port.final_l2_ack_edge is None:
      raise CaptureError("INCOMPLETE", "missing TASK_COMMIT or final Y MEM_RSP ACK edge")
    save_window(
      dest,
      passive=normal_dir is not None,
      inputs=identity,
      admissions=list(admissions.values()),
      first_edge=first,
      window=window,
      flags=flags,
      outputs={"ctx0_Y": actual_y},
    )
    services = {
      "requests": port.requests,
      "task_events": port.task_events,
      "faults": faults,
      "retirements": len(window.retirements),
      "retirement_identity_sha256": retirement_identity(window.retirements),
      "residual_pending": residual,
      "unclosed": window.unclosed,
      "cycles": window.end_cycle,
      "task_window": {
        "admission_edge": port.admission_edge,
        "final_l2_ack_edge": port.final_l2_ack_edge,
        "task_window_edges": port.final_l2_ack_edge - port.admission_edge + 1,
      },
    }
    _write_json(dest / "services.json", services)
    return services
  finally:
    port.close()


def execute_suite(packages_root: Path, library: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  target = yaml.safe_load(N3_CONFIG.read_bytes())
  case = _load_oracle_case()
  cell_reports: dict[str, dict[str, Any]] = {}
  for cell in ABLATION_CELLS:
    program, kernel, progress, inputs, identity = _prepare_cell(cell, packages_root, library, target, case)
    cell_dir = out / cell
    if not replay:
      s_norm = _run_once(program, library, case, identity, inputs, cell_dir / "normal", None)
      s_pass = _run_once(
        program, library, case, identity, inputs, cell_dir / "passive", cell_dir / "normal"
      )
      if s_norm != s_pass:
        raise CaptureError("FAIL", f"{cell}: passive probe perturbed services.json")
    rep = grade_ablation_cell(
      cell_dir / "normal",
      cell_dir / "passive",
      cell=cell,
      case=case,
      program=program,
      kernel=kernel,
      progress=progress,
      expected_identity=identity,
    )
    if not replay:
      _write_json(cell_dir / "report.json", rep)
    else:
      published = parse_strict((cell_dir / "report.json").read_text(encoding="utf-8"))
      if published != rep:
        raise CaptureError("FAIL", f"{cell}: offline replay report differs from published report.json")
    cell_reports[cell] = rep

  suite = grade_ablation_suite(cell_reports, library_sha256=file_sha256(library))
  if not replay:
    _write_json(out / "ablation_suite.json", suite)
  else:
    published_suite = parse_strict((out / "ablation_suite.json").read_text(encoding="utf-8"))
    if published_suite != suite:
      raise CaptureError("FAIL", "offline replay ablation_suite.json differs from published suite")
  return suite


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="T013 fixed-N four-cell ablation runner and offline replay")
  parser.add_argument("--packages", type=Path, required=True)
  parser.add_argument("--library", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args(argv)
  suite = execute_suite(args.packages, args.library, args.out, replay=args.replay)
  print(json.dumps({"verdict": suite["verdict"], "comparison": suite["comparison"]}, indent=2))
  return 0


# ---- Host unit tests (governance, schema, suite cross-check invariants) ----
def test_ablation_governance_refuses_threshold_and_design_only() -> None:
  import pytest

  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    grade_ablation_suite({}, library_sha256="0" * 64, threshold_evaluated=True)
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    grade_ablation_suite({}, library_sha256="0" * 64, design_only=True)


def test_ablation_suite_refuses_missing_cell_or_mismatched_y() -> None:
  import pytest

  base_cell = {
    "verdict": "PASS",
    "y_sha256": hashlib.sha256(b"ok").hexdigest(),
    "useful_macs": 24192,
    "vme_flags": 20,
    "rvv_flags": 1,
    "task_window_edges": 5000,
    "observation_window_edges": 5200,
    "effective_macs_per_task_edge": 4.8384,
    "cross_block_counts": {"total_cross_L_M": 0, "total_cross_M_D": 0, "total_cross_L_M_D": 0},
  }
  reports = {c: {**base_cell, "cell": c} for c in ABLATION_CELLS}
  res = grade_ablation_suite(reports, library_sha256="a" * 64)
  assert res["verdict"] == "PASS"
  assert res["threshold_evaluated"] is False
  assert res["perf_verdict"] == "facts_only"

  missing = dict(reports)
  del missing["am_double_only"]
  with pytest.raises(CaptureError, match="incomplete ablation suite"):
    grade_ablation_suite(missing, library_sha256="a" * 64)

  bad_y = {**reports, "both_double": {**reports["both_double"], "y_sha256": "f" * 64}}
  with pytest.raises(CaptureError, match="disagree on final Y digest"):
    grade_ablation_suite(bad_y, library_sha256="a" * 64)


if __name__ == "__main__":
  raise SystemExit(main())
