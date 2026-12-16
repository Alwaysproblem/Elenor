"""Original C three-block software diagnostics. No hardware variant or threshold enrollment."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_fused3_overlap import check_overlap
from hardware.coral_nexus.verification.checkers.cu_fused3_values import check_values
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, json_object, resolve, sha
from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import _required_files, check_charges
from hardware.coral_nexus.verification.checkers.cu_regrade import regrade_workload_pair
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow, workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow, inventory, prepare_row
from hardware.coral_nexus.verification.checkers.cu_workloads_check import H
from hardware.coral_nexus.verification.checkers.rvv_service_check import grade_supply
from hardware.coral_nexus.verification.checkers.rvv_widen_check import check_implementation
from pipeline_validator.cosim.program_prepare import ProgramRelease, load_program_release
from pipeline_validator.package.cu_progress import report_digest

ASSEMBLIES = {"S0": "cu_fused3_full_n3", "V0": "cu_fused3_widen_n3"}
# Original T040 read-only control; both slot identities, ELF hashes and slot freeze are bound here.
_BASELINE = "49d8446e4048ce2ec9c620dcb24846bae7c19593323a392652aafc58b2ddc552"
_TARGET = "cu_c2_n3"


def binding(cell: str) -> dict:
  """The CPU/Group program and all authored binding fields have a single owner."""
  doc = yaml.safe_load((H / "kernels/bindings/cu_fused3_full_n3.yaml").read_bytes())
  doc["assembly"] = ASSEMBLIES[cell]
  return doc


def recipe(cell: str, temperature: str) -> WorkloadRow:
  if cell not in ASSEMBLIES or temperature not in ("cold", "warm"):
    raise CaptureError("input_error", "unknown original three-block control or residency")
  (original,) = (r for r in workload_rows("fused", temperature) if r.name == "C_fused")
  return replace(original, programs=(ASSEMBLIES[cell],))


def _check_program(base: ProgramRelease, item: PreparedRow, folder: Path, cell: str) -> None:
  integer = cell == "V0"
  for slot, image in item.release.packages.items():
    other = base.packages[slot]
    (kernel,) = image.view["binding_manifest"]["kernels"]
    (ref,) = other.view["binding_manifest"]["kernels"]
    if image.view["control_plane"] != other.view["control_plane"] or any(
      kernel[k] != ref[k]
      for k in (
        "kernel_id",
        "kernel_version",
        "source_node",
        "entry_class",
        "frame_envelope",
        "ins",
        "outs",
        "setup_policy",
      )
    ):
      raise CaptureError("input_error", f"{cell}/{slot}: control, Frame, quota or policy changed")
    # Both deferred programs execute the same machine words through WAIT 9 (inclusive).
    progress = json_object(folder / slot / "cu_progress.json")
    if report_digest(progress) != kernel["cu_progress"]["sha256"]:
      raise CaptureError("input_error", f"{slot}: progress evidence differs from sealed program")
    if image.text[:1036] != other.text[:1036] or image.text != item.images["A"].text:
      raise CaptureError(
        "input_error", f"{cell}/{slot}: changed deferred prefix or asymmetric slot program"
      )
    check_implementation(image.text, integer)
    counts = progress["effective_forms"]
    for op, n in {
      "vfmax.vv": 96,
      "vfncvtbf16.f.f.w": 144,
      "lhu": 0 if integer else 768,
      "vzext.vf2": 96 if integer else 0,
      "vsll.vi": 96 if integer else 0,
    }.items():
      if counts.get(op, 0) != n:
        raise CaptureError("input_error", f"{slot}: {op} differs from declared postprocessing work")


def prepare(
  cell: str, temperature: str, builds: Path, packages: Path, batch: str
) -> tuple[PreparedRow, dict]:
  """Authenticate the baseline alongside each selected cell, including the unused placement."""
  row = recipe(cell, temperature)
  baseline = recipe("S0", temperature)
  inputs = inventory(builds, packages, (baseline, row))
  folder = packages / _TARGET
  ref = folder / ASSEMBLIES["S0"]
  if inputs["releases"][f"{_TARGET}/{ref.name}"]["release.yaml"] != _BASELINE:
    raise CaptureError("input_error", "original S0 release changed")
  item = prepare_row(row, builds, packages, inputs, batch)
  base = (
    item.release
    if cell == "S0"
    else load_program_release(ref / "release.yaml", ref, config_path=H / f"configs/{_TARGET}.yaml")
  )
  _check_program(base, item, folder / ASSEMBLIES[cell], cell)
  subject = {
    "schema": "cn_cu_fused3_inputs/v1",
    "cell": cell,
    "temperature": temperature,
    "inputs": inputs,
    "schedule_sha256": item.identity["scenario"]["schedule_sha256"],
    "oracle_sha256": item.identity["oracle_sha256"],
    "input_bytes_sha256": item.identity["inputs_sha256"],
    "binding_sha256": digest(binding(cell)),
    "numeric_profile_sha256": item.identity["numeric_profile_sha256"],
  }
  return item, subject


def invocation(item: PreparedRow, subject: dict) -> dict:
  batch = item.identity["scenario"]["batch"]
  # The supply stream proves one admission per context. Never relabel a primed run as cold.
  return {
    "schema": "cn_cu_fused3_diagnostic/v1",
    "batch": batch,
    "subject": subject,
    "inputs_sha256": digest(subject),
    "supply_run": digest([batch, subject, item.identity])[:32] if item.row.temperature == "cold" else None,
  }


def _evidence(folder: Path, item: PreparedRow) -> dict[str, str]:
  names = _required_files(item)
  if item.row.temperature == "cold":
    names.add("passive/probe/rvv_supply.jsonl")
  if any((p / "incomplete.json").exists() for p in (folder, folder / "normal", folder / "passive")):
    raise CaptureError("INCOMPLETE", "incomplete original-C capture")
  hashes = {}
  seen: set[tuple[int, int]] = set()
  for name in sorted(names):
    file = resolve(folder, name)
    info = file.stat()
    identity = (info.st_dev, info.st_ino)
    if identity in seen:
      raise CaptureError("input_error", f"aliased raw sample: {name}")
    seen.add(identity)
    hashes[name] = sha(file)
  for file in folder.rglob("*"):
    if file.is_symlink() or (not file.is_dir() and file.relative_to(folder).as_posix() not in hashes):
      raise CaptureError("input_error", "unexpected file or probe in original-C pair")
  return hashes


def grade(item: PreparedRow, subject: dict, folder: Path) -> dict:
  cell = subject["cell"]
  if (
    item.row != recipe(cell, subject["temperature"])
    or item.identity["threshold_registration_sha256"] is not None
  ):
    raise CaptureError("input_error", "not the selected original-C diagnostic")
  evidence = _evidence(folder, item)
  report = regrade_workload_pair(item, folder, ablation=False)
  check_charges(item, folder, report)
  if (
    report["useful_macs"] != 24576
    or report["useful_output_elements"] != 768
    or report["total_l2_bytes"] != 7680
  ):
    fail("wrong measured three-block work or traffic")
  passive = folder / "passive"
  facts = None
  run = invocation(item, subject)["supply_run"]
  if run is not None:
    image = item.images["A"]
    facts = grade_supply(
      passive,
      run=run,
      programs={0: (image.view["image"]["link_layout"]["text_base"], image.text)},
      expected_elements={0: 2304},
    )
    if facts["bridge"]["injected_hold_edges"]:
      fail("unexpected forced stall in cold control")
  values, blocks = check_values(item, passive, report, integer=cell == "V0", supply=facts)
  overlap = check_overlap(item, passive, report, blocks)
  if any(w["first_relu_issue"] <= w["wait_edges"][-1] for w in (*overlap["priming"], overlap)):
    fail("deferred ReLU issued before all chains completed")
  return {
    "schema": "cn_cu_fused3_report/v1",
    "cell": cell,
    "inputs_sha256": digest(subject),
    "workload": report,
    "postprocessing": values,
    "overlap": overlap,
    "supply": {k: facts[k] for k in ("run", "service", "by_owner", "bridge")}
    if facts is not None
    else None,
    "evidence_sha256": evidence,
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
  }
