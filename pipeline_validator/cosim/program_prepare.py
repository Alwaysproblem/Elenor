"""Prepare a PROGRAM-channel endpoint from a C038 release; never builds or installs an image."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from pipeline_validator.package import (
  LoadedPackage,
  PackageError,
  compile_vme_policy,
  kernel_registration,
  load_file,
  package_hash,
  parse_strict,
  verify,
  verify_image,
)

from ..config import HardwareConfig, SimConfig
from ..execution_ir import GlobalBinding
from ..memory.byte_store import ByteStore
from ..memory.hbm_region import HBMRegion
from ..package.binding_ir import canonical, layouts_coexist, slot_program_id_map
from ..package.cu_frame import bind_progress
from ..package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA, V4_SCHEMA
from ..package.cu_progress import inspect_cu_progress, report_digest
from ..package.slot_freeze import freeze_digest, verify_slot_freeze
from ..runtime.program_table import ProgramIdentity, ProgramResidencyManager, ResidencyStorage
from .abi import CN_SETUP_SLOT_BYTES, TrustedProgramSetup
from .cu_abi import CuOperationCommit, CuSetupIdentity, CuTrustedCommit, R5Commit, V4Commit
from .cu_exec_projection import project_exec, project_r5_table, project_v4_table
from .program_service import ProgramImage, ProgramService, TrustedVmeProgramSetup

if TYPE_CHECKING:
  from .rtl_backend import RtlTileBackend


H = Path(__file__).resolve().parents[2] / "hardware/coral_nexus"


@dataclass(frozen=True)
class ProgramRelease:
  """Loader-verified package metadata, available before any Tile or HBM mutation."""

  scenario: dict[str, Any]
  packages: dict[str, LoadedPackage]
  bindings: dict[str, GlobalBinding]
  storage: ResidencyStorage


@dataclass
class PreparedPrograms:
  scenario: dict[str, Any]
  packages: dict[str, LoadedPackage]
  images: dict[str, ProgramImage]
  hbm: HBMRegion
  service: ProgramService
  storage: ResidencyStorage

  def attach(self, manager: ProgramResidencyManager, tile_id: int) -> dict[str, ProgramIdentity]:
    """Prepare one live Group manager for this Tile from measured, Loader-verified placements."""
    manager.configure_storage(self.storage)
    manager.attach(tile_id, self.service)
    return {
      slot: manager.register_image(
        self.images[slot],
        text_base=pkg.view["image"]["link_layout"]["text_base"],
        patch_mask=pkg.view["patch_mask"],
      )
      for slot, pkg in self.packages.items()
    }


def _v4_policy_semantic_identity(policy: Mapping[str, Any]) -> dict[str, Any]:
  """Compare two v4 policies modulo per-slot linked PC windows only."""
  out = dict(policy)
  out["operations"] = [
    {k: v for k, v in row.items() if k not in ("pc_begin", "pc_end")} for row in policy["operations"]
  ]
  out["views"] = [
    {k: v for k, v in row.items() if k not in ("pc_begin", "pc_end")} for row in policy["views"]
  ]
  out["chains"] = [
    {k: v for k, v in row.items() if k not in ("load_a_begin", "load_a_end", "load_b_begin", "load_b_end")}
    if row.get("source") == "preload"
    else dict(row)
    for row in policy["chains"]
  ]
  return out


def _cu_release_kernels_equivalent(ka: Mapping[str, Any], kb: Mapping[str, Any]) -> bool:
  if set(ka) != set(kb):
    return False
  for k in ka:
    if k in ("linked_slot", "cu_progress"):
      continue
    if k == "setup_policy":
      pa, pb = ka[k], kb[k]
      if pa == pb:
        continue
      if (
        isinstance(pa, Mapping)
        and isinstance(pb, Mapping)
        and pa.get("schema") == V4_SCHEMA
        and pb.get("schema") == V4_SCHEMA
        and _v4_policy_semantic_identity(pa) == _v4_policy_semantic_identity(pb)
      ):
        continue
      return False
    if ka[k] != kb[k]:
      return False
  return True


def load_program_release(scenario_path: Path, package_root: Path, *, config_path: Path) -> ProgramRelease:
  """Verify images and their control plane before constructing trusted C ABI setup."""
  scenario = yaml.safe_load(scenario_path.read_text())
  if scenario.get("schema") != "cn_program_scenario/v1" or set(scenario["slots"]) != {"A", "B"}:
    raise ValueError("expected a two-slot cn_program_scenario/v1")
  if scenario["slot_freeze"] != "slot_freeze.json":
    raise ValueError("unrecognized freeze reference")
  freeze = parse_strict((package_root / scenario["slot_freeze"]).read_text())
  config = yaml.safe_load(config_path.read_text())
  is_cu = config.get("kind") == "cu_target"
  if is_cu:
    # The CU Loader validates the full independent config against the canonical target.
    target = config
  elif config.get("kind") == "cs1_target":
    params = json.loads((H / "configs/params.d/upstream_coralnpu.json").read_text())["params"]
    target = {
      "rvv_vlen": next(p["value"] for p in params if p["name"] == "rvv_vlen_bits"),
      "context_count": config["constraints"]["context_count"],
      "tensor_input_bytes": 2,
      "accumulator_bytes": 4,
      "tensor_output_bytes": 2,
    }
  else:
    raise ValueError("a CS1 or CU target is required")
  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  bindings = {
    name: GlobalBinding(name=name, **fields) for name, fields in scenario["launch_bindings"].items()
  }
  packages: dict[str, LoadedPackage] = {}
  for slot, spec in scenario["slots"].items():
    if spec["package"] != f"{slot}/package.json":
      raise ValueError(f"invalid package path for slot {slot}")
    path = package_root / spec["package"]
    loaded = load_file(
      path,
      compiled_path=path.with_name("compiled_program.json"),
      hw=hw,
      sim=sim,
      actual_bindings=bindings,
      target=target,
      image_path=path.with_name("image.elf"),
      slot_freeze=freeze,
    )
    if loaded.package_hash != spec["package_hash"]:
      raise PackageError("SCENARIO_HASH_MISMATCH", f"$.slots.{slot}.package_hash")
    packages[slot] = loaded
  verify_slot_freeze(freeze, packages)
  geometry = freeze["slot_geometry"]
  if is_cu:
    release_pin = {
      "freeze_sha256": freeze_digest(freeze),
      "image_sha256": {slot: pkg.view["image"]["bytes_sha256"] for slot, pkg in packages.items()},
    }
    if scenario.get("release") != release_pin:
      raise PackageError("CU_RELEASE_IDENTITY", "$.release", "index differs from the verified pair")
    a, b = (packages[slot].view for slot in ("A", "B"))
    ka, kb = (pkg["binding_manifest"]["kernels"][0] for pkg in (a, b))
    if a["control_plane"] != b["control_plane"] or not _cu_release_kernels_equivalent(ka, kb):
      raise PackageError("CU_RELEASE_IDENTITY", "$.slots", "slots do not describe the same program")
    limits = {**config["memory"], "program_slots": len(slot_program_id_map())}
  else:
    limits = config["constraints"]
  for field in ("itcm_bytes", "dtcm_bytes", "program_slots"):
    if limits[field] != geometry[field]:
      raise PackageError("TARGET_MISMATCH", f"$.slot_geometry.{field}")
  return ProgramRelease(scenario, packages, bindings, ResidencyStorage.from_slot_freeze(freeze))


def _native_package(loaded: LoadedPackage, *, vme: bool) -> dict[str, Any]:
  """Check the selected CS1 image against its original seal, not a composed slot index."""
  if not isinstance(loaded, LoadedPackage):
    raise PackageError("NATIVE_RELEASE_IDENTITY", "$.slots", "expected a Loader-verified program")
  package = loaded.to_dict()
  verify(package)
  (kernel,) = package["binding_manifest"]["kernels"]
  (entry,) = loaded.view["binding_manifest"]["kernels"]
  registration = kernel_registration(kernel.get("kernel_id", "")) or {}
  kind = "vme" if vme else "rvv"
  pin = "slot_pin" if vme else "linked_slot"
  if (
    registration.get("class") != kind
    or registration.get("launch_rule") != f"{kind}_frame"
    or loaded.vme_policy.is_vme is not vme
    or loaded.vme_policy != compile_vme_policy(package)
  ):
    raise PackageError("NATIVE_RELEASE_CLASS", "$.binding_manifest", f"expected {kind}_frame")
  if (
    package["package_hash"] != loaded.package_hash
    or loaded.view["image"]["bytes_sha256"] != package["image"]["bytes_sha256"]
    or loaded.view["target_fingerprint"] != package["target_fingerprint"]
    or loaded.view["package_hash"] != loaded.package_hash
    or package["target_fingerprint"]["context_count"] != 2
    or any(entry.get(k) != kernel[k] for k in ("kernel_id", "kernel_version", "mode_table", pin))
    or (not vme and any(k in entry for k in ("slot_pin", "native_entry", "policy_pin", "entry_class")))
    or loaded.view["image"]["entry"] != package["image"]["entry"]
    or loaded.view["image"]["link_layout"] != package["image"]["link_layout"]
    or not isinstance(loaded.text, bytes)
    or len(loaded.text) != package["image"]["text_bytes"]
  ):
    raise PackageError("NATIVE_RELEASE_IDENTITY", "$.slots", "changed CS1 C2 image or linked identity")
  return package


def rvv_companion_setup(
  vme: TrustedVmeProgramSetup, companion: tuple[LoadedPackage, bytes]
) -> TrustedProgramSetup:
  """Count an independently sealed RVV image in v2 without granting it a native carrier."""
  from pipeline_validator.cosim.run import scalar_launch_setup_for

  if not isinstance(companion, tuple) or len(companion) != 2 or not isinstance(companion[1], bytes):
    raise PackageError("RVV_COMPANION_INVALID", "$.image", "expected (LoadedPackage, original ELF bytes)")
  loaded, elf = companion
  package = _native_package(loaded, vme=False)
  if verify_image(package, elf) != loaded.text:
    raise PackageError("RVV_COMPANION_INVALID", "$.image", "text differs from verified ELF")
  slot = package["binding_manifest"]["kernels"][0]["linked_slot"]["slot"]
  other = "B" if slot == "A" else "A"
  setup = scalar_launch_setup_for(loaded)
  ids = slot_program_id_map()
  if (
    vme.program_id != ids[other]
    or vme.slot_address != ("A", "B").index(other) * CN_SETUP_SLOT_BYTES
    or setup.program_id != ids[slot]
    or setup.slot_address != ("A", "B").index(slot) * CN_SETUP_SLOT_BYTES
    or vme.package_hash == setup.package_hash
    or vme.program_epoch != setup.program_epoch
  ):
    raise PackageError("RVV_COMPANION_INVALID", "$.slots", "expected distinct fixed CS1 slots at epoch 0")
  return setup


def compose_exec_releases(
  sources: dict[str, ProgramRelease], bindings: dict[str, GlobalBinding]
) -> ProgramRelease:
  """Select fixed linked slots from separately verified releases, never synthesize a freeze.

  The in-memory index only supplies the PROGRAM upload locations. The original
  per-image program IDs, hashes, freeze links and Slot addresses are immutable.
  """
  if set(sources) != {"A", "B"} or sources["A"].storage != sources["B"].storage:
    raise PackageError("CU_RELEASE_IDENTITY", "$.slot_geometry", "incompatible program storage")
  storage = sources["A"].storage
  a, b = (sources[s].packages[s] for s in ("A", "B"))
  mixed = any("slot_pin" in p.view["binding_manifest"]["kernels"][0] for p in (a, b))
  if mixed and (
    a.vme_policy.is_vme == b.vme_policy.is_vme
    or a.view["target_fingerprint"] != b.view["target_fingerprint"]
  ):
    raise PackageError("NATIVE_RELEASE_CLASS", "$.slots", "expected a VME and an RVV on the same target")
  slots = {}
  packages = {}
  ranges = [(b.base_iova, b.base_iova + b.size_bytes) for b in bindings.values()]
  for slot, source in sources.items():
    image = source.packages[slot]
    if mixed:
      package = _native_package(image, vme=image.vme_policy.is_vme)
      (kernel,) = package["binding_manifest"]["kernels"]
      pin = kernel["slot_pin" if image.vme_policy.is_vme else "linked_slot"]
    else:
      pin = image.view["binding_manifest"]["kernels"][0]["linked_slot"]
    release = source.scenario.get("release", {})
    spec = source.scenario["slots"][slot]
    base = spec["hbm_iova"]
    if (
      pin["slot"] != slot
      or pin["freeze_sha256"] != release.get("freeze_sha256")
      or release.get("image_sha256", {}).get(slot) != image.view["image"]["bytes_sha256"]
      or image.package_hash != spec["package_hash"]
      or type(base) is not int
      or base < 0
    ):
      raise PackageError("CU_RELEASE_IDENTITY", f"$.slots.{slot}", "mismatched linked source")
    ranges.append((base, base + len(image.text)))
    slots[slot] = dict(spec)
    packages[slot] = image
  ranges.sort()
  layouts_coexist(packages["A"].view, packages["B"].view)
  if any(low < high for (_, high), (low, _) in pairwise(ranges)):
    raise PackageError("CU_RELEASE_IDENTITY", "$.slots", "overlapping PROGRAM or private HBM sources")
  if ranges[-1][1] > HardwareConfig().hbm_capacity_bytes:
    raise PackageError("CU_RELEASE_IDENTITY", "$.slots", "out-of-range PROGRAM or private HBM source")
  return ProgramRelease({"slots": slots}, packages, bindings, storage)


def cu_staging_commit(
  loaded: LoadedPackage, *, target: dict[str, Any], program_epoch: int
) -> CuTrustedCommit:
  """Project an independently loaded package to T002 metadata, never to a legacy launch setup."""
  package = loaded.to_dict()
  (entry,) = package["binding_manifest"]["kernels"]
  if entry.get("entry_class") != "cu_frame":
    raise PackageError("CU_ENTRY_CLASS", "$.binding_manifest", "not a CU program")
  link = entry["linked_slot"]
  identity = (
    link["program_id"],
    entry["kernel_version"],
    bytes.fromhex(loaded.package_hash),
    program_epoch,
    link["text_base"],
    link["text_base"],
    len(loaded.text),
    hashlib.sha256(loaded.text).digest(),
    link["entry"],
  )
  policy = canonical(entry["setup_policy"])
  if entry["setup_policy"]["schema"] == R5_SCHEMA:
    if package_hash(package) != loaded.package_hash or package["package_hash"] != loaded.package_hash:
      raise PackageError("CU_EXEC_SOURCE_CHANGED", "$.package_hash")
    # Staging carries a full u64 epoch. The legacy C030 PROGRAM port has a
    # separate, narrower admission check; never truncate to it here.
    setup = CuSetupIdentity(*identity)
    checked = inspect_cu_progress(
      loaded.text,
      entry_offset=setup.entry_pc - setup.text_base,
      policy=entry["setup_policy"],
      frame_envelope=entry["frame_envelope"],
      target=target,
    )
    report = bind_progress(
      checked.report,
      policy=entry["setup_policy"],
      link=link,
      control=package["control_plane"],
      kernel_version=entry["kernel_version"],
      frame=entry["frame_envelope"],
    )
    digest = report_digest(report)
    if entry["cu_progress"] != {"version": report["version"], "sha256": digest}:
      raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress")
    table = project_r5_table(
      entry["setup_policy"],
      target=target,
      text_bytes=setup.text_bytes,
      expected_sha256=report["policy_sha256"],
      stack_low=checked.stack_low,
      stack_top=checked.stack_top,
    )
    return R5Commit(
      setup,
      target["name"],
      canonical(target["capabilities"]),
      policy,
      target,
      report["policy_sha256"],
      bytes.fromhex(digest),
      hashlib.sha256(table).digest(),
      checked.stack_low,
      checked.stack_top,
    )
  if entry["setup_policy"]["schema"] == V4_SCHEMA:
    if package_hash(package) != loaded.package_hash or package["package_hash"] != loaded.package_hash:
      raise PackageError("CU_EXEC_SOURCE_CHANGED", "$.package_hash")
    setup = CuSetupIdentity(*identity)
    checked = inspect_cu_progress(
      loaded.text,
      entry_offset=setup.entry_pc - setup.text_base,
      policy=entry["setup_policy"],
      frame_envelope=entry["frame_envelope"],
      target=target,
    )
    report = bind_progress(
      checked.report,
      policy=entry["setup_policy"],
      link=link,
      control=package["control_plane"],
      kernel_version=entry["kernel_version"],
      frame=entry["frame_envelope"],
    )
    digest = report_digest(report)
    if entry["cu_progress"] != {"version": report["version"], "sha256": digest}:
      raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress")
    low, top = checked.stack_low, checked.stack_top
    if low == top:
      low = top = 0
    elif top & 15:
      raise PackageError(
        "CU_EXEC_STACK_ALIGNMENT", "$.frame_envelope", "nonempty stack top must be 16-byte aligned"
      )
    table = project_v4_table(
      entry["setup_policy"],
      target=target,
      text_bytes=setup.text_bytes,
      expected_sha256=report["policy_sha256"],
      stack_low=low,
      stack_top=top,
    )
    return V4Commit(
      setup,
      target["name"],
      canonical(target["capabilities"]),
      policy,
      target,
      report["policy_sha256"],
      bytes.fromhex(digest),
      hashlib.sha256(table).digest(),
      low,
      top,
    )
  legacy = TrustedProgramSetup(*identity)
  commit = CuOperationCommit if entry["setup_policy"]["schema"] == OPERATION_SCHEMA else CuTrustedCommit
  return commit(
    CuSetupIdentity.from_trusted_setup(legacy.to_c()),
    target["name"],
    canonical(target["capabilities"]),
    policy,
    target,
    hashlib.sha256(policy).hexdigest(),
  )


def prepare_programs(
  scenario_path: Path, package_root: Path, *, config_path: Path, hbm: HBMRegion | None = None
) -> PreparedPrograms:
  return prepare_program_release(
    load_program_release(scenario_path, package_root, config_path=config_path), hbm=hbm
  )


def prepare_program_release(release: ProgramRelease, *, hbm: HBMRegion | None = None) -> PreparedPrograms:
  """Upload a verified release into the actual Group HBM after constructing the Tile port."""
  packages = release.packages
  if any(
    k.get("entry_class") == "cu_frame"
    for p in packages.values()
    for k in p.view["binding_manifest"]["kernels"]
  ):
    raise PackageError(
      "CU_EXECUTION_UNAVAILABLE", "$.binding_manifest", "legacy PROGRAM upload cannot run cu_frame"
    )
  return _upload(release, packages, hbm, {})


def prepare_exec_program_release(
  release: ProgramRelease, *, port: RtlTileBackend, target: dict[str, Any], hbm: HBMRegion
) -> PreparedPrograms:
  """Authorize upload against a successfully bound native exec session, not just a package class."""
  committed = {p.identity.program_id: p for p in port.bound_exec_projections}
  if not committed:
    raise PackageError("CU_EXEC_SESSION", "$.slots")
  epochs: dict[int, int] = {}
  packages: dict[str, LoadedPackage] = {}
  for slot, loaded in release.packages.items():
    (entry,) = loaded.view["binding_manifest"]["kernels"]
    pid = entry.get("linked_slot", {}).get("program_id")
    if pid not in committed:
      continue  # A one-slot session does not stage the release's other, unbound program.
    attested = committed.pop(pid)
    if project_exec(loaded, target=target, program_epoch=attested.identity.program_epoch) != attested:
      raise PackageError("CU_EXEC_IDENTITY", f"$.slots.{slot}", "not this session's table and linked text")
    epochs[pid] = attested.identity.program_epoch
    packages[slot] = loaded
  if committed:
    raise PackageError("CU_EXEC_IDENTITY", "$.slots", "bound setup not supplied by this release")
  return _upload(release, packages, hbm, epochs)


def _upload(
  release: ProgramRelease, packages: dict[str, LoadedPackage], hbm: HBMRegion | None, epochs: dict[int, int]
) -> PreparedPrograms:
  scenario, bindings = release.scenario, release.bindings
  hw = HardwareConfig()
  owns_hbm = hbm is None
  if hbm is None:
    hbm = HBMRegion(size_bytes=hw.hbm_capacity_bytes, byte_store=ByteStore())
  # Preflight all ranges against the live Group without exposing a partial upload on a bad second slot.
  ranges = list(hbm.bound_ranges())
  missing = []
  for binding in bindings.values():
    live = hbm.get_handle(binding.name)
    if live is None:
      missing.append(binding)
    elif (live.base_address, live.size_bytes, hbm.permissions(binding.name)) != (
      binding.base_iova,
      binding.size_bytes,
      binding.permissions,
    ):
      raise ValueError(f"incompatible launch binding {binding.name}")
  source_ranges = []
  for slot, loaded in packages.items():
    (kernel,) = loaded.view["binding_manifest"]["kernels"]
    pin = kernel["linked_slot"] if "linked_slot" in kernel else kernel["slot_pin"]
    name = f"program:{pin['program_id']}:{kernel['kernel_version']}"
    if name in bindings or hbm.get_handle(name) is not None:
      raise ValueError(f"program source binding already in use: {name}")
    source_ranges.append((scenario["slots"][slot]["hbm_iova"], len(loaded.text)))
  for base, length in [*((b.base_iova, b.size_bytes) for b in missing), *source_ranges]:
    end = base + length
    if type(base) is not int or base < hbm.base_iova or end > hbm.base_iova + hbm.size_bytes:
      raise ValueError("program prepare exceeds HBM address range")
    if any(base < high and low < end for low, high in ranges):
      raise ValueError("overlapping program prepare HBM binding")
    ranges.append((base, end))
  service = ProgramService(hbm=hbm)
  for binding in missing:
    hbm.bind_external(binding)
  images = {}
  native = any(p.vme_policy.is_vme for p in packages.values())
  for slot, loaded in packages.items():
    (kernel,) = loaded.view["binding_manifest"]["kernels"]
    pin = kernel["linked_slot"] if "linked_slot" in kernel else kernel["slot_pin"]
    image = ProgramImage(
      pin["program_id"],
      kernel["kernel_version"],
      bytes.fromhex(loaded.package_hash),
      epochs.get(pin["program_id"], 0),
      loaded.text,
      () if native and not loaded.vme_policy.is_vme else loaded.vme_policy.to_setup_words(),
      asm_ranges=tuple(tuple(r) for r in kernel.get("native_entry", {}).get("asm_ranges", ())),
    )
    service.register_image(image, hbm_iova=scenario["slots"][slot]["hbm_iova"])
    images[slot] = image
  assert hbm.byte_store is not None
  if owns_hbm:
    hbm.byte_store.validate_seed_coverage()
  return PreparedPrograms(scenario, packages, images, hbm, service, release.storage)


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--scenario", required=True, type=Path)
  parser.add_argument("--package-root", required=True, type=Path)
  parser.add_argument("--config", required=True, type=Path)
  args = parser.parse_args()
  run = prepare_programs(args.scenario, args.package_root, config_path=args.config)
  print(
    json.dumps(
      {
        slot: {
          "package_hash": im.package_hash.hex(),
          "text_bytes": len(im.text),
          "text_sha256": hashlib.sha256(im.text).hexdigest(),
          "hbm_iova": run.scenario["slots"][slot]["hbm_iova"],
        }
        for slot, im in run.images.items()
      },
      indent=2,
    )
  )


if __name__ == "__main__":
  main()
