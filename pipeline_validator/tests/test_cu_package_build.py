"""T003 acceptance at the package boundary: real linked images, fresh seals and independent reloads."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.compiled_program import (
  parse_compiled_program,
  seal_program,
  serialize_compiled_program,
)
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.program_prepare import (
  cu_staging_commit,
  load_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.run import CosimInputError, scalar_launch_setup_for, trusted_vme_setup_for
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.memory.hbm_region import HBMRegion
from pipeline_validator.package import PackageError, encode, load_text, package_hash, verify
from pipeline_validator.package.binding_ir import H, canonical
from pipeline_validator.package.cu_policy_contract import validate_setup_policy
from pipeline_validator.package.cu_progress import audit_cu_progress
from pipeline_validator.package.instruction_coverage import decode_form
from pipeline_validator.package.slot_freeze import freeze_digest

CU = H / "configs/cu_c2_n1.yaml"
CS1 = H / "configs/cs1_c2.yaml"
NAMES = ("cu_fuse_matmul_relu", "cu_affine_frame")


def build(name: str, config: Path, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      str(H / "scripts/cn.sh"),
      "package",
      "--binding",
      str(H / f"kernels/bindings/{name}.yaml"),
      "--config",
      str(config),
      "--out",
      str(out),
    ],
    capture_output=True,
    text=True,
    check=False,
  )


def build_releases(root: Path) -> dict[str, Path]:
  result = {}
  for name in (*NAMES, "rvv_add"):
    out = root / name
    proc = build(name, CS1 if name == "rvv_add" else CU, out)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result[name] = out
  return result


@pytest.fixture(scope="module")
def packages(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
  return build_releases(tmp_path_factory.mktemp("cu-programs"))


def release(root: Path, target: Path = CU):
  return load_program_release(root / "release.yaml", root, config_path=target)


@pytest.mark.parametrize("name", NAMES)
def test_real_formal_programs_reload_and_do_not_grant_execution(
  name: str, packages: dict[str, Path]
) -> None:
  root = packages[name]
  loaded = release(root)
  target = yaml.safe_load(CU.read_bytes())
  indices = json.loads((root / "slot_freeze.json").read_bytes())
  seen_images = set()
  for slot, pkg in loaded.packages.items():
    image = (root / slot / "image.elf").read_bytes()
    digest = hashlib.sha256(image).hexdigest()
    assert image[:6] == b"\x7fELF\x01\x01" and int.from_bytes(image[18:20], "little") == 243
    assert digest == indices["packages"][slot]["image_sha256"]
    assert pkg.package_hash == indices["packages"][slot]["package_hash"]
    seen_images.add(digest)
    (entry,) = pkg.to_dict()["binding_manifest"]["kernels"]
    assert entry["entry_class"] == "cu_frame" and entry["linked_slot"]["slot"] == slot
    assert entry["linked_slot"]["freeze_sha256"] == freeze_digest(indices)
    policy, envelope = entry["setup_policy"], entry["frame_envelope"]
    staged = cu_staging_commit(pkg, target=target, program_epoch=17)
    assert staged.policy == canonical(policy)
    assert (staged.identity.program_id, staged.identity.program_epoch, staged.identity.package_hash) == (
      entry["linked_slot"]["program_id"],
      17,
      bytes.fromhex(pkg.package_hash),
    )
    for legacy_entry in (scalar_launch_setup_for, trusted_vme_setup_for):
      with pytest.raises(CosimInputError, match="CU_EXECUTION_UNAVAILABLE"):
        legacy_entry(pkg)
    assert validate_setup_policy(
      policy, target=target, expected_sha256=hashlib.sha256(canonical(policy)).hexdigest()
    ) == canonical(policy)
    assert (
      policy["frame_bytes"] == envelope["reserved_bytes"]
      and policy["target_sha256"] == target["capabilities_sha256"]
    )
    moves = [a for a in policy["actions"] if a["kind"] == "move"]
    assert {m["direction"] for m in moves} == {"frame_to_l2", "l2_to_frame"}
    if name == "cu_affine_frame":
      assert policy["task_pairs"] == 0 and {m["carrier"] for m in moves} == {"dynamic_range"}
    else:
      assert policy["task_pairs"] == 1 and {m["carrier"] for m in moves} == {"static_index"}
      assert {a["kind"] for a in policy["actions"]} >= {"phase", "chain"}
      scratch = [r for r in envelope["regions"] if r["kind"] == "scratch"]
      assert scratch
      for m in moves:
        if m["direction"] == "frame_to_l2":  # only final Y is allowed to leave the Frame
          assert all(
            m["frame_offset"] + m["byte_length"] <= r["offset"]
            or r["offset"] + r["size_bytes"] <= m["frame_offset"]
            for r in scratch
          )
  assert set(loaded.packages) == {"A", "B"} and len(seen_images) == 2
  hbm = HBMRegion(byte_store=ByteStore())
  with pytest.raises(PackageError, match="CU_EXECUTION_UNAVAILABLE"):
    prepare_program_release(loaded, hbm=hbm)
  assert not hbm.bound_ranges()


@pytest.mark.parametrize(
  ("name", "config"), [(NAMES[0], CS1), ("rvv_add", CU), (NAMES[1], H / "configs/cu_c2_n2.yaml")]
)
def test_independent_release_target_is_not_interchangeable(
  name: str, config: Path, packages: dict[str, Path]
) -> None:
  with pytest.raises(PackageError) as error:
    release(packages[name], config)
  assert "TARGET" in error.value.code


def _load_args(root: Path) -> tuple[dict, dict[str, Any]]:
  side = root / "A"
  index = yaml.safe_load((root / "release.yaml").read_bytes())
  args = {
    "compiled_text": (side / "compiled_program.json").read_text(),
    "image_bytes": (side / "image.elf").read_bytes(),
    "target": yaml.safe_load(CU.read_bytes()),
    "hw": HardwareConfig(),
    "sim": SimConfig(fidelity="runtime"),
    "actual_bindings": {n: GlobalBinding(name=n, **v) for n, v in index["launch_bindings"].items()},
    "slot_freeze": json.loads((root / "slot_freeze.json").read_bytes()),
  }
  return json.loads((side / "package.json").read_bytes()), args


def _renew_index(package: dict, freeze: dict) -> None:
  package["package_hash"] = package_hash(package)
  freeze["packages"]["A"]["package_hash"] = package["package_hash"]


@pytest.mark.parametrize("field", ["frame_envelope", "cu_progress"])
def test_rehashing_the_package_and_sidecar_does_not_prove_semantics(
  packages: dict[str, Path], field: str
) -> None:
  package, args = _load_args(packages[NAMES[0]])
  entry = package["binding_manifest"]["kernels"][0]
  if field == "cu_progress":
    entry[field]["sha256"] = hashlib.sha256(b"different linked-byte report").hexdigest()
  else:
    # Keep the same Frame schema, geometry and bounds, but relabel real scratch as an input.
    region = next(r for r in entry[field]["regions"] if r["kind"] == "scratch")
    region["name"] += "_wrong"
  _renew_index(package, args["slot_freeze"])
  verify(package)  # structural schema and all package/sidecar hash fields are consistent
  with pytest.raises(PackageError) as exc:
    load_text(encode(package), **args)
  assert exc.value.code.startswith("CU_FRAME" if field == "frame_envelope" else "CU_PROGRESS"), exc.value


def test_semantic_compiled_program_reload_is_not_a_second_hash_check(packages: dict[str, Path]) -> None:
  package, args = _load_args(packages[NAMES[1]])
  program = parse_compiled_program(args["compiled_text"])
  task = program.entry
  assert isinstance(task, ExecTileGroupTask)
  # The source remains intact, but one role now has a different actual L2 binding.
  key, role = next(iter(task.role_bindings.items()))
  forged = replace(role, actuals=("unbound_t003_input", *role.actuals[1:]))
  program = seal_program(
    replace(program, entry=replace(task, role_bindings={**task.role_bindings, key: forged}))
  )
  args["compiled_text"] = serialize_compiled_program(program)
  package["control_plane"]["artifact_hash"] = program.artifact_hash
  _renew_index(package, args["slot_freeze"])
  assert parse_compiled_program(args["compiled_text"]).artifact_hash == program.artifact_hash
  verify(package)
  with pytest.raises(PackageError) as exc:
    load_text(encode(package), **args)
  assert exc.value.code == "CONTROL_PLANE_REJECTED", exc.value


def test_swapped_slot_freeze_refuses_before_install(packages: dict[str, Path]) -> None:
  package, args = _load_args(packages[NAMES[0]])
  freeze = copy.deepcopy(args["slot_freeze"])
  freeze["packages"]["A"], freeze["packages"]["B"] = freeze["packages"]["B"], freeze["packages"]["A"]
  args["slot_freeze"] = freeze
  with pytest.raises(PackageError, match="SLOT_"):
    load_text(encode(package), **args)


def test_real_fused_elf_rejects_unprocessed_c_and_same_credit_deadlock(packages: dict[str, Path]) -> None:
  loaded = release(packages[NAMES[0]]).packages["A"]
  (entry,) = loaded.to_dict()["binding_manifest"]["kernels"]
  policy, env = entry["setup_policy"], entry["frame_envelope"]
  text = bytearray(loaded.text)
  (at,) = (
    i
    for i in range(0, len(text), 4)
    if decode_form(int.from_bytes(text[i : i + 4], "little")) == "vfmax.vv"
  )
  text[at : at + 4] = (0x13).to_bytes(4, "little")  # omit ReLU: C cannot be substituted for final Y
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    audit_cu_progress(bytes(text), entry_offset=0, policy=policy, frame_envelope=env)
  # Move the actual phase request before the first input. Its eventual WAIT
  # would see both producers, but the earlier reservation must already fail.
  original = bytes(loaded.text)
  sites = json.loads((packages[NAMES[0]] / "A/cu_progress.json").read_bytes())["helper_sites"]
  phase = next(i for i, a in enumerate(policy["actions"]) if a["kind"] == "phase")
  pc = next(s["pc"] for s in sites if s["csr"] == "nexus.cu.action.submit" and s["operand"] == phase)
  reordered = original[pc : pc + 4] + original[:pc] + original[pc + 4 :]
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    audit_cu_progress(reordered, entry_offset=0, policy=policy, frame_envelope=env)
  policy["events"][0]["after"] = [1]  # first input holds the credit needed by its future producer
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    audit_cu_progress(bytes(loaded.text), entry_offset=0, policy=policy, frame_envelope=env)


def test_affine_repeated_l2_destination_rejects_linked_elf_before_publication(tmp_path, monkeypatch):
  monkeypatch.syspath_prepend(str(H / "scripts/lib"))
  builder = importlib.import_module("cu_kernel_build")
  lib = tmp_path / "lib"
  source = lib / "cu"
  shutil.copytree(builder.LIB / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(builder.LIB / filename, lib / filename)
  monkeypatch.setattr(builder, "LIB", lib)
  name = "cu_affine_frame"
  asm = source / f"{name}.S"
  prefix, after_store = asm.read_text().split("vse16.v v24,(t5)")
  # Only the outgoing L2 destination changes. Both source Frame halves are still written/moved.
  original = "CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,t6"
  assert after_store.count(original) == 1
  asm.write_text(
    prefix + "vse16.v v24,(t5)" + after_store.replace(original, "CN_CSR_NEXUS_CU_PARAM_L2_OFFSET,x0")
  )
  out = tmp_path / "release"
  with pytest.raises(builder.BuildError) as rejected:
    builder.build(
      yaml.safe_load((H / f"kernels/bindings/{name}.yaml").read_bytes()),
      yaml.safe_load(CU.read_bytes()),
      out,
    )
  assert rejected.value.code == "CU_L2_OUTPUT_INCOMPLETE"
  assert not out.exists()
