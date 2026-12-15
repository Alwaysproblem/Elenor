"""T003 acceptance at the package boundary: real linked images, fresh seals and independent reloads."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import shutil
import struct
import subprocess
from dataclasses import replace
from itertools import pairwise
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
from pipeline_validator.cosim.cu_abi import CuOperationCommit, R5Commit
from pipeline_validator.cosim.cu_exec_projection import (
  ACTION,
  BINDING,
  CHAIN_V3,
  HEADER_V3,
  OPERATION_V3,
  VIEW_V3,
  project_exec,
  project_exec_n1,
)
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.cu_plan import check_bindings
from pipeline_validator.cosim.program_prepare import (
  cu_staging_commit,
  load_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.run import CosimInputError, scalar_launch_setup_for, trusted_vme_setup_for
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.memory.hbm_region import HBMRegion
from pipeline_validator.package import (
  PackageError,
  encode,
  load_text,
  package_hash,
  seal,
  verify,
  verify_image,
)
from pipeline_validator.package.binding_ir import H, canonical
from pipeline_validator.package.cu_frame import bind_progress
from pipeline_validator.package.cu_operand import operand_moves, operand_stream
from pipeline_validator.package.cu_policy_contract import R5_SCHEMA, R5_SEAL_SHA256, validate_setup_policy
from pipeline_validator.package.cu_progress import _form, audit_cu_progress, report_digest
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


def _load_args(root: Path, config: Path = CU, slot: str = "A") -> tuple[dict, dict[str, Any]]:
  side = root / slot
  index = yaml.safe_load((root / "release.yaml").read_bytes())
  args = {
    "compiled_text": (side / "compiled_program.json").read_text(),
    "image_bytes": (side / "image.elf").read_bytes(),
    "target": yaml.safe_load(config.read_bytes()),
    "hw": HardwareConfig(),
    "sim": SimConfig(fidelity="runtime"),
    "actual_bindings": {n: GlobalBinding(name=n, **v) for n, v in index["launch_bindings"].items()},
    "slot_freeze": json.loads((root / "slot_freeze.json").read_bytes()),
  }
  return json.loads((side / "package.json").read_bytes()), args


def _renew_index(package: dict, freeze: dict) -> None:
  slot = package["binding_manifest"]["kernels"][0]["linked_slot"]["slot"]
  package["package_hash"] = package_hash(package)
  freeze["packages"][slot]["package_hash"] = package["package_hash"]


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


@pytest.fixture
def private_cu_library(tmp_path, monkeypatch):
  monkeypatch.syspath_prepend(str(H / "scripts/lib"))
  builder = importlib.import_module("cu_kernel_build")
  lib = tmp_path / "lib"
  source = lib / "cu"
  shutil.copytree(builder.LIB / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(builder.LIB / filename, lib / filename)
  monkeypatch.setattr(builder, "LIB", lib)
  return builder, source


def test_affine_repeated_l2_destination_rejects_linked_elf_before_publication(tmp_path, private_cu_library):
  builder, source = private_cu_library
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


@pytest.fixture(scope="module")
def operation_packages(tmp_path_factory: pytest.TempPathFactory) -> dict[int, tuple[Path, Path]]:
  root = tmp_path_factory.mktemp("cu-operations")
  result = {}
  for n, name in ((2, "cu_pair_task"), (3, "cu_dual_chain"), (4, "cu_quad")):
    target = H / f"configs/cu_c2_n{n}.yaml"
    proc = build(name, target, root / name)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result[n] = root / name, target
  return result


@pytest.mark.parametrize("assembly", ["../cu_dual_chain", "cu_quad.S", 4])
def test_schedule_requires_a_local_assembly_stem(tmp_path, monkeypatch, assembly):
  monkeypatch.syspath_prepend(str(H / "scripts/lib"))
  import cu_kernel_build as builder

  binding = yaml.safe_load((H / "kernels/bindings/cu_quad.yaml").read_bytes())
  target = yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())
  with pytest.raises(builder.BuildError) as error:
    builder.build(binding | {"assembly": assembly}, target, tmp_path / "quad")
  assert error.value.code == "CU_BINDING"


@pytest.mark.parametrize(("origin", "device"), [(3, 4), (4, 3)])
def test_shared_dual_chain_frame_does_not_authorize_cross_target_load(operation_packages, origin, device):
  root, _ = operation_packages[origin]
  _, config = operation_packages[device]
  with pytest.raises(PackageError, match="TARGET"):
    release(root, config)
  with pytest.raises(CosimInputError, match="TARGET_MISMATCH"):
    compile_cu(root, "A", config, yaml.safe_load(config.read_bytes()), 0, pins=(0,))


def test_operation_projection_binds_both_placements_and_actual_parent_sites(operation_packages):
  modes = json.loads((H / "protocol/w3_vme_mode_tables_v1.json").read_bytes())["reference"]["modes"]
  pairs = {row["name"]: (row["mtype"], row["vtype"]) for row in modes if row["enabled"]}
  selector = json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())["address"]
  for n, (root, config) in operation_packages.items():
    target = yaml.safe_load(config.read_bytes())
    programs = release(root, config).packages
    identities = set()
    for slot, pkg in programs.items():
      (entry,) = pkg.to_dict()["binding_manifest"]["kernels"]
      policy, link = entry["setup_policy"], entry["linked_slot"]
      assert not operand_stream(policy)  # MOVE → phase → chain is not a direct stream dependency.
      setup = cu_staging_commit(pkg, target=target, program_epoch=91)
      assert isinstance(setup, CuOperationCommit) and setup.policy == canonical(policy)
      projection = project_exec(pkg, target=target, program_epoch=91)
      assert projection.identity == setup.identity
      assert projection.identity.text_sha256 == hashlib.sha256(pkg.text).digest()
      identities.add((projection.identity.program_id, projection.identity.text_base))
      assert projection.identity.text_base == link["text_base"]
      with pytest.raises(PackageError, match="CU_EXEC_TARGET"):
        project_exec_n1(pkg, target=target, program_epoch=91)
      data = projection.table_bytes
      frame, low, high, demand, bindings, actions, count = struct.unpack_from("<7Q", data)
      assert (frame, low, high, demand) == (entry["frame_envelope"]["reserved_bytes"], 0, 0, min(2, n - 1))
      assert projection.task_pairs == demand
      assert (bindings, actions, count) == (3, len(policy["actions"]), 3 * demand)
      first = 8 * (7 + bindings * 3 + actions * 14)
      words = [word for (word,) in struct.iter_unpack("<I", pkg.text)]
      rows = list(struct.iter_unpack("<9Q", data[first:]))
      for index, (op, raw) in enumerate(zip(policy["operations"], rows, strict=True)):
        select = (selector << 20) | (index << 15) | (5 << 12) | 0x73
        parents = [4 * (i + 1) for i, word in enumerate(words) if word == select]
        assert raw == (
          op["chain"],
          op["step"] == "seed",
          op["step"] == "mac",
          op["step"] == "drain",
          min(parents),
          max(parents) + 4,
          *pairs[op["mode"]],
          op["operand_group"],
        )
      with pytest.raises(ValueError, match="CU_EXEC_TABLE"):
        _ = replace(projection, table_bytes=data[:-8]).task_pairs
      with pytest.raises(ValueError, match="CU_EXEC_TABLE"):
        _ = replace(projection, table_version=1).task_pairs
      proof = json.loads((root / slot / "cu_progress.json").read_bytes())
      assert proof["text_sha256"] == projection.identity.text_sha256.hex()
      assert proof["settled_l2_outputs"] == {"Y": [[0, 512 * demand]]}
      for i, op in enumerate(policy["operations"]):
        parents = [p for p in proof["matrix_parents"] if p["operation"] == i]
        assert {p["mt"] for p in parents} == {0}
        assert sum(p["count"] for p in parents) == (1 if op["step"] == "seed" else 16)
        tail = op["chain"] == 1 and op["step"] == "mac"
        assert sum(p["count"] for p in parents if p["tn"] == 12) == int(tail)
    assert len(identities) == 2
    rvv = yaml.safe_load((H / "configs/cu_c2_n3_rvv.yaml").read_bytes())
    with pytest.raises(PackageError, match="CU_EXEC_TARGET"):
      project_exec(programs["A"], target=rvv, program_epoch=91)


def _replace_text(package: dict, args: dict, text: bytes) -> None:
  """Update every ELF, placement and index digest, leaving semantic replay as the deciding check."""
  image = args["image_bytes"]
  original = bytes(verify_image(package, image))
  assert len(text) == len(original) and text != original
  start = image.index(original)
  args["image_bytes"] = image[:start] + text + image[start + len(text) :]
  _repin_image(package, args)


def _repin_image(package: dict, args: dict) -> None:
  sha = hashlib.sha256(args["image_bytes"]).hexdigest()
  package["image"]["bytes_sha256"] = sha
  link = package["binding_manifest"]["kernels"][0]["linked_slot"]
  link["image_sha256"] = sha
  freeze = args["slot_freeze"]
  next(row for row in freeze["slots"] if row["name"] == link["slot"])["image_sha256"] = sha
  freeze["packages"][link["slot"]]["image_sha256"] = sha
  link["freeze_sha256"] = freeze_digest(freeze)


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("n2_task", "CU_RANGE"),
    ("n2_phase", "CU_RANGE"),
    ("peer_phase", "CU_RANGE"),
    ("future_submit", "CU_WAIT_BEFORE_PRODUCER"),
    ("future_end", "CU_WAIT_BEFORE_PRODUCER"),
    ("nested_phase", "CU_PHASE_ORDER"),
  ],
)
def test_at02a_quota_and_self_wait_refused_before_launch(operation_packages, defect, code):
  root, config = operation_packages[2 if defect.startswith("n2_") else 3]
  package, args = _load_args(root, config)
  policy = package["binding_manifest"]["kernels"][0]["setup_policy"]
  actions = policy["actions"]
  phase = next(i for i, a in enumerate(actions) if a["kind"] == "phase")
  if defect.startswith("n2_"):
    actions[phase]["instances"] = 2
    if defect == "n2_task":
      policy["task_pairs"] = 2
  elif defect == "peer_phase":
    # A cannot keep its two lanes by waiting on B's two-wide phase.
    # A dependency is a private index, never a foreign Context + index.
    chain = next(a for a in actions if a["kind"] == "chain")
    policy["events"][chain["event"]]["after"] = [{"ctx_slot": 1, "event": actions[phase]["event"]}]
  else:
    # Reorder real linked instructions, not just the metadata. Keep every
    # producer/END in the two WAIT cases: a later producer does not suffice.
    report = json.loads((root / "A/cu_progress.json").read_bytes())
    sites = {(s["csr"], s["operand"]): s["pc"] for s in report["helper_sites"]}
    first, second = (i for i, a in enumerate(actions) if a["kind"] == "chain")
    submit = "nexus.cu.action.submit"
    wait = "nexus.event.wait"
    text = bytearray(verify_image(package, args["image_bytes"]))
    if defect == "nested_phase":
      dst, src = sites[submit, second], sites[submit, phase]
      text[dst : dst + 4] = text[src : src + 4]
    else:
      chain = first if defect == "future_submit" else second
      dst = sites[submit, first] if defect == "future_submit" else sites["nexus.cu.chain.end", 1]
      src = sites[wait, actions[chain]["event"]]
      assert sites[wait, actions[phase]["event"]] < dst < src
      text[dst : dst + 4], text[src : src + 4] = text[src : src + 4], text[dst : dst + 4]
    _replace_text(package, args, bytes(text))
  _renew_index(package, args["slot_freeze"])
  if code == "CU_RANGE":
    # The policy range is already public at package validation. Pass raw
    # canonical JSON to the Loader so an encoder refusal cannot stand in for it.
    with pytest.raises(PackageError, match="CU_RANGE"):
      verify(package)
  else:
    verify(package)
  for validate, data in ((seal, package), (load_text, canonical(package).decode())):
    with pytest.raises(PackageError) as rejected:
      validate(data, **args)
    assert rejected.value.code == code, rejected.value
    if defect.startswith("n2_"):
      assert ("task_pairs" if defect == "n2_task" else ".instances") in str(rejected.value)
    elif defect == "peer_phase":
      assert "events.after" in str(rejected.value)


def test_operation_replay_rejects_rehashed_metadata_and_instruction_mutations(operation_packages):
  root, config = operation_packages[3]
  report = json.loads((root / "A/cu_progress.json").read_bytes())
  sites = {(r["csr"], r["operand"]): r["pc"] for r in report["helper_sites"]}
  for defect, code in (
    ("smaller_grant", "CU_CHAIN_ORDER"),
    ("busy_bank", "CU_OPERATION_BANK_BUSY"),
    ("unopened", "CU_OPERATION_BINDING"),
    ("missing_select", "CU_SELECT_MISSING"),
    ("intervene", "CU_SELECT_PENDING"),
    ("wrong_window", "CU_SELECT_PC"),
    ("wrong_mode", "CU_SELECT_MODE"),
    ("changed_mt", "CU_OPERATION_MT"),
    ("duplicate_row", "CU_OPERATION_DRAIN"),
    ("wrong_end", "CU_CHAIN_ORDER"),
    ("wait_before_end", "CU_WAIT_BEFORE_PRODUCER"),
    ("repeat_first_stripe", "CU_CHAIN_OUTPUT_INCOMPLETE"),
    ("downgrade", "CU_UNPROVED_INSTRUCTION"),
  ):
    pkg, args = _load_args(root, config)
    policy = pkg["binding_manifest"]["kernels"][0]["setup_policy"]
    actions, ops = policy["actions"], policy["operations"]
    chains = [i for i, row in enumerate(actions) if row["kind"] == "chain"]
    seed = next(op for op in ops if op["chain"] == 1 and op["step"] == "seed")
    mac = next(op for op in ops if op["chain"] == 1 and op["step"] == "mac")
    drain = next(op for op in ops if op["chain"] == 1 and op["step"] == "drain")
    if defect == "smaller_grant":
      next(row for row in actions if row["kind"] == "phase")["instances"] = 1
    elif defect == "busy_bank":
      actions[chains[1]]["logical_slot"] = actions[chains[0]]["logical_slot"]
    elif defect == "wrong_window":
      seed["pc_end"] = seed["pc_begin"]
      seed["pc_begin"] -= 4  # covers the selector instead of the parent
    elif defect == "wrong_mode":
      mac["mode"] = "BF16-MAC-TK1"  # signed permission, but not the actual configured TK2
    elif defect == "downgrade":
      policy["schema"] = "cn_cu_setup_policy/v1"
      del policy["operations"]
    else:
      text = bytearray(verify_image(pkg, args["image_bytes"]))
      change = 0x13  # addi x0,x0,0
      if defect == "unopened":
        at = sites["nexus.cu.action.submit", chains[1]]
      elif defect == "missing_select":
        at = seed["pc_begin"] - 4
      elif defect == "intervene":
        at = seed["pc_begin"]
      elif defect == "changed_mt":
        at = mac["pc_begin"]
        change = struct.unpack_from("<I", text, at)[0] | (4 << 8)
      elif defect == "duplicate_row":
        at = drain["pc_begin"]
        change = struct.unpack_from("<I", text, at)[0] & ~(31 << 15)  # always drain row zero
      elif defect == "wrong_end":
        at = sites["nexus.cu.chain.end", 0]
        change = struct.unpack_from("<I", text, sites["nexus.cu.chain.end", 1])[0]
      elif defect == "wait_before_end":
        at = sites["nexus.cu.chain.end", 1]
        wait = sites["nexus.event.wait", actions[chains[1]]["event"]]
        change = struct.unpack_from("<I", text, wait)[0]
      else:
        # Keep all C drains, RVV operations, Y stores and L2 coverage. Only stop advancing
        # the C read pointer: the second chain would have no output despite full byte counts.
        assert defect == "repeat_first_stripe"
        loads = [s["pc"] for s in report["memory_spans"] if s["op"] == "lhu"]
        pointer = (struct.unpack_from("<I", text, max(loads))[0] >> 15) & 31
        # Find the actual positive addi ptr,ptr,step in the linked loop.
        at = next(
          offset
          for offset in range(max(loads) + 4, len(text), 4)
          if (word := struct.unpack_from("<I", text, offset)[0]) & 0xFFFFF
          == (pointer << 15) | (pointer << 7) | 0x13
          and 0 < word >> 20 < 2048
        )
      struct.pack_into("<I", text, at, change)
      _replace_text(pkg, args, bytes(text))
    _renew_index(pkg, args["slot_freeze"])
    verify(pkg)
    with pytest.raises(PackageError) as rejected:
      seal(pkg, **args)
    assert rejected.value.code == code, (defect, rejected.value)
    with pytest.raises(PackageError) as rejected:
      load_text(encode(pkg), **args)
    assert rejected.value.code == code, (defect, rejected.value)


def test_selector_permutation_and_a_different_aligned_mt_are_real_elf_choices(operation_packages):
  root, config = operation_packages[2]
  pkg, args = _load_args(root, config)
  entry = pkg["binding_manifest"]["kernels"][0]
  policy = entry["setup_policy"]
  text = bytearray(verify_image(pkg, args["image_bytes"]))
  selector = json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())["address"]
  policy["operations"].reverse()
  for pos in range(0, len(text), 4):
    word = struct.unpack_from("<I", text, pos)[0]
    if word & 0xFFF07FFF != (selector << 20) | (5 << 12) | 0x73:
      continue
    index = len(policy["operations"]) - 1 - ((word >> 15) & 31)
    struct.pack_into("<I", text, pos, (word & 0xFFF07FFF) | (index << 15))
    parent = struct.unpack_from("<I", text, pos + 4)[0]
    if policy["operations"][index]["step"] == "drain":
      # Replace the real row-counter initializer with lui tss, (mt4 << 27) >> 12.
      tss = (parent >> 15) & 31
      init = next(
        pc for pc in range(pos - 4, -1, -4) if struct.unpack_from("<I", text, pc)[0] == (tss << 7) | 0x13
      )
      struct.pack_into("<I", text, init, (4 << 27) | (tss << 7) | 0x37)
    else:
      struct.pack_into("<I", text, pos + 4, parent | (4 << 8))
  _replace_text(pkg, args, bytes(text))
  report = audit_cu_progress(
    bytes(text),
    entry_offset=0,
    policy=policy,
    frame_envelope=entry["frame_envelope"],
    target=args["target"],
  )
  assert {p["mt"] for p in report["matrix_parents"]} == {4}
  entry["cu_progress"]["sha256"] = hashlib.sha256(canonical(report)).hexdigest()
  _renew_index(pkg, args["slot_freeze"])
  reloaded = load_text(encode(seal(pkg, **args)), **args)
  projected = project_exec(reloaded, target=args["target"], program_epoch=7)
  rows = struct.iter_unpack("<9Q", projected.table_bytes[-len(policy["operations"]) * 9 * 8 :])
  assert [(seed, mac, drain) for _, seed, mac, drain, *_ in rows] == [(0, 0, 1), (0, 1, 0), (1, 0, 0)]


def test_late_wait_cannot_borrow_the_task_or_peer_terminal_reservation(operation_packages):
  root, config = operation_packages[2]
  package, args = _load_args(root, config)
  entry = package["binding_manifest"]["kernels"][0]
  policy = entry["setup_policy"]
  words = [word for (word,) in struct.iter_unpack("<I", verify_image(package, args["image_bytes"]))]
  sites = json.loads((root / "A/cu_progress.json").read_bytes())["helper_sites"]
  pcs = {s["csr"]: s["pc"] // 4 for s in sites if s["operand"] == 0}
  submit, wait = pcs["nexus.cu.action.submit"], pcs["nexus.event.wait"]
  suffix = [word for i, word in enumerate(words) if i not in (submit, wait)]

  # Split one actual input into eleven disjoint, dependency-free actions. Keep the
  # other input, all selected matrix operations, and the entire output path intact.
  actions, events = policy["actions"], policy["events"]
  move = actions[0]
  size = move["byte_length"]
  move["byte_length"] = 32
  indices = [0]
  for start in range(32, 321, 32):
    idx = len(actions)
    indices.append(idx)
    actions.append(
      {
        **move,
        "frame_offset": move["frame_offset"] + start,
        "l2_offset": move["l2_offset"] + start,
        "byte_length": size - start if start == 320 else 32,
        "event": idx,
      }
    )
    events.append({"after": []})
  shift = 8 * (len(indices) - 1)
  for op in policy["operations"]:
    op["pc_begin"] += shift
    op["pc_end"] += shift

  def replay(batch: int) -> dict:
    prefix: list[int] = []
    for start in range(0, len(indices), batch):
      group = indices[start : start + batch]
      prefix.extend(words[submit] | (idx << 15) for idx in group)
      prefix.extend(words[wait] | (idx << 15) for idx in group)
    return audit_cu_progress(
      struct.pack(f"<{len(prefix) + len(suffix)}I", *prefix, *suffix),
      entry_offset=0,
      policy=policy,
      frame_envelope=entry["frame_envelope"],
      target=args["target"],
    )

  # N2: six records for this Task including TASK_RET. Five may await consumption.
  assert replay(5)["event_incarnations"] == {str(i): 1 for i in range(len(actions))}
  for batch in (6, 11):
    with pytest.raises(PackageError, match="CU_TERMINAL_CAPACITY") as error:
      replay(batch)
    assert error.value.field == f"ELF.text+{5 * 4:#x}"


def test_two_banks_in_one_granted_slot_reload_and_project(operation_packages):
  pkg, args = _load_args(*operation_packages[3])
  entry = pkg["binding_manifest"]["kernels"][0]
  policy = entry["setup_policy"]
  # The N3 ELF already uses mt0 on both chains. Keep the bytes, target and
  # progress pin; change only the charged demand and logical destinations.
  policy["task_pairs"] = policy["actions"][2]["instances"] = 1
  policy["actions"][4].update(logical_slot=0, bank=1)
  _renew_index(pkg, args["slot_freeze"])
  loaded = load_text(encode(seal(pkg, **args)), **args)
  projected = project_exec(loaded, target=args["target"], program_epoch=7)
  assert projected.task_pairs == 1
  first = 8 * (7 + 3 * len(policy["bindings"]))
  actions = projected.table_bytes[first : first + 14 * 8 * len(policy["actions"])]
  assert [a[10:12] for a in struct.iter_unpack("<14Q", actions) if a[3]] == [(0, 0), (0, 1)]


def _linked_blocks(operation_packages, n):
  root, config = operation_packages[n]
  pkg, args = _load_args(root, config)
  entry = pkg["binding_manifest"]["kernels"][0]
  words = [w for (w,) in struct.iter_unpack("<I", verify_image(pkg, args["image_bytes"]))]
  proof = json.loads((root / "A/cu_progress.json").read_bytes())
  sites = {(s["csr"], s["operand"]): s["pc"] // 4 for s in proof["helper_sites"]}
  signal = sites["nexus.phase.signal", 0]
  headers = [loop["header_offset"] // 4 for loop in proof["loops"] if loop["header_offset"] > 4 * signal]
  return entry, args["target"], words, sites, signal, headers


def _replay_blocks(entry, target, words):
  # Directed word-level proofs, not new installable kernels. Overlapping PC
  # permissions are legal: the actual one-shot selector must still match.
  text = struct.pack(f"<{len(words)}I", *words)
  for op in entry["setup_policy"]["operations"]:
    op.update(pc_begin=4, pc_end=len(text))
  return audit_cu_progress(
    text,
    entry_offset=0,
    policy=entry["setup_policy"],
    frame_envelope=entry["frame_envelope"],
    target=target,
  )


def _addi(rd, rs, delta):
  return ((delta & 4095) << 20) | (rs << 15) | (rd << 7) | 0x13


def test_drain_reservation_is_per_instance_and_protects_the_whole_c(operation_packages):
  entry, target, words, sites, signal, (first, second, _) = _linked_blocks(operation_packages, 3)
  end = sites["nexus.cu.chain.end", 0]
  wait = sites["nexus.event.wait", 3]
  # Split the first CU_CLOSE countdown around the second one: issue C0 row 0,
  # all C1 rows, then C0 rows 1..15. Keep both original drain loop bodies.
  t0, t1, t3 = 5, 6, 28
  setup = words[signal + 1 : first - 2]
  loop = words[first:end]
  head = words[: first - 1] + [_addi(t3, 0, 1)] + loop
  tail = setup + [_addi(t1, t1, 32), _addi(t0, 0, 1), _addi(t3, 0, 15)] + loop
  tail += [words[end], *words[wait:]]
  split = head + words[end + 1 : wait] + tail
  result = _replay_blocks(entry, target, split)
  assert result["c_y_witness"]["matrix_drain_stores"] == 32
  # Even though C0 row 15 has not yet been written, it belongs to C0, not C1.
  overlap = head + words[end + 1 : second] + [_addi(t1, t1, -32)] + words[second:wait] + tail
  with pytest.raises(PackageError, match="CU_CHAIN_NOT_CLOSED"):
    _replay_blocks(entry, target, overlap)
  policy = entry["setup_policy"]
  policy["task_pairs"] = policy["actions"][2]["instances"] = 1
  policy["actions"][4].update(logical_slot=0, bank=1)
  with pytest.raises(PackageError, match="CU_DRAIN_BUSY"):
    _replay_blocks(entry, target, split)
  # Starting C1 after C0's final VTMV is legal even before C0's END and WAIT.
  ordered = words[:end] + words[end + 1 : wait] + [words[end], *words[wait:]]
  assert _replay_blocks(entry, target, ordered)["c_y_witness"] == result["c_y_witness"]


def _rolling_blocks(operation_packages, *, dual):
  entry, target, src, sites, signal, (drain, relu) = _linked_blocks(operation_packages, 2)
  phase, opening, egress = (sites["nexus.cu.action.submit", i] for i in (2, 3, 4))
  end = sites["nexus.cu.chain.end", 0]
  wait = sites["nexus.event.wait", 3]
  selects = {src[sites["nexus.cu.chain.select", i]] for i in range(3)}
  policy = entry["setup_policy"]
  # Use the same full K loop, drain and ReLU three times. Y grows from one
  # to three blocks; C0 aliases the last Y block, C1/C2 reuse adjacent scratch.
  y, c = entry["frame_envelope"]["regions"][2:4]
  y["size_bytes"] = policy["actions"][4]["byte_length"] = policy["bindings"][2]["byte_length"] = 1536
  c["offset"] += 512
  # The input WAITs precede every phase. Do not depend on a nonexistent second
  # input or (with both banks) a second grant to publish the next incarnation.
  policy["events"][2]["after"] = []
  if dual:
    policy["events"][3]["after"] = []
    policy["actions"].append({**policy["actions"][3], "event": 5, "bank": 1})
    policy["events"].append({"after": [2]})
    policy["operations"] += [{**op, "chain": 1} for op in policy["operations"]]
  t0, t1 = 5, 6
  words = src[:phase]
  for block in range(3):
    bank = int(dual and block == 1)
    if not dual or block == 0:
      words.extend(src[phase : opening + 1])
    adjust = 3 * bank << 15
    words.extend(w + adjust if w in selects else w for w in src[opening + 1 : signal])
    if dual and block < 2:  # open the successor while the previous chain is still issuing
      words.append(src[opening] + ((2 if block == 0 else 0) << 15))
    bias = 512 if block else 0
    words.extend(src[signal + 1 : drain])
    words.append(_addi(t1, t1, bias))
    words.extend(w + adjust if w in selects else w for w in src[drain:end])
    words.extend((src[end] + (bank << 15), src[wait] + (2 * bank << 15)))
    words.extend(src[wait + 1 : relu])
    words.extend((_addi(t0, t0, bias), _addi(t1, t1, 512 * block)))
    words.extend(src[relu:egress])
  words.extend((src[signal], *src[egress:]))
  return entry, target, words, src[opening], src[end], src[wait]


@pytest.mark.parametrize("dual", [False, True])
def test_three_outputs_one_paid_pair_single_and_double_bank(operation_packages, dual):
  entry, target, words, *_ = _rolling_blocks(operation_packages, dual=dual)
  result = _replay_blocks(entry, target, words)
  assert result["event_incarnations"] == (
    {"0": 1, "1": 1, "2": 1, "3": 2, "4": 1, "5": 1} if dual else {"0": 1, "1": 1, "2": 3, "3": 3, "4": 1}
  )
  assert result["c_y_witness"] == {"matrix_drain_stores": 48, "final_output_stores": 96}
  assert result["settled_l2_outputs"] == {"Y": [[0, 1536]]}


def test_rolling_slot_cannot_reopen_or_borrow_the_previous_incarnation(operation_packages):
  entry, target, words, opening, end, wait = _rolling_blocks(operation_packages, dual=True)
  late = words.copy()
  peer = opening + (2 << 15)
  late.remove(peer)
  late.insert(late.index(end) + 1, peer)
  with pytest.raises(PackageError, match="CU_CHAIN_ORDER"):
    _replay_blocks(entry, target, late)
  early = words.copy()
  early.pop(early.index(opening, early.index(wait)))
  early.insert(early.index(wait), opening)
  with pytest.raises(PackageError, match="CU_DUPLICATE_SUBMIT"):
    _replay_blocks(entry, target, early)
  corrupt = words.copy()
  corrupt.insert(corrupt.index(wait), 0xFE032E23)  # sw zero,-4(t1) after END, before WAIT
  with pytest.raises(PackageError, match="CU_CHAIN_NOT_CLOSED"):
    _replay_blocks(entry, target, corrupt)
  stale = words.copy()
  last_wait = stale.index(wait, stale.index(wait) + 1)
  stale[stale.index(_addi(5, 5, 512), last_wait)] = 0x13
  # The last ReLU now reads C0, not C2. Byte counts and chain ordinal still match.
  with pytest.raises(PackageError, match="CU_CHAIN_OUTPUT_INCOMPLETE"):
    _replay_blocks(entry, target, stale)
  entry["setup_policy"]["events"][3]["after"] = [2]
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    _replay_blocks(entry, target, words)


def test_new_chain_ordinal_cannot_take_an_ended_bank_before_wait(operation_packages):
  entry, target, words, opening, end, wait = _rolling_blocks(operation_packages, dual=True)
  policy = entry["setup_policy"]
  # Give C2 its own action and event so the event-slot duplicate check cannot
  # mask premature reuse of physical bank 0. C1 remains open on bank 1.
  policy["actions"].append({**policy["actions"][3], "event": 6})
  policy["events"].append({"after": [2]})
  policy["operations"].extend({**op, "chain": 2} for op in policy["operations"][:3])
  start = words.index(opening, words.index(wait))
  words[start] = opening + (3 << 15)
  words[words.index(end, start)] = end + (2 << 15)
  words[words.index(wait, start)] = wait + (3 << 15)
  selector = json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())["address"]
  for pos in range(start, len(words)):
    word = words[pos]
    if word & 0xFFF07FFF == (selector << 20) | (5 << 12) | 0x73 and (word >> 15) & 31 < 3:
      words[pos] += 6 << 15
  assert _replay_blocks(entry, target, words)["event_incarnations"]["6"] == 1
  words.insert(words.index(wait), words.pop(start))
  with pytest.raises(PackageError, match="CU_OPERATION_BANK_BUSY"):
    _replay_blocks(entry, target, words)


@pytest.fixture(scope="module")
def pipeline_package(tmp_path_factory):
  root = tmp_path_factory.mktemp("cu-stream") / "pipeline"
  config = H / "configs/cu_c2_n3.yaml"
  result = build("cu_pipeline3", config, root)
  assert result.returncode == 0, result.stdout + result.stderr
  return root, config


def test_stream_three_chains_reuse_halves_and_group_under_one_grant(pipeline_package):
  root, config = pipeline_package
  target = yaml.safe_load(config.read_bytes())
  for slot, package in release(root, config).packages.items():
    assert project_exec(package, target=target, program_epoch=9).task_pairs == 1
    policy = package.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"]
    assert operand_stream(policy)
    moves = [[policy["actions"][i] for i in pair] for pair in operand_moves(policy)]
    for side in (0, 1):
      a, b, c = (pair[side] for pair in moves)
      assert a["binding"] == b["binding"] == c["binding"] == side
      assert [m["l2_offset"] for m in (a, b, c)] == [0, 1024, 2048]
      assert a["frame_offset"] == c["frame_offset"] == b["frame_offset"] - 1024
    proof = json.loads((root / slot / "cu_progress.json").read_bytes())
    assert proof["effective_forms"]["vle16.v"] == 3 * 2 * 32
    assert proof["settled_l2_outputs"] == {"Y": [[0, 1536]]}
    for block, tail in enumerate((16, 12, 8)):
      pairs = []
      for parent in proof["matrix_parents"]:
        operation = policy["operations"][parent["operation"]]
        if operation["step"] == "mac" and operation["chain"] == block:
          assert operation["operand_group"] == block % 2
          pairs.extend([parent["tn"]] * parent["count"])
      assert sorted(pairs) == [tail] + [16] * 15


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("implicit", "CU_OPERAND_PROFILE"),
    ("shared", "CU_OPERAND_PROFILE"),
    ("same_binding", "CU_OPERAND_PROFILE"),
    ("dynamic", "CU_OPERAND_MOVE"),
    ("short", "CU_OPERAND_MOVE"),
    ("mixed_group", "CU_OPERAND_GROUP"),
    ("busy_group", "CU_OPERAND_GROUP_BUSY"),
    ("busy_bank", "CU_OPERATION_BANK_BUSY"),
    ("swapped_sides", "CU_OPERAND_SOURCE"),
    ("duplicate_read", "CU_OPERAND_ROW"),
    ("early_refill", "CU_OPERAND_REFILL"),
    ("third_half", "CU_OPERAND_CAPACITY"),
  ],
)
def test_stream_rehashed_loader_refuses_bad_lifetimes_and_sources(pipeline_package, defect, code):
  root, config = pipeline_package
  pkg, args = _load_args(root, config)
  policy = pkg["binding_manifest"]["kernels"][0]["setup_policy"]
  actions, events = policy["actions"], policy["events"]
  chains = [a for a in actions if a["kind"] == "chain"]
  (a0, b0), (a1, _), (a2, _) = operand_moves(policy)
  macs = [op for op in policy["operations"] if op["step"] == "mac"]
  deps = events[chains[1]["event"]]["after"]
  if defect == "implicit":
    deps.remove(actions[a1]["event"])
  elif defect == "shared":
    deps[deps.index(actions[a1]["event"])] = actions[a0]["event"]
  elif defect == "same_binding":
    actions[b0].update(binding=actions[a0]["binding"], frame_offset=actions[a0]["frame_offset"])
  elif defect == "dynamic":
    actions[a0]["carrier"] = "dynamic_range"
  elif defect == "short":
    actions[a0]["byte_length"] -= 32
  elif defect == "mixed_group":
    policy["operations"].append({**macs[0], "operand_group": 1 - macs[0]["operand_group"]})
  elif defect == "busy_group":
    # C2 preloads while C1 still needs its group, even though C2 has no AM yet.
    for op in macs:
      if op["chain"] == 2:
        op["operand_group"] = 1
  elif defect == "busy_bank":
    chains[1]["bank"] = chains[0]["bank"]
  else:
    proof = json.loads((root / "A/cu_progress.json").read_bytes())
    submits = {
      s["operand"]: s["pc"] // 4 for s in proof["helper_sites"] if s["csr"] == "nexus.cu.action.submit"
    }
    words = [w for (w,) in struct.iter_unpack("<I", verify_image(pkg, args["image_bytes"]))]
    if defect == "swapped_sides":
      i = next(op["pc_begin"] // 4 for op in macs if op["chain"] == 0)
      diff = ((words[i] >> 15) ^ (words[i] >> 20)) & 31
      words[i] ^= (diff << 15) | (diff << 20)
    elif defect == "duplicate_read":
      i = next(s["pc"] // 4 for s in proof["memory_spans"] if s["op"] == "vle16.v")
      words[i + 1] = words[i]
    elif defect == "early_refill":
      # The valid ELF submits A2 immediately *after* the last A0 read but before MAC15.
      i = submits[a2]
      assert decode_form(words[i - 1]) == "vle16.v"
      words[i - 1], words[i] = words[i], words[i - 1]
    else:
      assert defect == "third_half"
      # A disjoint Frame range is not sufficient: with both A records occupied,
      # even an independent third MOVE blocks the reads which could release them.
      actions[a2]["frame_offset"] = actions[a0]["frame_offset"] + 2048
      words[submits[a1] + 1] = words[submits[a2]]
    _replace_text(pkg, args, struct.pack(f"<{len(words)}I", *words))
  _renew_index(pkg, args["slot_freeze"])
  verify(pkg)
  with pytest.raises(PackageError, match=code):
    seal(pkg, **args)
  with pytest.raises(PackageError, match=code):
    load_text(encode(pkg), **args)


def test_stream_single_group_uses_consecutive_k_pairs_not_just_valid_registers(operation_packages):
  root, config = operation_packages[2]
  pkg, args = _load_args(root, config)
  policy = pkg["binding_manifest"]["kernels"][0]["setup_policy"]
  # Give the single-chain program explicit inputs. The transitive WAIT graph
  # and linked instructions are unchanged. Dependency order is not side order.
  policy["events"][3]["after"] = [1, 2, 0]
  _renew_index(pkg, args["slot_freeze"])
  loaded = load_text(encode(seal(pkg, **args)), **args)
  assert project_exec(loaded, target=args["target"], program_epoch=7).task_pairs == 1
  proof = json.loads((root / "A/cu_progress.json").read_bytes())
  macs = sorted(
    row["pc"] for row in proof["matrix_parents"] if policy["operations"][row["operation"]]["step"] == "mac"
  )
  # Both final register sets are still live. Reusing K28/29 for K30/31
  # leaves every VLE, all 16 MACs and every byte count intact.
  text = bytearray(loaded.text)
  text[macs[-1] : macs[-1] + 4] = text[macs[-2] : macs[-2] + 4]
  _replace_text(pkg, args, bytes(text))
  _renew_index(pkg, args["slot_freeze"])
  verify(pkg)
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    load_text(encode(pkg), **args)


def test_stream_distinguishes_equal_group_and_k_on_two_slots(operation_packages):
  entry, target, words, sites, _, _ = _linked_blocks(operation_packages, 3)
  policy = entry["setup_policy"]
  actions = policy["actions"]
  # Split the two 2048-byte inputs into four independent 1024-byte MOVEs.
  # Number the new events in reverse order relative to their action indices.
  submit, wait = (words[sites[name, 0]] for name in ("nexus.cu.action.submit", "nexus.event.wait"))
  for side in range(2):
    a = actions[side]
    a["byte_length"] = 1024
    actions.append({**a, "event": 7 - side, "l2_offset": 1024, "frame_offset": a["frame_offset"] + 1024})
    policy["events"].append({"after": []})
  policy["events"][3]["after"] = [2, 0, 1]
  policy["events"][4]["after"] = [2, 6, 7]
  assert operand_moves(policy) == ((0, 1), (6, 7))
  phase = sites["nexus.cu.action.submit", 2]
  words[phase:phase] = [submit | (i << 15) for i in (6, 7)] + [wait | (i << 15) for i in (7, 6)]
  proof = _replay_blocks(entry, target, words)
  assert proof["settled_l2_outputs"] == {"Y": [[0, 1024]]}
  # At C0 MAC0 both chains have preloaded K0/1 in disjoint registers.
  # Selecting C1's values must fail even with identical K, side and group.
  parents = [row["pc"] // 4 for row in proof["matrix_parents"] if row["operation"] in (2, 3)]
  first, second = sorted(parents)[:2]
  words[first] = words[second]
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    _replay_blocks(entry, target, words)


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("unsettled_peer", "CU_OPERAND_WAIT"),
    ("repeated_submit", "CU_OPERAND_REUSE"),
    ("partial_vle", "CU_OPERAND_LOAD"),
    ("short", "CU_OPERAND_COUNT"),
    ("extra", "CU_OPERAND_COUNT"),
  ],
)
def test_stream_needs_both_waits_full_rows_and_exact_final_consumer(operation_packages, defect, code):
  entry, target, words, sites, signal, _ = _linked_blocks(operation_packages, 2)
  entry["setup_policy"]["events"][3]["after"] = [1, 2, 0]
  if defect == "unsettled_peer":
    # A has completed, but B's terminal has not been consumed when the first A load arrives.
    del words[sites["nexus.event.wait", 1]]
  elif defect == "repeated_submit":
    words.insert(sites["nexus.cu.action.submit", 2], words[sites["nexus.cu.action.submit", 0]])
  elif defect == "partial_vle":
    # Use the linked e16,m2 configuration, with AVL 8 instead of 16.
    clear = words[sites["nexus.cu.action.submit", 3] + 1]
    first = next(i for i, word in enumerate(words) if decode_form(word) == "vle16.v")
    words.insert(first, clear | (8 << 15))
  elif defect == "short":
    del words[signal - 2 : signal]
  else:
    assert defect == "extra"
    words[signal:signal] = words[signal - 2 : signal]
  with pytest.raises(PackageError, match=code):
    _replay_blocks(entry, target, words)


def test_legacy_direct_move_edge_does_not_require_stream_execution(packages):
  pkg, args = _load_args(packages["cu_fuse_matmul_relu"])
  policy = pkg["binding_manifest"]["kernels"][0]["setup_policy"]
  # A0 already precedes the phase. Adding the same producer to the chain's
  # dependencies changes neither the transitive WAIT proof nor the N1 ABI.
  policy["events"][3]["after"].append(0)
  _renew_index(pkg, args["slot_freeze"])
  loaded = load_text(encode(seal(pkg, **args)), **args)
  kernel = loaded.to_dict()["binding_manifest"]["kernels"][0]
  assert not operand_stream(kernel["setup_policy"])
  assert project_exec_n1(loaded, target=args["target"], program_epoch=7).table_version == 1
  check_bindings(yaml.safe_load((H / "verification/scenarios/cu_fuse_onetile.yaml").read_bytes()), kernel)


@pytest.fixture(scope="module")
def r5_packages(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:
  root = tmp_path_factory.mktemp("cu-r5")
  result = {}
  for name in (*NAMES, "cu_pair_task"):
    target = H / "configs/cu_c2_n2.yaml" if name == "cu_pair_task" else CU
    proc = build(name + "_v3", target, root / name)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result[name] = root / name, target
  return result


@pytest.mark.parametrize("name", [*NAMES, "cu_pair_task"])
def test_r5_both_linked_slots_need_distinct_progress_and_verified_target(r5_packages, name):
  root, config = r5_packages[name]
  target = yaml.safe_load(config.read_bytes())
  loaded = release(root, config)
  proofs = {}
  for slot in ("A", "B"):
    pkg = loaded.packages[slot]
    manifest = pkg.to_dict()
    (kernel,) = manifest["binding_manifest"]["kernels"]
    policy, link = kernel["setup_policy"], kernel["linked_slot"]
    proof = json.loads((root / slot / "cu_progress.json").read_bytes())
    assert proof["interface_seal_sha256"] == R5_SEAL_SHA256
    assert proof["linked_slot"] == link and link["slot"] == slot
    assert proof["text_sha256"] == hashlib.sha256(pkg.text).hexdigest()
    assert proof["control_plane"] == manifest["control_plane"]
    assert proof["program_version"] == kernel["kernel_version"]
    assert proof["policy_sha256"] == hashlib.sha256(canonical(policy)).hexdigest()
    assert proof["stack_low"] == proof["stack_top"] == manifest["resource_manifest"]["stack_bytes"] == 0
    assert policy["schema"] == R5_SCHEMA
    assert proof["settled_l2_outputs"] == {"Y": [[0, 32 if name == "cu_affine_frame" else 512]]}
    counts: dict[str, int] = {}
    for idx, row in enumerate(policy["operations"]):
      parents = [p for p in proof["matrix_parents"] if p["operation"] == idx]
      counts[row["step"]] = sum(p["count"] for p in parents)
      assert row["pc_begin"] == min(p["pc"] for p in parents)
      assert row["pc_end"] == max(p["pc"] for p in parents) + 4
    assert counts == ({} if name == "cu_affine_frame" else {"seed": 1, "mac": 16, "drain": 16})
    high = cu_staging_commit(pkg, target=target, program_epoch=(1 << 64) - 1)
    assert high.identity.program_epoch == (1 << 64) - 1
    staged = cu_staging_commit(pkg, target=target, program_epoch=17)
    assert isinstance(staged, R5Commit)
    assert staged.identity.entry_pc == staged.identity.text_base == link["entry"]
    assert staged.progress_sha256 == hashlib.sha256(canonical(proof)).digest()
    assert staged.expected_table_sha256 == hashlib.sha256(staged.table).digest()
    proofs[slot] = staged
  assert proofs["A"].identity.text_base != proofs["B"].identity.text_base
  assert proofs["A"].identity.text_sha256 == proofs["B"].identity.text_sha256
  assert proofs["A"].progress_sha256 != proofs["B"].progress_sha256
  assert proofs["A"].identity.package_hash != proofs["B"].identity.package_hash


@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("sibling", "CU_PROGRESS_MISMATCH"),
    ("version", "CU_PROGRESS_MISMATCH"),
    ("elf_entry", "ENTRY_MISMATCH"),
    ("offset_entry", "CU_ENTRY"),
    ("stack", "CU_FRAME_RESOURCE"),
    ("scratch", "CU_FRAME_RESOURCE"),
    ("bank_charge", "CU_FRAME_RESOURCE"),
    ("control", "CU_MOVE_UNBOUND"),
    ("placement", "CU_VIEW_RANGE"),
    ("selected_mode", "CU_SELECT_MODE"),
    ("parent_window", "CU_OPERATION_PC"),
    ("k_extent", "CU_CHAIN_K_COUNT"),
    ("view_pc", "CU_VIEW_ACCESS"),
    ("unknown_rule", "UNKNOWN_FIELD"),
    ("mixed_version", "CU_POLICY_VERSION"),
    ("raw_stack_pointer", "CU_STACK_UNKNOWN"),
    ("early_wait", "CU_WAIT_BEFORE_PRODUCER"),
  ],
)
def test_r5_rehashed_elf_and_sidecars_do_not_establish_execution_facts(r5_packages, defect, code):
  root, config = r5_packages["cu_pair_task"]
  package, args = _load_args(root, config)
  (kernel,) = package["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  rm = package["resource_manifest"]
  if defect == "sibling":
    sibling = json.loads((root / "B/package.json").read_bytes())
    kernel["cu_progress"] = sibling["binding_manifest"]["kernels"][0]["cu_progress"]
  elif defect == "version":
    kernel["kernel_version"] += 1
    args["slot_freeze"]["packages"]["A"]["version"] = kernel["kernel_version"]
    args["slot_freeze"]["kernel_version"] = kernel["kernel_version"]
    kernel["linked_slot"]["freeze_sha256"] = freeze_digest(args["slot_freeze"])
  elif defect == "bank_charge":
    args["slot_freeze"]["bank_capacity"]["worst_case_bytes_on_one_bank"] -= 1
    kernel["linked_slot"]["freeze_sha256"] = freeze_digest(args["slot_freeze"])
  elif defect in ("elf_entry", "offset_entry"):
    image = bytearray(args["image_bytes"])
    entry = package["image"]["entry"] + 4
    struct.pack_into("<I", image, 24, entry)
    args["image_bytes"] = bytes(image)
    if defect == "offset_entry":
      # Even unanimous ELF and index claims cannot skip the first instruction.
      package["image"]["entry"] = kernel["linked_slot"]["entry"] = entry
      next(row for row in args["slot_freeze"]["slots"] if row["name"] == "A")["entry"] = entry
    _repin_image(package, args)
  elif defect == "stack":
    rm["stack_bytes"] += 16
    rm["scratch_bytes"] -= 16
  elif defect == "scratch":
    rm["scratch_bytes"] -= 16
  elif defect == "control":
    policy["bindings"][0]["name"], policy["bindings"][1]["name"] = "B", "A"
  elif defect == "placement":
    policy["views"][-1]["byte_length"] += 2
    # A forged report can match every digest and still grant data in a
    # reservation gap. Only the control plane knows the real allocation.
    report = json.loads((root / "A/cu_progress.json").read_bytes())
    report["policy_sha256"] = hashlib.sha256(canonical(policy)).hexdigest()
    kernel["cu_progress"]["sha256"] = hashlib.sha256(canonical(report)).hexdigest()
  elif defect == "selected_mode":
    policy["operations"][1]["mode"] = "BF16-MAC-TK1"
  elif defect == "parent_window":
    policy["operations"][1]["pc_begin"] -= 4
  elif defect == "k_extent":
    policy["chains"][0]["k"] += 2
  elif defect == "view_pc":
    policy["views"][0]["pc_begin"] = 4
  elif defect == "unknown_rule":
    policy["chains"][0]["physical_instance"] = 0
  elif defect == "mixed_version":
    policy["schema"] = "cn_cu_setup_policy/v4"
  else:
    text = bytearray(verify_image(package, args["image_bytes"]))
    if defect == "raw_stack_pointer":
      # Replace the first instruction with addi sp,x0,0: no Frame-relative proof.
      text[:4] = struct.pack("<I", (2 << 7) | 0x13)
    else:
      proof = json.loads((root / "A/cu_progress.json").read_bytes())
      wait = next(site["pc"] for site in proof["helper_sites"] if site["csr"] == "nexus.event.wait")
      text[:4], text[wait : wait + 4] = text[wait : wait + 4], text[:4]
    _replace_text(package, args, bytes(text))
  _renew_index(package, args["slot_freeze"])
  if defect not in {"unknown_rule", "mixed_version"}:
    verify(package)
  with pytest.raises(PackageError, match=code):
    load_text(encode(package), **args)
  with pytest.raises(PackageError, match=code):
    seal(package, **args)


def test_r5_stack_is_measured_from_the_linked_program_and_excludes_views(tmp_path, private_cu_library):
  builder, source = private_cu_library
  mlir = source / "cu_affine_frame.mlir"
  mlir.write_text(
    mlir.read_text()
    .replace("= 3072", "= 4096")
    .replace(
      "    %ex =",
      '    %stack = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>\n    %ex =',
    )
  )
  asm = source / "cu_affine_frame.S"
  asm.write_text(
    asm.read_text().replace(
      "  CN_TASK_RET",
      "  li t0,3104\n  add sp,a0,t0\n  addi sp,sp,-16\n  sw zero,0(sp)\n  addi sp,sp,16\n  CN_TASK_RET",
    )
  )
  binding = yaml.safe_load((H / "kernels/bindings/cu_affine_frame_v3.yaml").read_bytes())
  target = yaml.safe_load(CU.read_bytes())
  root = tmp_path / "stack"
  builder.build(binding, target, root)
  for pkg in release(root).packages.values():
    staged = cu_staging_commit(pkg, target=target, program_epoch=1)
    assert isinstance(staged, R5Commit)
    assert (staged.stack_low, staged.stack_top) == (3088, 3104)
    assert pkg.view["resource_manifest"]["stack_bytes"] == 16
    assert pkg.view["resource_manifest"]["scratch_bytes"] == 96 + 32 - 16
  binding["manifest_kernel"]["setup_policy"]["views"].append(
    {"offset": 3088, "byte_length": 16, "readable": True, "writable": False}
  )
  with pytest.raises(builder.BuildError) as error:
    builder.build(binding, target, tmp_path / "rejected")
  assert error.value.code == "CU_STACK_OVERLAP"
  assert not (tmp_path / "rejected").exists()


@pytest.fixture(scope="module")
def r5_at03_packages(
  tmp_path_factory: pytest.TempPathFactory,
  r5_packages: dict[str, tuple[Path, Path]],
) -> dict[str, tuple[Path, Path]]:
  root = tmp_path_factory.mktemp("cu-r5-at03")
  result = {"cu_fuse_matmul_relu": r5_packages["cu_fuse_matmul_relu"]}
  for name, target in (
    ("cu_fuse_inplace", CU),
    ("cu_matmul_pure", H / "configs/cu_c2_n3.yaml"),
  ):
    proc = build(name + "_v3", target, root / name)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result[name] = root / name, target
  return result


@pytest.mark.parametrize(
  ("name", "slot", "defect", "code", "detail"),
  [
    ("cu_fuse_matmul_relu", "B", "skip_relu", "CU_OUTPUT_ORDER", "wrong value, constant or lane"),
    ("cu_fuse_inplace", "B", "substitute_relu", "CU_OUTPUT_ORDER", "wrong value, constant or lane"),
    (
      "cu_fuse_inplace",
      "A",
      "bypass_bf16_round_fp32_op",
      "CU_DATA_PROVENANCE",
      "direct matrix FP32 arithmetic",
    ),
    ("cu_fuse_matmul_relu", "B", "bypass_bf16_round_policy", "CU_OUTPUT_CHAIN_ACC", "narrow_rne"),
    ("cu_matmul_pure", "B", "bypass_bf16_round_pure", "CU_VECTOR_SOURCE", "unproven v"),
    ("cu_fuse_inplace", "B", "early_publish", "CU_PHASE_ORDER", "phase precedes a required terminal"),
    ("cu_matmul_pure", "B", "early_publish", "CU_PHASE_ORDER", "phase precedes a required terminal"),
    ("cu_matmul_pure", "B", "out_of_binding_l2", "CU_RANGE", "interval outside declared extent"),
    ("cu_fuse_matmul_relu", "A", "out_of_binding_frame", "CU_MOVE_RANGE", "outside the matched compiled"),
    ("cu_fuse_inplace", "B", "out_of_frame_store", "CU_FRAME_RANGE", "not inside one Frame region"),
    ("cu_matmul_pure", "A", "out_of_frame_drain", "CU_FRAME_RANGE", ""),
  ],
)
def test_r5_at03_rehashed_corrupt_releases_refused_by_loader(
  r5_at03_packages: dict[str, tuple[Path, Path]],
  name: str,
  slot: str,
  defect: str,
  code: str,
  detail: str,
) -> None:
  root, config = r5_at03_packages[name]
  package, args = _load_args(root, config, slot)
  (kernel,) = package["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  proof = json.loads((root / slot / "cu_progress.json").read_bytes())
  sites = {(s["csr"], s["operand"]): s["pc"] for s in proof["helper_sites"]}
  out_idx, out_move = next(
    (i, row) for i, row in enumerate(policy["actions"]) if row.get("direction") == "frame_to_l2"
  )
  if defect == "bypass_bf16_round_policy":
    fmax_args = policy["outputs"][0]["value"]["in"][0]["in"]
    assert fmax_args[0]["op"] == "widen_bf16_fp32"
    fmax_args[0] = fmax_args[0]["in"][0]["in"][0]
    assert fmax_args[0]["op"] == "chain_acc"
    expected_field = "outputs[0].value.in[0].in[0]"
  elif defect == "out_of_binding_l2":
    out_move["l2_offset"] += 2
    expected_field = f"actions[{out_idx}].l2_offset"
  elif defect == "out_of_binding_frame":
    in_moves = [row for row in policy["actions"] if row.get("direction") == "l2_to_frame"]
    assert in_moves[0]["frame_offset"] != in_moves[1]["frame_offset"]
    in_moves[0]["frame_offset"] = in_moves[1]["frame_offset"]
    expected_field = "$.setup_policy.actions"
  else:
    raw = bytes(verify_image(package, args["image_bytes"]))
    words = [w for (w,) in struct.iter_unpack("<I", raw)]
    if defect in ("skip_relu", "substitute_relu"):
      vmax = next(i for i, w in enumerate(words) if decode_form(w) == "vfmax.vv")
      if defect == "skip_relu":
        words[vmax] = _addi(0, 0, 0)
      else:
        words[vmax] &= (1 << 26) - 1
        assert decode_form(words[vmax]) == "vfadd.vv"
      expected_field = f"ELF.text+{sites['nexus.cu.action.submit', out_idx]:#x}"
    elif defect == "bypass_bf16_round_fp32_op":
      drain = policy["operations"][-1]["pc_begin"] // 4
      vd = (words[drain] >> 7) & 31
      assert _form(words[drain + 1]) == "vsetivli"
      vmax = next(w for w in words if decode_form(w) == "vfmax.vv")
      registers = (31 << 20) | (31 << 15) | (31 << 7)
      words[drain + 1] = (vmax & ~registers) | (vd << 20) | (vd << 15) | (vd << 7)
      assert decode_form(words[drain + 1]) == "vfmax.vv"
      expected_field = f"ELF.text+{(drain + 1) * 4:#x}"
    elif defect == "bypass_bf16_round_pure":
      narrow = next(i for i, w in enumerate(words) if decode_form(w) == "vfncvtbf16.f.f.w")
      store = next(i for i in range(narrow + 1, len(words)) if decode_form(words[i]) == "vse16.v")
      src_vd = (words[narrow] >> 20) & 31
      words[narrow] = _addi(0, 0, 0)
      words[store] = (words[store] & ~(31 << 7)) | (src_vd << 7)
      assert decode_form(words[store]) == "vse16.v"
      expected_field = f"ELF.text+{store * 4:#x}"
    elif defect == "early_publish":
      ack = sites["nexus.event.wait", out_move["event"]] // 4
      ready = sites["nexus.phase.signal", 1] // 4
      assert ack < ready
      words[ack], words[ready] = words[ready], words[ack]
      expected_field = f"ELF.text+{ack * 4:#x}"
    elif defect == "out_of_frame_store":
      zero_sw = max(i for i, w in enumerate(words) if decode_form(w) == "sw" and ((w >> 20) & 31) == 0)
      zero_span = next(s for s in proof["memory_spans"] if s["pc"] == zero_sw * 4)
      zero_base = next(
        r["offset"] for r in kernel["frame_envelope"]["regions"] if r["name"] == zero_span["region"]
      )
      delta = policy["frame_bytes"] - zero_base
      assert 0 < delta < 2048 and delta % 4 == 0
      rs1 = (words[zero_sw] >> 15) & 31
      words[zero_sw] = ((delta >> 5) << 25) | (rs1 << 15) | (2 << 12) | ((delta & 31) << 7) | 0x23
      assert decode_form(words[zero_sw]) == "sw"
      expected_field = f"ELF.text+{zero_sw * 4:#x}"
    else:
      assert defect == "out_of_frame_drain"
      store = next(i for i, w in enumerate(words) if decode_form(w) == "vse16.v")
      ptr = (words[store] >> 15) & 31
      assert words[store + 1] == _addi(ptr, ptr, 32)
      words[store + 1] = _addi(ptr, ptr, 512)
      expected_field = f"ELF.text+{store * 4:#x}"
    _replace_text(package, args, struct.pack(f"<{len(words)}I", *words))
  _renew_index(package, args["slot_freeze"])
  if defect in {"bypass_bf16_round_policy", "out_of_binding_l2"}:
    with pytest.raises(PackageError) as verified:
      verify(package)
    assert verified.value.code == code, (name, slot, defect, verified.value)
  else:
    verify(package)
  with pytest.raises(PackageError) as rejected:
    load_text(encode(package), **args)
  load_error = rejected.value
  with pytest.raises(PackageError) as rejected:
    seal(package, **args)
  for err in (load_error, rejected.value):
    assert err.code == code, (name, slot, defect, err)
    assert err.field == expected_field, (name, slot, defect, err)
    if detail:
      assert detail in err.detail, (name, slot, defect, err)


def _unpack_v3_table(table_bytes: bytes) -> tuple[tuple[int, ...], list[tuple[int, ...]]]:
  header = HEADER_V3.unpack_from(table_bytes)
  _, _, _, _, n_bindings, n_actions, n_ops, n_views, n_chains = header
  chains_offset = (
    HEADER_V3.size
    + n_bindings * BINDING.size
    + n_actions * ACTION.size
    + n_ops * OPERATION_V3.size
    + n_views * VIEW_V3.size
  )
  assert len(table_bytes) == chains_offset + n_chains * CHAIN_V3.size
  chains = [CHAIN_V3.unpack_from(table_bytes, chains_offset + i * CHAIN_V3.size) for i in range(n_chains)]
  return header, chains


def _rebind_r5_progress(package: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
  (kernel,) = package["binding_manifest"]["kernels"]
  text = bytes(verify_image(package, args["image_bytes"]))
  entry_offset = package["image"]["entry"] - package["image"]["link_layout"]["text_base"]
  report = audit_cu_progress(
    text,
    entry_offset=entry_offset,
    policy=kernel["setup_policy"],
    frame_envelope=kernel["frame_envelope"],
    target=args["target"],
  )
  bound = bind_progress(
    report,
    policy=kernel["setup_policy"],
    link=kernel["linked_slot"],
    control=package["control_plane"],
    kernel_version=kernel["kernel_version"],
    frame=kernel["frame_envelope"],
  )
  kernel["cu_progress"] = {"version": bound["version"], "sha256": report_digest(bound)}
  _renew_index(package, args["slot_freeze"])
  return bound


@pytest.fixture(scope="module")
def r5_preload_packages(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, Path]]:
  root = tmp_path_factory.mktemp("cu-r5-preload")
  config = H / "configs/cu_c2_n3.yaml"
  result: dict[str, tuple[Path, Path]] = {}
  for name in ("cu_dense_k256_pair_n3_v3", "cu_preload_tail_n3_v3"):
    proc = build(name, config, root / name)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result[name] = root / name, config
  return result


def test_r5_preload_shared_a_short_tail_and_group_rotation(
  r5_preload_packages: dict[str, tuple[Path, Path]],
) -> None:
  # Shared read-only A across two chains, 8 rotating slices each, no per-slice table rows.
  dense_root, config = r5_preload_packages["cu_dense_k256_pair_n3_v3"]
  target = yaml.safe_load(config.read_bytes())
  dense_loaded = release(dense_root, config)
  dense_projected = {}
  for slot in ("A", "B"):
    pkg = dense_loaded.packages[slot]
    (kernel,) = pkg.to_dict()["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    views = policy["views"]
    c0, c1 = policy["chains"]
    assert policy["schema"] == R5_SCHEMA
    assert operand_stream(policy)
    assert (c0["source"], c1["source"]) == ("preload", "preload")
    a_binding = next(i for i, row in enumerate(policy["bindings"]) if row["name"] == "A")
    in_moves = [
      (i, row) for i, row in enumerate(policy["actions"]) if row.get("direction") == "l2_to_frame"
    ]
    a_move_actions = [i for i, row in in_moves if row["binding"] == a_binding]
    assert len(in_moves) == 2 and len(a_move_actions) == 1
    b0_start = views[c0["b_view"]]["offset"] + c0["b_offset"]
    b1_start = views[c1["b_view"]]["offset"] + c1["b_offset"]
    assert b1_start - b0_start == c0["k"] * c0["b_stride"]
    assert c0["load_a_end"] <= c1["load_a_begin"] or c1["load_a_end"] <= c0["load_a_begin"]
    proof = json.loads((dense_root / slot / "cu_progress.json").read_bytes())
    a_submits = [sub for sub in proof["submissions"] if sub["action"] in a_move_actions]
    assert len(a_submits) == 1
    a_lo = a_submits[0]["frame_offset"]
    a_hi = a_lo + a_submits[0]["length"]
    assert a_submits[0]["length"] == c0["k"] * c0["a_stride"]
    for chain in (c0, c1):
      assert views[chain["a_view"]]["offset"] + chain["a_offset"] == a_lo
      a_spans = [
        span
        for span in proof["memory_spans"]
        if span["op"] == "vle16.v" and chain["load_a_begin"] <= span["pc"] < chain["load_a_end"]
      ]
      assert a_spans
      assert min(span["min"] for span in a_spans) == a_lo
      assert max(span["end"] for span in a_spans) == a_hi
      assert sum(span["count"] for span in a_spans) == chain["k"]
    assert proof["settled_l2_outputs"] == {"Y": [[0, 1024]]}
    assert proof["effective_forms"]["vle16.v"] == 2 * 2 * 256
    slices = proof["operand_slices"]
    assert len(slices) == 16
    assert all(a["first_load_seq"] < b["first_load_seq"] for a, b in pairwise(slices))
    assert {s["phase_generation"] for s in slices} == {c["phase_generation"] for c in proof["output_chains"]}
    for chain_idx in (0, 1):
      steps = [step for step in proof["mac_steps"] if step["chain"] == chain_idx]
      assert [(step["consumed_k"], step["tk"]) for step in steps] == [(k, 2) for k in range(0, 256, 2)]
      chain_slices = [s for s in slices if s["chain"] == chain_idx]
      assert [
        (s["slice_index"], s["k_begin"], s["k_end"], s["operand_group"], s["group_generation"])
        for s in chain_slices
      ] == [(idx, 32 * idx, 32 * (idx + 1), idx % 2, idx // 2 + 1) for idx in range(8)]
      for s in chain_slices:
        assert (s["incarnation"], s["logical_slot"], s["bank"]) == (1, chain_idx, 0)
        assert 0 < s["first_load_seq"] <= s["last_load_seq"] < s["last_mac_seq"]
        assert s["first_load_seq"] < s["first_mac_seq"] <= s["last_mac_seq"]
      # Both chains schedule work on the next group before the current
      # slice's final MAC. Only the P1 checker can certify actual overlap.
      assert any(nxt["first_load_seq"] < cur["last_mac_seq"] for cur, nxt in pairwise(chain_slices))
      for idx in range(2, len(chain_slices)):
        assert chain_slices[idx - 2]["last_mac_seq"] < chain_slices[idx]["first_load_seq"]
    projected = project_exec(pkg, target=target, program_epoch=19)
    assert projected.table_version == 3 and projected.task_pairs == 2
    header, table_chains = _unpack_v3_table(projected.table_bytes)
    assert header[4:] == (len(policy["bindings"]), 6, 6, len(views), 2)
    assert [row[1] for row in table_chains] == [1, 1]
    assert [row[8] for row in table_chains] == [32, 32]
    dense_projected[slot] = projected
  assert dense_projected["A"].identity.text_base != dense_projected["B"].identity.text_base
  assert dense_projected["A"].identity.package_hash != dense_projected["B"].identity.package_hash

  # Legal short final slice (2 + 2 + 1 = 5) rotating back to group 0 with incremented generation.
  tail_root, tail_config = r5_preload_packages["cu_preload_tail_n3_v3"]
  tail_target = yaml.safe_load(tail_config.read_bytes())
  tail_loaded = release(tail_root, tail_config)
  for slot in ("A", "B"):
    pkg = tail_loaded.packages[slot]
    (kernel,) = pkg.to_dict()["binding_manifest"]["kernels"]
    policy = kernel["setup_policy"]
    assert policy["schema"] == R5_SCHEMA
    assert operand_stream(policy)
    proof = json.loads((tail_root / slot / "cu_progress.json").read_bytes())
    assert proof["settled_l2_outputs"] == {"Y": [[0, 264]]}
    assert proof["effective_forms"]["vle16.v"] == 10
    assert [(step["chain"], step["consumed_k"], step["tk"]) for step in proof["mac_steps"]] == [
      (0, k, 1) for k in range(5)
    ]
    slices = proof["operand_slices"]
    assert [
      (s["slice_index"], s["k_begin"], s["k_end"], s["operand_group"], s["group_generation"])
      for s in slices
    ] == [(0, 0, 2, 0, 1), (1, 2, 4, 1, 1), (2, 4, 5, 0, 2)]
    for s in slices:
      assert (s["chain"], s["incarnation"], s["logical_slot"], s["bank"]) == (0, 1, 0, 0)
      assert s["phase_generation"] > 0
      assert 0 < s["first_load_seq"] <= s["last_load_seq"] < s["last_mac_seq"]
      assert s["first_load_seq"] < s["first_mac_seq"] <= s["last_mac_seq"]
    assert slices[0]["last_mac_seq"] < slices[2]["first_load_seq"]
    projected = project_exec(pkg, target=tail_target, program_epoch=23)
    assert projected.table_version == 3 and projected.task_pairs == 1
    header, table_chains = _unpack_v3_table(projected.table_bytes)
    assert header[4:] == (len(policy["bindings"]), 5, 3, len(policy["views"]), 1)
    assert table_chains[0][1] == 1 and table_chains[0][5] == 5 and table_chains[0][8] == 2


@pytest.mark.parametrize(
  ("name", "new_slice_k", "expected_slices", "expected_max_gen"),
  [
    ("cu_dense_k256_pair_n3_v3", 16, 32, 8),
    ("cu_preload_tail_n3_v3", 1, 5, 3),
  ],
)
def test_r5_preload_table_extent_is_independent_of_slice_count(
  r5_preload_packages: dict[str, tuple[Path, Path]],
  name: str,
  new_slice_k: int,
  expected_slices: int,
  expected_max_gen: int,
) -> None:
  root, config = r5_preload_packages[name]
  target = yaml.safe_load(config.read_bytes())
  base_exec = project_exec(release(root, config).packages["A"], target=target, program_epoch=31)
  base_header, base_chains = _unpack_v3_table(base_exec.table_bytes)
  package, args = _load_args(root, config, "A")
  policy = package["binding_manifest"]["kernels"][0]["setup_policy"]
  for row in policy["chains"]:
    row["slice_k"] = new_slice_k
  bound = _rebind_r5_progress(package, args)
  verify(package)
  sealed = seal(package, **args)
  loaded = load_text(encode(sealed), **args)
  resized_exec = project_exec(loaded, target=args["target"], program_epoch=31)
  resized_header, resized_chains = _unpack_v3_table(resized_exec.table_bytes)
  assert len(bound["operand_slices"]) == expected_slices
  assert max(s["group_generation"] for s in bound["operand_slices"]) == expected_max_gen
  assert len(resized_exec.table_bytes) == len(base_exec.table_bytes)
  assert resized_header == base_header
  assert [row[8] for row in resized_chains] == [new_slice_k] * len(resized_chains)
  assert [row[8] for row in base_chains] != [row[8] for row in resized_chains]
  assert [(row[:8], row[9:]) for row in resized_chains] == [(row[:8], row[9:]) for row in base_chains]


def test_r5_vrf_routing_unchanged_when_chain_depends_on_input_moves(
  r5_packages: dict[str, tuple[Path, Path]],
) -> None:
  root, config = r5_packages["cu_pair_task"]
  target = yaml.safe_load(config.read_bytes())
  base_exec = project_exec(release(root, config).packages["A"], target=target, program_epoch=41)
  base_header, base_chains = _unpack_v3_table(base_exec.table_bytes)
  package, args = _load_args(root, config, "A")
  policy = package["binding_manifest"]["kernels"][0]["setup_policy"]
  input_events = [row["event"] for row in policy["actions"] if row.get("direction") == "l2_to_frame"]
  chain_event = next(row["event"] for row in policy["actions"] if row["kind"] == "chain")
  assert input_events and all(e not in policy["events"][chain_event]["after"] for e in input_events)
  # Adding direct MOVE edges to a v3 VRF chain must not infer operand preload.
  policy["events"][chain_event]["after"].extend(input_events)
  assert not operand_stream(policy)
  bound = _rebind_r5_progress(package, args)
  assert "operand_slices" not in bound
  verify(package)
  sealed = seal(package, **args)
  loaded = load_text(encode(sealed), **args)
  projected = project_exec(loaded, target=args["target"], program_epoch=41)
  header, chains = _unpack_v3_table(projected.table_bytes)
  assert len(projected.table_bytes) == len(base_exec.table_bytes)
  assert header == base_header
  assert chains == base_chains
  assert len(chains) == 1 and chains[0][1] == 0 and chains[0][8:] == (0,) * 11


@pytest.mark.parametrize(
  ("name", "slot", "defect", "code"),
  [
    ("cu_dense_k256_pair_n3_v3", "A", "missing_k_load", "CU_OPERAND_SOURCE"),
    ("cu_preload_tail_n3_v3", "B", "missing_k_tail", "CU_CHAIN_K_COUNT"),
    ("cu_dense_k256_pair_n3_v3", "B", "repeated_k", "CU_OPERAND_ROW"),
    ("cu_preload_tail_n3_v3", "A", "stale_k", "CU_OPERAND_ROW"),
    ("cu_dense_k256_pair_n3_v3", "A", "wrong_side_mac", "CU_OPERAND_SOURCE"),
    ("cu_dense_k256_pair_n3_v3", "B", "wrong_side_load", "CU_OPERAND_ROW"),
    ("cu_dense_k256_pair_n3_v3", "A", "ambiguous_destination", "CU_AMBIGUOUS_PRELOAD"),
    ("cu_preload_tail_n3_v3", "A", "blocked_group_same_chain", "CU_OPERAND_GROUP_BUSY"),
    ("cu_dense_k256_pair_n3_v3", "B", "reused_group_peer_chain", "CU_OPERAND_GROUP_BUSY"),
    ("cu_preload_tail_n3_v3", "B", "wait_before_end", "CU_WAIT_BEFORE_PRODUCER"),
    ("cu_dense_k256_pair_n3_v3", "A", "wait_future_chain_dep", "CU_WAIT_BEFORE_PRODUCER"),
    ("cu_dense_k256_pair_n3_v3", "A", "cross_slice_mac", "CU_OPERAND_COUNT"),
    ("cu_dense_k256_pair_n3_v3", "B", "unaligned_slice_tail", "CU_CHAIN_TAIL_MODE"),
  ],
)
def test_r5_preload_rehashed_defects_refused_by_loader(
  r5_preload_packages: dict[str, tuple[Path, Path]],
  name: str,
  slot: str,
  defect: str,
  code: str,
) -> None:
  root, config = r5_preload_packages[name]
  package, args = _load_args(root, config, slot)
  (kernel,) = package["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  proof = json.loads((root / slot / "cu_progress.json").read_bytes())
  sites = {(s["csr"], s["operand"]): s["pc"] for s in proof["helper_sites"]}
  static_policy_defect = defect in {"ambiguous_destination", "unaligned_slice_tail"}
  if defect == "ambiguous_destination":
    c0, c1 = policy["chains"]
    # The two B windows intersect in code but normally select disjoint data.
    assert max(c0["load_b_begin"], c1["load_b_begin"]) < min(c0["load_b_end"], c1["load_b_end"])
    c1["b_offset"] = c0["b_offset"]
  elif defect == "unaligned_slice_tail":
    policy["chains"][0]["slice_k"] = 31
  elif defect == "reused_group_peer_chain":
    phase_action = next(row for row in policy["actions"] if row["kind"] == "phase")
    chain_actions = [row for row in policy["actions"] if row["kind"] == "chain"]
    phase_action["instances"] = 1
    chain_actions[1]["logical_slot"] = chain_actions[0]["logical_slot"]
    chain_actions[1]["bank"] = 1 - chain_actions[0]["bank"]
  elif defect == "wait_future_chain_dep":
    chain_events = [row["event"] for row in policy["actions"] if row["kind"] == "chain"]
    policy["events"][chain_events[1]]["after"].append(chain_events[0])
  elif defect == "cross_slice_mac":
    mac0 = next(op for op in policy["operations"] if op["chain"] == 0 and op["step"] == "mac")
    policy["operations"].append({**mac0, "mode": "BF16-MAC-TK1"})
    # Keep the lookahead within two live groups; the last TK2 crosses
    # the odd boundary even though a TK1 was authorized.
    policy["chains"][0]["slice_k"] -= 1
  else:
    raw = bytes(verify_image(package, args["image_bytes"]))
    words = [w for (w,) in struct.iter_unpack("<I", raw)]
    c0 = policy["chains"][0]
    mac_pc = next(op["pc_begin"] for op in policy["operations"] if op["step"] == "mac")
    mac_i = mac_pc // 4
    loop = next(row for row in proof["loops"] if row["header_offset"] <= mac_pc < row["branch_offset"])

    def loads(side: str) -> list[int]:
      return [
        i
        for i in range(c0[f"load_{side}_begin"] // 4, c0[f"load_{side}_end"] // 4)
        if decode_form(words[i]) == "vle16.v"
      ]

    if defect in ("missing_k_load", "repeated_k"):
      a_vles = loads("a")
      assert len(a_vles) >= 2
      words[a_vles[1]] = _addi(0, 0, 0) if defect == "missing_k_load" else words[a_vles[0]]
    elif defect == "missing_k_tail":
      reg = (words[loop["branch_offset"] // 4] >> 15) & 31
      init_i = next(
        i
        for i in range(loop["header_offset"] // 4 - 1, -1, -1)
        if words[i] == _addi(reg, 0, loop["trip_count"])
      )
      words[init_i] = _addi(reg, 0, loop["trip_count"] - 1)
    elif defect == "stale_k":
      a_vle = loads("a")[0]
      ptr = (words[a_vle] >> 15) & 31
      step_i = next(
        i
        for i in range(loop["header_offset"] // 4, loop["branch_offset"] // 4)
        if words[i] == _addi(ptr, ptr, c0["a_stride"])
      )
      words[step_i] = _addi(0, 0, 0)
    elif defect == "wrong_side_mac":
      diff = ((words[mac_i] >> 15) ^ (words[mac_i] >> 20)) & 31
      assert diff != 0
      words[mac_i] ^= (diff << 15) | (diff << 20)
    elif defect == "wrong_side_load":
      a_i, b_i = loads("a")[0], loads("b")[0]
      rs_a, rs_b = (words[a_i] >> 15) & 31, (words[b_i] >> 15) & 31
      assert rs_a != rs_b
      words[a_i] = (words[a_i] & ~(31 << 15)) | (rs_b << 15)
    elif defect == "blocked_group_same_chain":
      assert _form(words[mac_i - 1], True) == "nexus.cu.chain.select"
      words[mac_i - 1] = words[mac_i] = _addi(0, 0, 0)
    else:
      assert defect == "wait_before_end"
      chain_event = next(row["event"] for row in policy["actions"] if row["kind"] == "chain")
      end_i = sites["nexus.cu.chain.end", 0] // 4
      wait_i = sites["nexus.event.wait", chain_event] // 4
      assert end_i < wait_i
      words[end_i], words[wait_i] = words[wait_i], words[end_i]
    _replace_text(package, args, struct.pack(f"<{len(words)}I", *words))
  _renew_index(package, args["slot_freeze"])
  if static_policy_defect:
    with pytest.raises(PackageError) as verified:
      verify(package)
    assert verified.value.code == code, (name, slot, defect, verified.value)
  else:
    verify(package)
  with pytest.raises(PackageError) as loaded_err:
    load_text(encode(package), **args)
  with pytest.raises(PackageError) as sealed_err:
    seal(package, **args)
  for err in (loaded_err.value, sealed_err.value):
    assert err.code == code, (name, slot, defect, err)


@pytest.fixture(scope="module")
def selected_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
  root = tmp_path_factory.mktemp("cu-bounded-selection") / "release"
  proc = build("cu_range_select_v3", CU, root)
  assert proc.returncode == 0, proc.stdout + proc.stderr
  return root


@pytest.mark.parametrize("slot", ["A", "B"])
@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("pair", "CU_SELECTION_MAPPING"),
    ("domain", "CU_SELECTION_DOMAIN"),
    ("other_source", "CU_PARAM_SOURCE_UNKNOWN"),
    ("wrap", "CU_OVERFLOW"),
    ("forged_path", "CU_PROGRESS_MISMATCH"),
    ("downgrade", "CU_PROGRESS_MISMATCH"),
  ],
)
def test_rehashed_selection_cannot_hide_a_bad_second_path(selected_release, slot, defect, code):
  package, args = _load_args(selected_release, CU, slot)
  (kernel,) = package["binding_manifest"]["kernels"]
  report = json.loads((selected_release / slot / "cu_progress.json").read_bytes())
  selector = kernel["setup_policy"]["outputs"][0]["value"]
  if defect == "pair":
    selector["offsets"][1] = 16
  elif defect == "domain":
    selector["offsets"].pop()
  elif defect == "forged_path":
    cases = report["selection"]["cases"]
    cases[1]["submissions"] = cases[0]["submissions"]
    kernel["cu_progress"]["sha256"] = report_digest(report)
  elif defect == "downgrade":
    kernel["cu_progress"]["version"] = "cn_cu_progress_audit/v5"
  else:
    text = bytes(verify_image(package, args["image_bytes"]))
    words = [w for (w,) in struct.iter_unpack("<I", text)]
    if defect == "other_source":
      words[report["selection"]["load_seq"] - 1] &= ~(4095 << 20)
    else:
      i = next(i for i, w in enumerate(words) if decode_form(w) == "slli")
      words[i] = (words[i] & ~(31 << 20)) | (17 << 20)
    _replace_text(package, args, struct.pack(f"<{len(words)}I", *words))
  _renew_index(package, args["slot_freeze"])
  verify(package)
  with pytest.raises(PackageError) as loader:
    load_text(encode(package), **args)
  with pytest.raises(PackageError) as builder:
    seal(package, **args)
  assert loader.value.code == builder.value.code == code


@pytest.fixture(scope="module")
def recycled_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
  root = tmp_path_factory.mktemp("cu-recycle-input") / "release"
  proc = build("cu_recycle_input_v3", CU, root)
  assert proc.returncode == 0, proc.stdout + proc.stderr
  return root


@pytest.mark.parametrize("slot", ["A", "B"])
@pytest.mark.parametrize(
  ("defect", "code"),
  [
    ("lost_reader", "CU_PROGRESS_MISMATCH"),
    ("early_epoch", "CU_FRAME_REUSE"),
    ("skip_write", "CU_UNINITIALIZED_READ"),
    ("grow_scratch", "CU_FRAME_RESOURCE"),
    ("relabel", "CU_FRAME_ENVELOPE_MISMATCH"),
    ("overlap", "CU_FRAME_REUSE"),
  ],
)
def test_rehashed_recycle_is_still_bound_to_the_original_frame(recycled_release, slot, defect, code):
  package, args = _load_args(recycled_release, CU, slot)
  (kernel,) = package["binding_manifest"]["kernels"]
  prior, scratch, _ = kernel["setup_policy"]["views"]
  report = json.loads((recycled_release / slot / "cu_progress.json").read_bytes())
  assert package["resource_manifest"]["scratch_bytes"] == 0
  if defect == "lost_reader":
    report["frame_reuse"]["ranges"][0]["prior_reads"].clear()
    kernel["cu_progress"]["sha256"] = report_digest(report)
  elif defect == "early_epoch":
    scratch["pc_begin"] -= 4
  elif defect == "skip_write":
    text = bytearray(verify_image(package, args["image_bytes"]))
    struct.pack_into("<I", text, scratch["pc_begin"], _addi(0, 0, 0))
    _replace_text(package, args, bytes(text))
  elif defect == "grow_scratch":
    package["resource_manifest"]["scratch_bytes"] = scratch["byte_length"]
  elif defect == "relabel":
    kernel["frame_envelope"]["regions"][0]["kind"] = "scratch"
  else:
    prior["pc_end"] = scratch["pc_end"]
  _renew_index(package, args["slot_freeze"])
  verify(package)
  with pytest.raises(PackageError) as loader:
    load_text(encode(package), **args)
  with pytest.raises(PackageError) as builder:
    seal(package, **args)
  assert loader.value.code == builder.value.code == code
