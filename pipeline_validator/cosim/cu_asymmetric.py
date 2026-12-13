"""AT-02: a fixed validation schedule over two independently sealed N3 programs."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_regrade import quad_hold

from ..config import _StrictHwYamlLoader
from ..execution_ir import GlobalBinding, launch_descriptors
from ..package import PackageError, parse_strict
from ..package.cu_operand import operand_stream
from ..package.cu_progress import report_digest
from .cu_abi import canonical_bytes, sha256_hex
from .cu_capture import capture_inputs, evidence_digests, file_sha256
from .cu_exec_abi import CuExecError, verify_exec_receipt
from .cu_exec_projection import CuExecProjection, project_exec
from .cu_execution import CuProgram, compile_schedule, sealed_program
from .cu_plan import CONTRACT, MODE_PINS, _validate
from .cu_schedule import build_schedule, private_bindings
from .cu_tasks import binding_inputs, check_chain_reference
from .native_cu import _run
from .native_vme_dual import collect_dispatches, dispatch_symbol, verify_case_roles
from .program_prepare import ProgramRelease, compose_exec_releases, load_program_release
from .run import EXIT_FAIL, EXIT_INCOMPLETE, EXIT_PASS, REPO_ROOT, CosimInputError, _write_json

H = REPO_ROOT / "hardware/coral_nexus"
SCENARIO = H / "verification/scenarios/cu_asymmetric_onetile.yaml"


@dataclass(frozen=True)
class AsymmetricLaunch:
  program: CuProgram
  programs: dict[int, CuProgram]
  kernels: dict[int, dict]
  progress: dict[int, dict]
  cases: dict[int, Any]
  inputs: dict[str, bytes]
  identity: dict
  inject: dict


@dataclass(frozen=True)
class _Role:
  root: Path
  release: ProgramRelease
  slot: str
  projection: CuExecProjection
  sealed: Any
  kernel: dict
  progress: dict
  case: Any
  identity: dict


def _resolve(doc: dict, scenario: Path) -> tuple[Path, Path]:
  """Only the repository-relative package location may differ from the registered recipe."""
  reference = yaml.load(SCENARIO.read_bytes(), Loader=_StrictHwYamlLoader)
  raw = doc.get("package_root")
  if not isinstance(raw, str):
    raise CosimInputError("asymmetric CU package_root must be a string")
  defs = parse_strict(CONTRACT.read_text())["$defs"]
  _validate(raw, defs["path"], defs, "package_root")
  reference["package_root"] = raw
  actual = yaml.load(scenario.read_bytes(), Loader=_StrictHwYamlLoader)
  if canonical_bytes(reference) != canonical_bytes(doc) or canonical_bytes(actual) != canonical_bytes(doc):
    raise CosimInputError("asymmetric CU plan differs from the registered scenario")
  root = (REPO_ROOT / raw).resolve()
  oracle = (REPO_ROOT / reference["oracle_scenario"]).resolve()
  if not root.is_relative_to(REPO_ROOT) or not oracle.is_relative_to(REPO_ROOT) or not oracle.is_file():
    raise CosimInputError("missing or external asymmetric CU input")
  return root, oracle


def _load_role(root: Path, spec: dict, config: Path, target: dict, case: Any) -> _Role:
  name, slot = spec["release"], spec["slot"]
  directory = (root / name).resolve()
  if not directory.is_relative_to(root):
    raise CosimInputError(f"release outside the asymmetric package root: {name}")
  members = ["release.yaml", "slot_freeze.json"]
  for label in ("A", "B"):
    members.extend(
      f"{label}/{file}"
      for file in ("package.json", "compiled_program.json", "image.elf", "cu_progress.json")
    )
  for member in members:
    path = (directory / member).resolve()
    if not path.is_relative_to(directory) or not path.is_file():
      raise CosimInputError(f"missing or external release member: {name}/{member}")
  release = load_program_release(directory / "release.yaml", directory, config_path=config)
  if release.scenario["name"] != spec["case"]:
    raise CosimInputError(f"wrong asymmetric CU release for {name}")
  audits = {}
  for label, image in release.packages.items():
    audit = parse_strict((directory / label / "cu_progress.json").read_text())
    pin = image.view["binding_manifest"]["kernels"][0]["cu_progress"]
    if report_digest(audit) != pin["sha256"] or audit["version"] != pin["version"]:
      raise CosimInputError(f"{name}/{label}: progress differs from the audited ELF")
    audits[label] = audit
  selected = release.packages[slot]
  sealed = sealed_program(directory, slot, release)
  kernel = selected.to_dict()["binding_manifest"]["kernels"][0]
  if dispatch_symbol(sealed.source_ir) != spec["case"]:
    raise CosimInputError(f"{name}: unexpected sealed tile.program")
  projection = project_exec(selected, target=target, program_epoch=0)
  policy = kernel["setup_policy"]
  demand = policy["task_pairs"]
  phases = [a["instances"] for a in policy["actions"] if a["kind"] == "phase"]
  chains = [(a["logical_slot"], a["bank"]) for a in policy["actions"] if a["kind"] == "chain"]
  expected = {"A": [(0, 0), (1, 0)], "B": [(0, 0), (0, 1)]}[slot]
  if (
    operand_stream(policy)
    or demand != projection.task_pairs
    or phases != [demand]
    or chains != expected
    or len({logical for logical, _ in chains}) != demand
    or any(a["carrier"] != "static_index" for a in policy["actions"] if a["kind"] == "move")
  ):
    raise CosimInputError(f"{name}: expected the sealed asymmetric slot/bank order {expected}")
  check_chain_reference(case, len(chains))
  setup = projection.identity
  identity = {
    **spec,
    "release_sha256": file_sha256(directory / "release.yaml"),
    "slot_freeze_sha256": file_sha256(directory / "slot_freeze.json"),
    "elf_sha256": {s: file_sha256(directory / s / "image.elf") for s in release.packages},
    "package_hashes": {s: p.package_hash for s, p in release.packages.items()},
    "progress_sha256": {s: report_digest(audit) for s, audit in audits.items()},
    "control_sha256": sealed.artifact_hash,
    "package_hash": selected.package_hash,
    "program_id": setup.program_id,
    "version": setup.program_version,
    "program_epoch": setup.program_epoch,
    "slot_address": setup.slot_address,
    "text_sha256": setup.text_sha256.hex(),
    "table_sha256": projection.table_sha256.hex(),
    "task_pairs": demand,
  }
  return _Role(directory, release, slot, projection, sealed, kernel, audits[slot], case, identity)


def _check_work(roles: dict[int, _Role], caps: dict) -> None:
  def authored_operations(role: _Role) -> list[dict]:
    # Each ELF's linked PC bounds are authenticated by its own Loader/progress audit.
    return [
      {k: v for k, v in op.items() if k not in ("pc_begin", "pc_end")}
      for op in role.kernel["setup_policy"]["operations"]
    ]

  demands = {ctx: r.projection.task_pairs for ctx, r in roles.items()}
  if demands[0] != caps["task_limit"] or sum(demands.values()) != caps["physical_instance_count"]:
    raise CosimInputError("asymmetric CU roles do not fill the target with the required 2+1 demand")
  left, right = roles[0], roles[1]
  if (
    left.sealed.artifact_hash != right.sealed.artifact_hash
    or left.release.bindings != right.release.bindings
    or left.kernel["setup_policy"]["bindings"] != right.kernel["setup_policy"]["bindings"]
    or authored_operations(left) != authored_operations(right)
  ):
    raise CosimInputError("asymmetric releases do not seal the same control program, views and selectors")
  if len({(r.case.vme_flags, r.case.rvv_flags) for r in roles.values()}) != len(roles):
    raise CosimInputError("indistinguishable asymmetric Task flags")
  count = sum(r.case.blocks for r in roles.values())
  flags = {
    pair
    for role in roles.values()
    for pair in zip(role.case.chain_vme_flags, role.case.chain_rvv_flags, strict=True)
  }
  if len(flags) != count:
    raise CosimInputError("asymmetric flags cannot distinguish all four partial sums")
  for attr in ("inputs", "outputs"):
    blocks: dict[str, set[memoryview]] = {}
    for role in roles.values():
      for name, blob in getattr(role.case, attr).items():
        width, tail = divmod(len(blob), role.case.blocks)
        if not width or tail:
          raise CosimInputError(f"invalid oracle block extent for {name}")
        parts = blocks.setdefault(name, set())
        data = memoryview(blob)
        parts.update(data[i : i + width] for i in range(0, len(blob), width))
    if any(len(parts) != count for parts in blocks.values()):
      raise CosimInputError("non-discriminating asymmetric oracle blocks")


class AsymmetricSchedule:
  """Shared live and offline resolution. No legacy N3 plan gains a new mode."""

  def __init__(self, doc: dict, scenario: Path, config: Path, library: Path | None, mask: int = 1):
    if type(mask) is not int or mask != 1 or library is None or not isinstance(doc, dict):
      raise CosimInputError("asymmetric CU requires Tile 0, the registered plan and a library")
    self.doc = doc
    self.config = config
    self.library = library
    try:
      self.root, self.oracle_path = _resolve(doc, scenario)
      self.scenario_sha256 = file_sha256(scenario)
      if config.read_bytes() != (H / "configs" / f"{doc['target']}.yaml").read_bytes():
        raise CosimInputError("asymmetric CU requires its canonical N3 target")
      self.target = yaml.safe_load(config.read_bytes())
      self.instances = self.target["capabilities"]["physical_instance_count"]
      self.meta = verify_exec_receipt(library, target=self.target)
      oracle = H / "verification/oracle"
      if str(oracle) not in sys.path:
        sys.path.insert(0, str(oracle))
      from cu_scenarios import load_task_case

      self.oracle_source = file_sha256(oracle / "cu_scenarios.py")
      self.roles: dict[int, _Role] = {}
      for spec in doc["roles"]:
        ctx = spec["context"]
        case = load_task_case(self.oracle_path, spec["case"], ctx, quad=True)
        self.roles[ctx] = _load_role(self.root, spec, config, self.target, case)
      _check_work(self.roles, self.target["capabilities"])
      sources = {role.slot: role.release for role in self.roles.values()}
      # Reserve addresses identically in both controls and all dual orders.
      high = max(r.scenario["slots"][s]["hbm_iova"] + len(r.packages[s].text) for s, r in sources.items())
      originals = self.roles[0].release.bindings
      self.bindings = {c: private_bindings(originals, high, (c,)) for c in self.roles}
      merged: dict[str, GlobalBinding] = {}
      for bindings in self.bindings.values():
        if merged.keys() & bindings.keys():
          raise CosimInputError("overlapping asymmetric global names")
        merged.update(bindings)
      self.release = compose_exec_releases(sources, merged)
    except CosimInputError:
      raise
    except (PackageError, CuExecError, OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
      raise CosimInputError(f"invalid asymmetric CU input: {exc}") from exc
    self.release_sha256 = sha256_hex(
      canonical_bytes({r.slot: r.identity["release_sha256"] for r in self.roles.values()})
    )
    self._compiled: dict[tuple[int, ...], tuple[CuProgram, dict[int, CuProgram]]] = {}

  def variants(self) -> Iterator[tuple[str, str]]:
    for mode in self.doc["modes"]:
      yield mode, "base"
      if mode == "dual":
        for name in ("reversed", "hold", "cancel0", "cancel1"):
          yield mode, name

  def _programs(self, pins: tuple[int, ...]) -> tuple[CuProgram, dict[int, CuProgram]]:
    if pins in self._compiled:
      return self._compiled[pins]
    template = self.roles[0]
    source = build_schedule(
      template.sealed.source_ir, template.sealed.entry, template.kernel, pins, layout=tuple(self.roles)
    )
    bindings = {n: b for c, group in self.bindings.items() if c in pins for n, b in group.items()}
    hw, compiled, entry = compile_schedule(source, self.target, bindings)
    dispatches = collect_dispatches(entry)
    if tuple(role.context_id for _, _, role in dispatches) != pins:
      raise CosimInputError("the compiled asymmetric dispatches differ from their pins")
    programs = {}
    for ctx, dispatch in zip(pins, dispatches, strict=True):
      role = self.roles[ctx]
      (reference,) = role.sealed.entry.role_bindings.values()
      errors = verify_case_roles([dispatch], reference, [ctx])
      if errors:
        raise CosimInputError(f"ctx{ctx}: " + "; ".join(errors))
      programs[ctx] = CuProgram(
        self.target,
        role.release,
        role.slot,
        (role.projection,),
        hw,
        role.sealed,
        role.sealed.entry,
        tuple(launch_descriptors(reference)),
        self.bindings[ctx],
      )
    program = CuProgram(
      self.target,
      replace(self.release, bindings=bindings),
      programs[pins[0]].slot,
      tuple(r.projection for r in self.roles.values()),
      hw,
      compiled,
      entry,
      tuple(desc for _, _, role in dispatches for desc in launch_descriptors(role)),
      bindings,
      {ctx: p.slot for ctx, p in programs.items()},
    )
    self._compiled[pins] = (program, programs)
    return program, programs

  def compile(self, mode: str, name: str, base: dict | None = None) -> AsymmetricLaunch:
    if (mode, name) not in self.variants():
      raise CosimInputError("unknown asymmetric CU variant")
    pins = MODE_PINS[mode][::-1] if name == "reversed" else MODE_PINS[mode]
    program, programs = self._programs(pins)
    cases = {ctx: self.roles[ctx].case for ctx in pins}
    kernels = {ctx: self.roles[ctx].kernel for ctx in pins}
    progress = {ctx: self.roles[ctx].progress for ctx in pins}
    inputs = {}
    for ctx, case in cases.items():
      inputs.update(binding_inputs(program, {ctx: case}, kernels[ctx]))
    inject: dict = {}
    if name == "hold":
      if base is None:
        raise CosimInputError("asymmetric drain hold requires dual/base witnesses")
      inject = quad_hold({"witnesses": base})
    elif name in ("cancel0", "cancel1"):
      inject = {"mode": mode, "trigger": "dual_mac", "ctx": int(name[-1])}
    schedule = {
      "schema": self.doc["schema"],
      "target": self.target["name"],
      "scenario_sha256": self.scenario_sha256,
      "oracle_source": self.oracle_source,
      "schedule_sha256": program.program.source_hash,
      "instances": self.instances,
      "mode": mode,
      "name": name,
      "pins": list(pins),
      "roles": [r.identity for r in self.roles.values()],
      "bindings": {
        n: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
        for n, b in program.bindings.items()
      },
      "inject": inject,
    }
    identity = capture_inputs(
      self.library,
      self.config,
      self.roles[0].root,
      program.setup.program_epoch,
      inputs,
      schedule,
      self.oracle_path,
    )
    # The top level describes the actual selection, not a fictitious common freeze.
    # Nested per-role identities retain both source releases including their unused ELFs.
    identity["release_sha256"] = self.release_sha256
    identity["elf_sha256"] = {r.slot: r.identity["elf_sha256"][r.slot] for r in self.roles.values()}
    return AsymmetricLaunch(program, programs, kernels, progress, cases, inputs, identity, inject)

  def manifest(self) -> dict:
    return {
      "scenario_sha256": self.scenario_sha256,
      "library_sha256": self.meta["library_sha256"],
      "config_sha256": file_sha256(self.config),
      "release_sha256": self.release_sha256,
      "roles": [r.identity for r in self.roles.values()],
      "oracle_sha256": file_sha256(self.oracle_path),
    }


def run_plan(doc: dict, scenario: Path, config: Path, library: Path | None, mask: int, out: Path) -> int:
  schedule = AsymmetricSchedule(doc, scenario, config, library, mask)
  from hardware.coral_nexus.verification.checkers.cu_asymmetric_check import grade_case

  results = {}
  base = None
  try:
    for mode, name in schedule.variants():
      launch = schedule.compile(mode, name, base)
      key = f"{mode}/{name}"
      dest = out / key
      args = (
        launch.program,
        schedule.library,
        launch.cases,
        launch.identity,
        launch.inputs,
        doc["max_cycles"],
        launch.inject,
        False,
      )
      normal = _run(*args, dest / "normal", None, programs=launch.programs)
      actual = _run(*args, dest / "passive", dest / "normal", programs=launch.programs)
      if normal != actual:
        fail("observation changed the service transcript")
      witnesses = grade_case(launch, dest, name=name, base=base)
      if key == "dual/base":
        base = witnesses
      window = parse_strict((dest / "passive/window.json").read_text())
      evidence = evidence_digests(dest)
      results[key] = {
        "verdict": "PASS",
        "witnesses": witnesses,
        "retirements": actual["retirements"],
        "retirement_identity_sha256": actual["retirement_identity_sha256"],
        "cycles": actual["cycles"],
        "withheld": actual["withheld"],
        "outputs": window["outputs"],
        "flags": window["flags"],
        "admissions": window["admissions"],
        "inject": launch.inject,
        "edges_sha256": evidence["passive/edges.jsonl"],
        "evidence_sha256": evidence,
      }
      _write_json(dest / "report.json", results[key])
  except CaptureError as exc:
    if exc.verdict == "input_error":
      raise CosimInputError(str(exc)) from exc
    incomplete = exc.verdict == "INCOMPLETE"
    _write_json(
      out / ("incomplete.json" if incomplete else "report.json"),
      {"verdict": exc.verdict, "reason": str(exc)},
    )
    print(exc, file=sys.stderr)
    return EXIT_INCOMPLETE if incomplete else EXIT_FAIL
  _write_json(out / "manifest.json", schedule.manifest())
  _write_json(out / "report.json", {"verdict": "PASS", "runs": results})
  _write_json(
    out / "run_end.json",
    {
      "schema": "cn_cu_run_end/v1",
      "verdict": "PASS",
      "report_sha256": file_sha256(out / "report.json"),
      "manifest_sha256": file_sha256(out / "manifest.json"),
    },
  )
  return EXIT_PASS
