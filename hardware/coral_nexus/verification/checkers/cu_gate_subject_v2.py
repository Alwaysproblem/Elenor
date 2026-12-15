"""Reconstruct W7 subject bytes from the local laws, Loader and independently enrolled artifacts.

No target is made executable here. D must have a new approved identity and a supported, attested
production provider. The old R5-excluded design name, including a locally toggled flag, is never D.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.scripts.lib.cu_validation_cases import REQUIREMENTS_DOC, WORKLOAD_SUITES
from hardware.coral_nexus.verification.checkers import (
  cu_gate_functional_v2 as functional,
  cu_gate_metrics_v2 as metrics,
)
from hardware.coral_nexus.verification.checkers.cu_ablation_check import ablation_rows, check_programs
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_gate_review_v2 import Approval, _document
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow, workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import (
  PreparedRow,
  _assemble_row,
  inventory,
  prepare_row,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import REPO_ROOT, H
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.native_vme_dual import collect_dispatches


@dataclass(frozen=True, slots=True, kw_only=True)
class _ReviewedD(WorkloadRow):
  approved_target: str

  @property
  def target(self) -> str:
    return self.approved_target


@dataclass(frozen=True, slots=True)
class Study:
  prepared: dict[tuple[str, str], PreparedRow]
  controls: dict[str, obs.ComparisonRow]


def _same(approved: object, actual: object, label: str) -> None:
  if not same_json(approved, actual):
    raise CaptureError("input_error", f"{label} differs from reviewed scope")


def scope() -> dict[str, dict]:
  """The committed laws determine the minimum denominator, even if every file was re-signed."""
  law = obs.load()
  return {
    "workload_set": law["workloads"],
    "comparison_rows": {
      "schema": "cn_cu_comparison_rows/v2",
      "rows": list(metrics.ROW_IDS),
      "functional": functional.requirements(),
      "controls": law["controls"],
    },
    "baselines": metrics.baseline_rules(),
    "measurement_windows": {
      "schema": "cn_cu_windows/v2",
      "windows": law["windows"],
      "work": law["work"],
      "structure": law["structure"],
    },
    "statistical_rules": law["sampling"],
  }


def artifact(approval: Approval, name: str) -> dict:
  data = _document(approval.artifacts[name], approval.artifact_hashes[name])
  if not isinstance(data, dict):
    raise CaptureError("input_error", f"invalid signed document: {name}")
  return data


def check_scope(approval: Approval) -> None:
  if approval.artifact_hashes["requirements"] != sha(REPO_ROOT / REQUIREMENTS_DOC):
    raise CaptureError("input_error", "unapproved requirements revision")
  for name, required in scope().items():
    _same(artifact(approval, name), required, name)


def _enhanced(decision: dict) -> dict:
  """An independent review is necessary, not sufficient to authorize a provider."""
  fields(
    decision,
    {"schema", "decision", "target", "target_sha256", "capabilities_sha256", "service_budget_sha256"},
    "D authorization",
  )
  name = decision["target"]
  frozen = json_object(H / "protocol/cu_exec_v3.json")["targets"]
  if (
    decision["schema"] != "cn_cu_d_authorization/v2"
    or decision["decision"] != "APPROVED"
    or not isinstance(name, str)
    or not re.fullmatch("[a-z][a-z0-9_]*", name)
    or name in frozen["supported"]
    or name in frozen["excluded"]
    or name == "cs1_c2"
  ):
    raise CaptureError("input_error", "D requires a distinct independently approved production target")
  path = H / "configs" / f"{name}.yaml"
  if not path.is_file() or path.is_symlink() or sha(path) != hex_id(decision["target_sha256"], "D target"):
    raise CaptureError("input_error", "D is not a registered target revision")
  target = yaml.safe_load(path.read_bytes())
  caps = target["capabilities"]
  budget = caps.get("rvv_service_budget")
  if (
    target["kind"] != "cu_target"
    or target["name"] != name
    or caps["target_identity"] != name
    or target["support"]["executable"] is not True
    or target["support"]["unit_only"] is not False
    or caps["rvv_service_variant"] != "enhanced"
    or caps["physical_instance_count"] != 3
    or target["capabilities_sha256"] != digest(caps)
    or digest(caps) != decision["capabilities_sha256"]
    or not isinstance(budget, dict)
    or not budget
    or digest(budget) != decision["service_budget_sha256"]
  ):
    raise CaptureError("input_error", "design-only or unverified enhanced RVV capability")
  return target


def _plans(target: str, temperature: str) -> dict[str, WorkloadRow]:
  rows = {}
  for suite in (*WORKLOAD_SUITES, "ablation"):
    plan = ablation_rows(temperature) if suite == "ablation" else workload_rows(suite, temperature)
    for row in plan:
      rows[f"{suite}/{row.name}"] = row
      key = f"{suite}/D_{row.name[2:]}"
      if row.variant == "C" and row.name.startswith("C_") and key in metrics.ROW_IDS:
        rows[key] = _ReviewedD(
          row.workload,
          key.split("/")[1],
          "D",
          row.temperature,
          row.programs,
          row.waves,
          row.prefetch,
          approved_target=target,
        )
  if rows.keys() != set(metrics.ROW_IDS):
    raise CaptureError("input_error", "release recipes differ from required measurement population")
  return rows


def _verified_inputs(root: Path, plans: dict[str, WorkloadRow], enrolled: dict) -> dict:
  """All provider and executable inputs are under the same batch root, including unused slots."""
  builds = root / "builds"
  packages = root / "packages"
  for provider in sorted({row.provider for row in plans.values()}):
    for member in (
      "build_meta.json",
      "libcn_cosim.so",
      "work/materialize_manifest.json",
      "provider_readback.json",
    ):
      resolve(root, f"builds/{provider}/{member}")
    receipt = json_object(builds / provider / "build_meta.json")
    readback = json_object(builds / provider / "provider_readback.json")
    if (
      receipt.get("mutation") is not None
      or receipt["provider_readback"] != readback
      or readback["dlopen"] != "ok"
      or receipt["image"] != json_object(H / "env/image.lock")["tag"]
      or receipt["offline"]["network"] != "none"
    ):
      raise CaptureError("input_error", f"{provider}: wrong physical provider, image or instrumentation")
  for config, name, cu in sorted({(r.config, n, r.cu) for r in plans.values() for n in r.programs}):
    base = f"packages/{config}/{name}"
    for file in ("slot_freeze.json", "release.yaml"):
      resolve(root, f"{base}/{file}")
    for slot in "AB":
      for file in ("image.elf", "compiled_program.json", "package.json"):
        resolve(root, f"{base}/{slot}/{file}")
      if cu:
        resolve(root, f"{base}/{slot}/cu_progress.json")
  actual = inventory(builds, packages, tuple(plans.values()))
  _same(enrolled, actual, "pre-launch build/slot inventory")
  return actual


def _programs(item: PreparedRow) -> dict:
  """Compare executable and compilation identity. Provider-specific package hashes remain separate."""
  result = {}
  for slot, image in item.release.packages.items():
    view = image.to_dict()
    (kernel,) = view["binding_manifest"]["kernels"]
    policy = kernel.get("setup_policy", {})
    policy.pop("target_sha256", None)
    result[slot] = {
      "image": view["image"],
      "text_sha256": hashlib.sha256(image.text).hexdigest(),
      "profile": view["numeric_profile_id"],
      "control": view["control_plane"],
      "kernel_sha256": digest(kernel),
      "resources": view["resource_manifest"],
    }
  return result


def _schedule(item: PreparedRow) -> dict:
  scenario = item.identity["scenario"]
  return {
    k: scenario[k]
    for k in (
      "workload",
      "row",
      "variant",
      "target",
      "provider",
      "schedule_sha256",
      "prefetch_order",
      "waves",
    )
  }


def _profile() -> dict:
  return {
    "hardware_sha256": sha(REPO_ROOT / "pipeline_validator/hardware_config.yaml"),
    "memory_sha256": sha(H / "configs/w4_memory_constraints.yaml"),
    "tiles": 1,
    "contexts": 2,
    "fidelity": "full_memory",
  }


def _work(row: WorkloadRow) -> tuple[str, int, str]:
  # Compare logical input streams in the same order, independent of packaging and A's split epilogue.
  inputs: dict[str, Any] = {}
  y = hashlib.sha256()
  internal = {w.input_from for w in row.measured if w.input_from is not None}
  elements = macs = 0
  for w in row.measured:
    for name, data in w.case.inputs.items():
      if name not in inputs:
        inputs[name] = hashlib.sha256()
      inputs[name].update(data)
    if w.wave_id not in internal:
      out = w.case.outputs["Y"]
      y.update(out)
      elements += len(out) // 2
    macs += w.case.useful_macs
  work = elements if row.workload in ("rvv_steady", "fused") else macs
  return (
    digest(
      {
        "inputs": {k: v.hexdigest() for k, v in inputs.items()},
        "workload": row.workload,
        "macs": macs,
        "elements": elements,
      }
    ),
    work,
    y.hexdigest(),
  )


def control(item: PreparedRow, report: dict | None = None) -> obs.ComparisonRow:
  logical, amount, expected_y = _work(item.row)
  if report is not None:
    unit = "useful_output_elements" if item.row.workload in ("rvv_steady", "fused") else "useful_macs"
    if report["final_y_sha256"] != expected_y or report[unit] != amount:
      raise CaptureError("FAIL", "final output or measured work differs from the registered problem")
  return obs.ComparisonRow(
    digest(
      {
        "logical": logical,
        "y": expected_y,
        "numeric_profile": item.identity["numeric_profile_sha256"],
        "fixed": _profile(),
      }
    ),
    amount,
  )


def _resources(item: PreparedRow) -> dict:
  slots = {}
  for (ordinal, _, role), wave in zip(collect_dispatches(item.entry), item.row.waves, strict=True):
    if wave.slot in slots:
      continue
    layout = role.tile_program.layout
    if layout is None:
      raise CaptureError("input_error", f"missing verified Frame layout at dispatch {ordinal}")
    kernel = item.images[wave.slot].view["binding_manifest"]["kernels"][0]
    slots[wave.slot] = {
      "frame_bytes": layout.reserved_bytes,
      "stripe_bytes": layout.stripe_bytes,
      "task_pairs": kernel.get("setup_policy", {}).get("task_pairs"),
      "entry_class": kernel["entry_class"]
      if item.row.cu
      else ("native_vme" if "native_entry" in kernel else "rvv"),
    }

  return {"slots": slots, "budget_group_cycles": item.budget}


def study_documents(items: dict[tuple[str, str], PreparedRow]) -> dict[str, dict]:
  """Rebuild the four variable subject artifacts, not a hash of the submitted summaries."""
  programs: dict[str, dict] = {}
  providers = {}
  resources: dict[str, dict] = {}
  schedules: dict[str, dict] = {}
  for (name, temp), item in items.items():
    row = item.row
    release = _programs(item)
    schedule = _schedule(item)
    schedule["input_bytes"] = item.identity["inputs_sha256"]
    schedule["logical_control"] = control(item).controls_sha256
    schedules.setdefault(name, {})[temp] = schedule
    if temp == "warm":
      _same(release, programs[name], "cold/warm programs")
      _same(_resources(item), resources[name], "cold/warm resources")
      continue
    programs[name] = release
    resources[name] = _resources(item)
    providers[row.provider] = {
      "target": row.target,
      "target_sha256": item.identity["target_sha256"],
      "capabilities_sha256": item.target["fingerprints"]["constraints_sha256"]
      if row.variant == "A"
      else item.target["capabilities_sha256"],
    }
  for (name, temp), item in items.items():
    if item.row.variant != "D":
      continue
    peer = name.replace("/D_", "/C_")
    _same(programs[name], programs[peer], "C/D both-slot executable or numeric contract")
    _same(resources[name], resources[peer], "C/D resource or budget")
    for k in ("waves", "prefetch_order", "input_bytes", "logical_control"):
      _same(schedules[name][temp][k], schedules[peer][temp][k], f"C/D {k}")
  return {
    "software_lock": {
      "schema": "cn_cu_software_lock/v2",
      "programs": programs,
      "numeric_profile_sha256": sha(H / "protocol/w3_numeric_profile_v1.yaml"),
      "oracle_sha256": sha(Path(__file__).with_name("cu_workloads_check.py")),
    },
    "target_capabilities": {"schema": "cn_cu_gate_targets/v2", "providers": providers},
    "resources": {"schema": "cn_cu_resources/v2", "model": _profile(), "rows": resources},
    "schedule": {"schema": "cn_cu_schedule/v2", "rows": schedules},
  }


def _verify_d(builds: Path, inv: dict, target: dict) -> Path:
  name = target["name"]
  library = builds / name / "libcn_cosim.so"
  # Use the actual production provider verifier; an excluded R5 target cannot be substituted here.
  receipt = verify_exec_receipt(library, target=target, receipt_sha256=inv["builds"][name])
  if receipt["target"] != name or not same_json(
    receipt.get("rvv_service_readback"), target["capabilities"]["rvv_service_budget"]
  ):
    raise CaptureError("input_error", "enhanced service differs from independently approved budget")
  return library


def prepare_study(root: Path, approval: Approval, enrolled: dict) -> Study:
  """Verify every build, release and schedule before consuming any candidate event stream."""
  check_scope(approval)
  target = _enhanced(artifact(approval, "d_authorization"))
  builds, packages = root / "builds", root / "packages"
  plans = {t: _plans(target["name"], t) for t in ("cold", "warm")}
  inv = _verified_inputs(root, plans["cold"], enrolled)
  library = _verify_d(builds, inv, target)
  items: dict[tuple[str, str], PreparedRow] = {}
  controls: dict[str, obs.ComparisonRow] = {}
  for temp, plan in plans.items():
    for name, row in plan.items():
      item = (
        _assemble_row(row, packages, inv, approval.batch, library, target)
        if row.variant == "D"
        else prepare_row(row, builds, packages, inv, approval.batch)
      )
      if (
        row.variant == "D"
        and item.identity["library_sha256"]
        == items[name.replace("/D_", "/C_"), temp].identity["library_sha256"]
      ):
        raise CaptureError("input_error", "D cannot reuse the C provider")
      items[name, temp] = item
      current = control(item)
      if controls.setdefault(name, current) != current:
        raise CaptureError("input_error", "inconsistent warm problem")
    check_programs({r.name: items[k, temp] for k, r in plan.items() if k.startswith("ablation/")})
  for name, expected in study_documents(items).items():
    _same(artifact(approval, name), expected, name)
  for pair in metrics.baseline_rules()["comparisons"]:
    if controls[pair["baseline"]] != controls[pair["candidate"]]:
      raise CaptureError("input_error", f"unequal controls for {pair['axis']}")
  return Study(items, controls)
