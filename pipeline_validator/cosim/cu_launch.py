"""CU oneTile schedule, stimuli and independent launch resolution.

Shared by the native RTL runner (``native_cu``) and the offline regrade
(``cu_regrade``) without importing any checker module.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import CONTRACT

from ..package import PackageError, parse_strict
from ..package.cu_operand import operand_moves, operand_stream
from ..package.cu_progress import report_digest
from .cu_abi import canonical_bytes, sha256_hex
from .cu_capture import capture_inputs, file_sha256
from .cu_exec_abi import CuExecError, verify_exec_receipt
from .cu_execution import CuProgram, compile_cu, compile_cu_v4
from .cu_plan import MODE_PINS, V4Plan, check_bindings, resolve_inputs_plan, resolve_plan, resolve_v4_plan
from .cu_tasks import task_inputs, validate_inputs
from .cu_terminals import load_case, resolve_case, stimulus
from .run import REPO_ROOT, CosimInputError

_NUMERIC_PROFILE = CONTRACT.parents[2] / "protocol/w3_numeric_profile_v1.yaml"
_RELEASE_MEMBERS = (
  "release.yaml",
  "slot_freeze.json",
  *(
    f"{slot}/{name}"
    for slot in ("A", "B")
    for name in ("package.json", "compiled_program.json", "image.elf", "cu_progress.json")
  ),
)


def _resolve_target_and_library(
  target_name: str,
  config: Path,
  library: Path | None,
  mask: int,
  *,
  require_library: bool = True,
  table_version: int | None = None,
  receipt_sha256: str | None = None,
) -> tuple[dict[str, Any], int, dict[str, Any] | None]:
  canonical_cfg = REPO_ROOT / "hardware/coral_nexus/configs" / f"{target_name}.yaml"
  if (
    type(mask) is not int
    or mask != 1
    or (require_library and library is None)
    or not canonical_cfg.is_file()
    or not config.is_file()
    or (raw := config.read_bytes()) != canonical_cfg.read_bytes()
  ):
    raise CosimInputError("CU requires Tile 0, the matching canonical target and an explicit library")
  target: dict[str, Any] = yaml.safe_load(raw)
  if not isinstance(target, dict) or target.get("name") != target_name:
    raise CosimInputError("canonical target configuration mismatch")
  instances: int = target["capabilities"]["physical_instance_count"]
  meta: dict[str, Any] | None = None
  if library is not None:
    if not library.is_file():
      raise CosimInputError(f"CU library is not a regular file: {library}")
    try:
      if table_version is None:
        meta = verify_exec_receipt(library, target=target)
      else:
        meta = verify_exec_receipt(
          library, target=target, table_version=table_version, receipt_sha256=receipt_sha256
        )
    except CuExecError as exc:
      raise CosimInputError(str(exc)) from exc
  return target, instances, meta


def _binding_relocations(program: CuProgram) -> dict[str, dict[str, Any]]:
  return {
    name: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
    for name, b in program.bindings.items()
  }


def _check_release_files(root: Path) -> None:
  if not root.is_dir():
    raise CosimInputError(f"CU release root is not a directory: {root}")
  for rel in _RELEASE_MEMBERS:
    member = (root / rel).resolve()
    if not member.is_relative_to(root) or not member.is_file():
      raise CosimInputError(f"missing or external CU release member: {rel}")


def _progress(path: Path, expected_sha256: str) -> dict:
  try:
    progress = parse_strict(path.read_text())
  except (PackageError, ValueError, OSError) as exc:
    raise CosimInputError(f"invalid progress report: {exc}") from exc
  if not isinstance(progress, dict) or report_digest(progress) != expected_sha256:
    raise CosimInputError("progress report differs from the Loader-verified ELF audit")
  return progress


def _pipeline_stimuli(
  injections: list[dict[str, Any]], kernel: dict[str, Any]
) -> Iterator[tuple[str, dict[str, Any]]]:
  policy = kernel["setup_policy"]
  actions = policy["actions"]
  blocks = operand_moves(policy)
  first_a, late_a = blocks[0][0], blocks[-1][0]
  first_chain = next(i for i, row in enumerate(actions) if row["kind"] == "chain")
  late = actions[late_a]
  hold = next(i["edges"] for i in injections if i["kind"] == "delay_read")
  for i, item in enumerate(injections):
    name = f"{i}-{item['kind']}"
    if item["kind"] == "delay_read":
      yield (
        name,
        item
        | {
          "action": late_a,
          "handle": kernel["ins"][late["binding"]]["handle"],
          "l2_offset": late["l2_offset"],
          "byte_length": late["byte_length"],
        },
      )
    else:
      for target, action in (("read", first_a), ("consume", first_chain)):
        yield f"{name}-{target}", item | {"stimulus": f"hold_{target}", "hold": hold, "action": action}


def stimuli(doc: dict[str, Any], kernel: dict[str, Any], mode: str) -> Iterator[tuple[str, dict[str, Any]]]:
  yield "base", {}
  policy = kernel["setup_policy"]
  if operand_stream(policy):
    yield from _pipeline_stimuli(doc["inject"], kernel)
    return
  for i, item in enumerate(doc.get("inject", [])):
    if item["mode"] != mode:
      continue
    name = f"{i}-{item['kind']}"
    kind = item["kind"]
    if kind == "missing_policy":
      yield name, item
      continue
    idx = next((j for j, b in enumerate(policy["bindings"]) if b["name"] == item.get("binding")), 0)
    view = (*kernel["ins"], *kernel["outs"])[idx]
    actions = [(n, a) for n, a in enumerate(policy["actions"]) if a.get("binding") == idx]
    action, move = actions[0]
    if kind.startswith("delay_"):
      yield name, item | {"handle": view["handle"]}
    elif kind == "out_of_range":
      for field, limit in (
        ("frame_offset", policy["frame_bytes"]),
        ("l2_offset", policy["bindings"][idx]["byte_length"]),
        ("length", move["byte_length"] + 2),
      ):
        yield f"{name}-{field}", item | {"stimulus": field, "operand": limit, "action": action}
    elif kind == "overlap":
      for direction in ("read", "write"):
        holds = [
          p["edges"] for p in doc["inject"] if p["mode"] == mode and p["kind"] == f"delay_{direction}"
        ]
        if not holds or max(holds) >= 1 << 32:
          raise CosimInputError("overlap requires finite read and write stress durations")
        yield (
          f"{name}-{direction}",
          item | {"stimulus": f"hold_{direction}", "hold": max(holds), "action": action},
        )
    else:
      yield name, item | {"stimulus": kind, "action": action, "operand": 0}


@dataclass(frozen=True)
class CuLaunch:
  program: CuProgram
  cases: dict[int, Any]
  kernel: dict[str, Any]
  inputs: dict[str, bytes]
  progress: dict[str, Any]

  def grading_inputs(self, identity: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    image = self.program.image
    return {
      "case": case,
      "identity": identity,
      "inputs": self.inputs,
      "kernel": self.kernel,
      "progress": self.progress,
      "text": image.text,
      "base": image.view["image"]["link_layout"]["text_base"],
    }


@dataclass(frozen=True)
class InputLaunch:
  program: CuProgram
  library: Path
  inputs: dict[str, bytes]
  identity: dict[str, Any]
  budget: int
  receipt_sha256: str
  progress: dict[str, Any]


def prepare_inputs(
  doc: dict[str, Any], scenario: Path, config: Path, library: Path | None, mask: int = 1
) -> InputLaunch:
  """Adapt a raw cn_cu_inputs/v1 plan into an authenticated v3 launch without an oracle."""
  root, pins, input_specs = resolve_inputs_plan(doc)
  target_name: str = doc["target"]
  receipt_sha256: str = doc["receipt_sha256"]
  target, instances, _ = _resolve_target_and_library(
    target_name, config, library, mask, table_version=3, receipt_sha256=receipt_sha256
  )
  assert library is not None
  if not scenario.is_file():
    raise CosimInputError(f"scenario is not a regular file: {scenario}")
  scenario_sha256 = file_sha256(scenario)
  _check_release_files(root)
  slot: str = doc["slot"]
  epoch: int = doc["program_epoch"]
  try:
    if instances == 1:
      (only_pin,) = pins
      program = compile_cu(root, slot, config, target, epoch, ctx=only_pin)
    else:
      program = compile_cu(root, slot, config, target, epoch, pins=pins)
  except CosimInputError:
    raise
  except (PackageError, ValueError, OSError) as exc:
    raise CosimInputError(str(exc)) from exc
  if any(p.table_version != 3 for p in program.projections):
    raise CosimInputError("cn_cu_inputs/v1 requires an authenticated v3 CU package")
  progress = {}
  for slot_name, image in program.release.packages.items():
    kernel = image.view["binding_manifest"]["kernels"][0]
    verified = _progress(root / slot_name / "cu_progress.json", kernel["cu_progress"]["sha256"])
    if slot_name == slot:
      progress = verified
  inputs: dict[str, bytes] = {}
  for name, (path, _) in input_specs.items():
    binding = program.bindings.get(name)
    if binding is None or binding.permissions != "r":
      raise CosimInputError(f"input {name}: not a scheduled read-only binding")
    if not path.is_file() or path.stat().st_size != binding.size_bytes:
      raise CosimInputError(f"input {name}: not a regular file of the sealed size")
    try:
      data = path.read_bytes()
    except OSError as exc:
      raise CosimInputError(f"input {name}: {exc}") from exc
    inputs[name] = data
  validate_inputs(program, inputs)
  schedule: dict[str, Any] = {
    "schema": doc["schema"],
    "scenario_sha256": scenario_sha256,
    "target": target_name,
    "instances": instances,
    "slot": program.slot,
    "max_cycles": doc["max_cycles"],
    "pins": list(pins),
    "receipt_sha256": receipt_sha256,
    "schedule_sha256": program.program.source_hash,
    "package_hash": program.image.package_hash,
    "bindings": _binding_relocations(program),
  }
  identity = capture_inputs(library, config, root, program.setup.program_epoch, inputs, schedule, None)
  for name, (_, digest) in input_specs.items():
    if identity["inputs_sha256"][name] != digest:
      raise CosimInputError(f"input {name}: sha256 mismatch")
  return InputLaunch(program, library, inputs, identity, doc["max_cycles"], receipt_sha256, progress)


@dataclass(frozen=True)
class V4Launch:
  """One authenticated cn_cu_v4_onetile/v1 launch; separates dual-slot staging from per-Context pins."""

  plan: V4Plan
  program: CuProgram
  programs: dict[int, CuProgram]
  progress_by_slot: dict[str, dict[str, Any]]
  dual_slot_verification: dict[str, Any]
  library: Path
  config: Path
  inputs: dict[str, bytes]
  identity: dict[str, Any]


def prepare_v4_launch(
  doc: dict[str, Any], scenario: Path, config: Path, library: Path | None, mask: int = 1
) -> V4Launch:
  """Validate a formal cn_cu_v4_onetile/v1 scenario into a dual-slot authenticated launch."""
  plan = resolve_v4_plan(doc)
  target, instances, _ = _resolve_target_and_library(
    plan.target, config, library, mask, table_version=4, receipt_sha256=plan.receipt_sha256
  )
  assert library is not None
  if not scenario.is_file():
    raise CosimInputError(f"scenario is not a regular file: {scenario}")
  scenario_sha256 = file_sha256(scenario)

  witness_meta: dict[str, str] | None = None
  if plan.witness is not None:
    w_path, w_sha = plan.witness
    if not w_path.is_file():
      raise CosimInputError(f"witness is not a regular file: {w_path}")
    if file_sha256(w_path) != w_sha:
      raise CosimInputError("witness sha256 mismatch")
    witness_meta = {"path": w_path.relative_to(REPO_ROOT.resolve()).as_posix(), "sha256": w_sha}

  _check_release_files(plan.release_paths["A"])
  if plan.release_paths["B"] != plan.release_paths["A"]:
    _check_release_files(plan.release_paths["B"])

  program, programs_by_ctx, progress_by_slot = compile_cu_v4(
    plan.release_paths, plan.slots_by_context, plan.pins, config, target, plan.program_epoch
  )

  projs_by_slot = {"A": program.projections[0], "B": program.projections[1]}
  slot_meta: dict[str, dict[str, Any]] = {}
  for slot in ("A", "B"):
    root = plan.release_paths[slot]
    pkg = program.release.packages[slot]
    proj = projs_by_slot[slot]
    setup = proj.identity
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    if plan.oracle_profile is not None:
      pkg_num = pkg.view.get("numeric_profile_id") or target["capabilities"].get("numeric_profile_id")
      if plan.oracle_profile["numeric_profile"] != pkg_num:
        raise CosimInputError(
          f"slot {slot}: oracle_profile.numeric_profile {plan.oracle_profile['numeric_profile']!r} "
          f"differs from verified package numeric_profile_id {pkg_num!r}"
        )
    slot_meta[slot] = {
      "release_sha256": file_sha256(root / "release.yaml"),
      "slot_freeze_sha256": file_sha256(root / "slot_freeze.json"),
      "package_hash": pkg.package_hash,
      "elf_sha256": file_sha256(root / slot / "image.elf"),
      "text_sha256": setup.text_sha256.hex(),
      "text_base": setup.text_base,
      "text_bytes": setup.text_bytes,
      "entry_pc": setup.entry_pc,
      "program_id": setup.program_id,
      "program_version": setup.program_version,
      "program_epoch": setup.program_epoch,
      "slot_address": setup.slot_address,
      "table_version": proj.table_version,
      "table_sha256": proj.table_sha256.hex(),
      "progress_version": progress_by_slot[slot]["version"],
      "progress_sha256": report_digest(progress_by_slot[slot]),
      "policy_schema": kernel["setup_policy"]["schema"],
      "task_pairs": proj.task_pairs,
    }
  dual_slot_verification = {
    "composed_release": plan.composed_release,
    "slots_verified": ["A", "B"],
    "slots": slot_meta,
  }

  inputs: dict[str, bytes] = {}
  for name, (path, _) in plan.inputs.items():
    binding = program.bindings.get(name)
    if binding is None or binding.permissions != "r":
      raise CosimInputError(f"input {name}: not a scheduled read-only binding")
    if not path.is_file() or path.stat().st_size != binding.size_bytes:
      raise CosimInputError(f"input {name}: not a regular file of the sealed size")
    try:
      data = path.read_bytes()
    except OSError as exc:
      raise CosimInputError(f"input {name}: {exc}") from exc
    inputs[name] = data
  validate_inputs(program, inputs)

  schedule: dict[str, Any] = {
    "schema": plan.schema,
    "scenario_sha256": scenario_sha256,
    "target": plan.target,
    "instances": instances,
    "mode": plan.mode,
    "pins": list(plan.pins),
    "slots_by_context": {str(c): plan.slots_by_context[c] for c in plan.pins},
    "composed_release": plan.composed_release,
    "dual_slot_verification": dual_slot_verification,
    "max_cycles": plan.max_cycles,
    "receipt_sha256": plan.receipt_sha256,
    "schedule_sha256": program.program.source_hash,
    "bindings": _binding_relocations(program),
    "capture": {
      "edges": dict(plan.edge_limits),
      "probe": {s: dict(plan.probe_limits[s]) for s in plan.probe_limits},
      "include_rvv": plan.include_rvv,
    },
    "oracle_profile": plan.oracle_profile,
    "witness": witness_meta,
  }
  identity = capture_inputs(
    library, config, plan.release_paths["A"], plan.program_epoch, inputs, schedule, None
  )
  if plan.release_paths["A"] != plan.release_paths["B"]:
    identity["release_sha256"] = sha256_hex(
      canonical_bytes({slot: slot_meta[slot]["release_sha256"] for slot in ("A", "B")})
    )
    identity["elf_sha256"] = {slot: slot_meta[slot]["elf_sha256"] for slot in ("A", "B")}
  for name, (_, digest) in plan.inputs.items():
    if identity["inputs_sha256"][name] != digest:
      raise CosimInputError(f"input {name}: sha256 mismatch")

  return V4Launch(
    plan=plan,
    program=program,
    programs=programs_by_ctx,
    progress_by_slot=progress_by_slot,
    dual_slot_verification=dual_slot_verification,
    library=library,
    config=config,
    inputs=inputs,
    identity=identity,
  )


class CuSchedule:
  """Resolve launch and offline replay through the same target, Loader and oracle checks."""

  def __init__(
    self,
    doc: dict[str, Any],
    scenario: Path,
    config: Path,
    library: Path | None,
    mask: int = 1,
    *,
    require_library: bool = True,
  ):
    self.w6: dict[str, Any] | None = None
    if "schema" in doc:
      self.root, self.oracle_path = resolve_plan(doc)
      self.modes: list[str] = doc["modes"]
    else:
      self.w6 = doc
      doc, self.root, self.oracle_path = resolve_case(doc)
      self.modes = [self.w6["inject"]["mode"]]
    self.doc = doc
    self.target_name: str = doc["target"]
    self.target, self.instances, self.meta = _resolve_target_and_library(
      self.target_name, config, library, mask, require_library=require_library
    )
    self.library: Path | None = library
    self.config = config
    oracle_dir = REPO_ROOT / "hardware/coral_nexus/verification/oracle"
    if str(oracle_dir) not in sys.path:
      sys.path.insert(0, str(oracle_dir))
    self.oracle_source = file_sha256(oracle_dir / "cu_scenarios.py")
    self.scenario_sha256 = file_sha256(scenario)
    scheduled = sorted({c for mode in self.modes for c in MODE_PINS[mode]})
    if self.instances > 1:
      from cu_scenarios import load_task_case

      self.references: dict[int, Any] = {
        c: load_task_case(self.oracle_path, doc["case"], c, quad=self.instances == 4) for c in scheduled
      }
    else:
      from cu_scenarios import load_case as load_n1

      self.references = dict.fromkeys(scheduled, load_n1(self.oracle_path, doc["case"]))

  def require_library(self) -> Path:
    if self.library is None:
      raise CosimInputError("CU requires an explicit library")
    return self.library

  def compile(self, mode: str, *, reverse: bool = False) -> CuLaunch:
    pins = MODE_PINS[mode][::-1] if reverse else MODE_PINS[mode]
    if self.instances > 1:
      # Deliberately share the linked image, including PCs, across all pins.
      # Neither PC nor program identity can substitute for the Task key.
      program = compile_cu(self.root, "A", self.config, self.target, 0, pins=pins)
    else:
      (ctx,) = pins
      program = compile_cu(self.root, ("A", "B")[ctx], self.config, self.target, 0, ctx)
    cases = {ctx: self.references[ctx] for ctx in pins}
    kernel = program.image.to_dict()["binding_manifest"]["kernels"][0]
    if program.release.scenario["name"] != self.doc["case"]:
      raise CosimInputError("case and release identities differ")
    check_bindings(self.doc, kernel)
    inputs = task_inputs(program, cases, kernel)
    progress = _progress(self.root / program.slot / "cu_progress.json", kernel["cu_progress"]["sha256"])
    return CuLaunch(program, cases, kernel, inputs, progress)

  def variants(
    self, mode: str, *, launch: CuLaunch | None = None
  ) -> Iterator[tuple[str, dict[str, Any], CuLaunch]]:
    compiled = self.compile(mode) if launch is None else launch
    if self.w6 is not None:
      yield self.w6["case"], stimulus(self.w6, compiled.kernel), compiled
      return
    for name, inject in stimuli(self.doc, compiled.kernel, mode):
      yield name, inject, compiled
    if self.instances == 4 and mode == "dual":
      yield "hold", {"kind": "hold_drain"}, compiled
      yield "reversed", {}, self.compile(mode, reverse=True)

  def schedule_identity(self, mode: str, launch: CuLaunch, inject: dict[str, Any]) -> dict[str, Any]:
    program = launch.program
    schedule: dict[str, Any] = {
      "schema": self.doc["schema"],
      "case": self.doc["case"],
      "scenario_sha256": self.scenario_sha256,
      "mode": mode,
      "slot": program.slot,
      "inject": inject,
      "oracle_source": self.oracle_source,
    }
    if self.instances > 1:
      schedule.update(
        schedule_sha256=program.program.source_hash,
        package_hash=program.image.package_hash,
        instances=self.instances,
        pins=list(launch.cases),
        bindings=_binding_relocations(program),
      )
    if self.w6 is not None:
      schedule.update(w6=self.w6["case"], expect=self.w6["expect"], plan_sha256=inject["plan_sha256"])
    return schedule

  def identity(self, mode: str, launch: CuLaunch, inject: dict[str, Any]) -> dict[str, Any]:
    return capture_inputs(
      self.require_library(),
      self.config,
      self.root,
      launch.program.setup.program_epoch,
      launch.inputs,
      self.schedule_identity(mode, launch, inject),
      self.oracle_path,
    )

  def identity_without_library(
    self, mode: str, launch: CuLaunch, inject: dict[str, Any], build: dict[str, Any]
  ) -> dict[str, Any]:
    return {
      "schema": "cn_cu_run_identity/v1",
      "source": build["source"],
      "work_tree_digest": build["work_tree_digest"],
      "library_sha256": build["library_sha256"],
      "build_sha256": build["build_sha256"],
      "target_sha256": file_sha256(self.config),
      "observation_contract_sha256": file_sha256(CONTRACT),
      "release_sha256": file_sha256(self.root / "release.yaml"),
      "elf_sha256": {slot: file_sha256(self.root / slot / "image.elf") for slot in ("A", "B")},
      "program_epoch": launch.program.setup.program_epoch,
      "scenario": self.schedule_identity(mode, launch, inject),
      "inputs_sha256": {key: hashlib.sha256(data).hexdigest() for key, data in launch.inputs.items()},
      "oracle_sha256": file_sha256(self.oracle_path),
      "numeric_profile_sha256": file_sha256(_NUMERIC_PROFILE),
      "residency": "cold",
      "threshold_registration_sha256": None,
    }


def terminal_kwargs(scenario: Path, config: Path, library: Path) -> dict[str, Any]:
  """Recompute the W6 checker's inputs independently of the recorded manifest and report."""
  case = load_case(scenario)
  schedule = CuSchedule(case, scenario, config, library, 1)
  (mode,) = schedule.modes
  launch = schedule.compile(mode)
  identity = schedule.identity(mode, launch, stimulus(case, launch.kernel))
  return launch.grading_inputs(identity, case)
