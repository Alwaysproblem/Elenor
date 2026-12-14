"""Loader projections and independent native-reader checks, without a DUT."""

from __future__ import annotations

import ctypes
import hashlib
import importlib
import json
import shutil
import struct
import subprocess
import sys
from dataclasses import replace

import pytest
import yaml

from pipeline_validator.cosim.abi import CnProgramSetup, TrustedProgramSetup
from pipeline_validator.cosim.cu_exec_projection import project_exec, project_exec_n1
from pipeline_validator.cosim.program_prepare import cu_staging_commit
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_progress import _form, audit_cu_progress
from pipeline_validator.tests.test_cu_package_build import CS1, CU, NAMES, build, build_releases, release


@pytest.fixture(scope="module")
def packages(tmp_path_factory):
  return build_releases(tmp_path_factory.mktemp("exec-inputs"))


@pytest.fixture(scope="module")
def native(tmp_path_factory):
  d = tmp_path_factory.mktemp("cu-exec-n1-abi")
  cxx = shutil.which("c++")
  if not cxx:
    pytest.fail("host C++17 compiler required for the real ABI table reader")
  lib = d / "decode.so"
  subprocess.run(
    [
      cxx,
      "-std=c++17",
      "-Wall",
      "-Wextra",
      "-Werror",
      "-fPIC",
      "-shared",
      str(H / "verification/contracts/cu_exec_n1_vectors.cc"),
      "-I",
      str(H / "verification/contracts"),
      "-I",
      str(H / "sim/cabi"),
      "-o",
      str(lib),
    ],
    check=True,
  )
  so = ctypes.CDLL(str(lib))
  fn = so.check_table
  fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_uint64]
  fn.restype = ctypes.c_int
  return so


def test_n1_commitment_roundtrip_and_independent_native_parser(packages, native):
  so = native
  target = yaml.safe_load(CU.read_bytes())
  frame_limit = target["memory"]["user_spm_per_bank"] // target["capabilities"]["context_count"]
  native = lambda b, h: bool(so.check_table(b, len(b), h, frame_limit))
  store = so.check_store
  store.argtypes = [
    ctypes.c_char_p,
    ctypes.c_size_t,
    ctypes.c_char_p,
    ctypes.POINTER(CnProgramSetup),
    ctypes.c_char_p,
    ctypes.c_uint64,
  ]
  store.restype = ctypes.c_int
  projected = {}
  for name in NAMES:
    slots = release(packages[name]).packages
    identities = (CnProgramSetup * 2)()
    for slot, pkg in slots.items():
      result = project_exec_n1(pkg, target=target, program_epoch=91)
      i = result.identity
      identities[0 if slot == "A" else 1] = TrustedProgramSetup(
        i.program_id,
        i.program_version,
        i.package_hash,
        i.program_epoch,
        i.slot_address,
        i.text_base,
        i.text_bytes,
        i.text_sha256,
        i.entry_pc,
      ).to_c()
      raw = result.table_bytes
      kat = json.loads((H / "protocol/cu_exec_n1_candidate.json").read_bytes())["vectors"][name]
      assert raw == b"".join(n.to_bytes(8, "little") for words in kat for n in words)
      projected[name, slot] = raw
      assert native(raw, result.table_sha256)
      assert result.identity.package_hash == bytes.fromhex(pkg.package_hash)
      assert (result.identity.program_epoch, result.identity.program_id) == (91, 1 if slot == "A" else 2)
      assert result.target_sha256 == bytes.fromhex(target["capabilities_sha256"])
    assert (
      projected[name, "A"] == projected[name, "B"]
    )  # table equivalence never substitutes for slot identity
    assert store(raw, len(raw), result.table_sha256, identities, result.target_sha256, frame_limit) == 0
  affine = projected[NAMES[1], "A"]
  pinned = hashlib.sha256(affine).digest()
  assert not native(projected[NAMES[0], "A"], pinned)
  for raw in (affine[:-1], affine + b"\x00"):
    assert not native(raw, hashlib.sha256(raw).digest())
  # Raw layout is decoded independently of the producer. Break only one authorized fact at a time.
  first = 6 + 2 * 3
  second = first + 14
  for at, v in [
    (1, 3000),
    (2, 4000),
    (5, 33),
    (first, 0),
    (first + 4, 2),
    (first + 5, 1),
    (first + 6, 0xFFFFFFFE),
    (first + 7, 3072),
    (first + 8, 0),
    (first + 12, 32),
    (first + 13, 1),
    (second + 12, 0),
    (second + 13, 4),
  ]:
    bad = bytearray(affine)
    struct.pack_into("<Q", bad, at * 8, v)
    raw = bytes(bad)
    assert not native(raw, hashlib.sha256(raw).digest()), (at, v)
  # Valid changes still require a NEW trusted commitment, even if they parse without a semantic error.
  other = bytearray(affine)
  struct.pack_into("<Q", other, 8 * (first + 8), 16)
  raw = bytes(other)
  assert native(raw, hashlib.sha256(raw).digest()) and not native(raw, pinned)


def test_candidate_rejects_wrong_target_and_legacy_package(packages):
  pkg = release(packages[NAMES[1]]).packages["A"]
  n2 = yaml.safe_load((H / "configs/cu_c2_n2.yaml").read_bytes())
  with pytest.raises(PackageError, match="CU_EXEC_TARGET"):
    project_exec_n1(pkg, target=n2, program_epoch=0)
  old = release(packages["rvv_add"], CS1).packages["A"]
  with pytest.raises(PackageError, match="CU_EXEC_TARGET"):
    project_exec_n1(old, target=yaml.safe_load(CU.read_bytes()), program_epoch=0)


def test_stack_projection_uses_linked_sp_not_the_last_reserved_frame_byte(tmp_path, monkeypatch):
  monkeypatch.syspath_prepend(str(H / "scripts/lib"))
  builder = importlib.import_module("cu_kernel_build")
  name = "cu_affine_frame"
  lib = tmp_path / "library"
  shutil.copytree(builder.LIB / "cu", lib / "cu")
  for inc in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(builder.LIB / inc, lib / inc)
  asm = lib / "cu" / f"{name}.S"
  label = f"{name}:\n"
  asm.write_text(
    asm.read_text().replace(
      label, label + "  li t0,3088\n  add sp,a0,t0\n  addi sp,sp,-16\n  sw zero,0(sp)\n  addi sp,sp,16\n"
    )
  )
  ir = lib / "cu" / f"{name}.mlir"
  ir.write_text(
    ir.read_text()
    .replace("= 3072>", "= 4096>")
    .replace(
      "    %ex =",
      '    %stack = tile.alloc shape = [4] dtype = "i32" alignment = 16 : !tile.l1_buffer<4xi32>\n'
      "    %ex =",
    )
  )
  monkeypatch.setattr(builder, "LIB", lib)
  target = yaml.safe_load(CU.read_bytes())
  out = tmp_path / "stack-release"
  builder.build(yaml.safe_load((H / f"kernels/bindings/{name}.yaml").read_bytes()), target, out)
  for pkg in release(out).packages.values():
    result = project_exec_n1(pkg, target=target, program_epoch=1)
    assert struct.unpack_from("<3Q", result.table_bytes) == (4096, 3072, 3088)


@pytest.mark.parametrize(
  ("name", "n", "header"),
  [
    ("cu_affine_frame", 1, (3072, 0, 0, 0, 2, 2, 0, 3, 0)),
    ("cu_fuse_matmul_relu", 1, (6144, 0, 0, 1, 3, 5, 3, 6, 1)),
    ("cu_pair_task", 2, (6144, 0, 0, 1, 3, 5, 3, 6, 1)),
  ],
)
def test_r5_w1_charge_and_full_slot_commitment_survive_projection(tmp_path, name, n, header):
  config = H / f"configs/cu_c2_n{n}.yaml"
  target = yaml.safe_load(config.read_bytes())
  root = tmp_path / "pair"
  result = build(name + "_v3", config, root)
  assert result.returncode == 0, result.stdout + result.stderr
  images = release(root, config).packages
  epoch = (1 << 48) + 7
  for index, slot in enumerate(("A", "B")):
    loaded = images[slot]
    p = project_exec(loaded, target=target, program_epoch=epoch)
    commit = cu_staging_commit(loaded, target=target, program_epoch=epoch)
    assert p.table_version == 3 and p.r5_commit == commit
    assert p.identity == commit.identity
    assert p.identity.slot_address == 4096 * index and p.identity.program_epoch == epoch
    assert p.target_sha256 == commit.target_caps_sha256
    assert p.table_sha256 == commit.expected_table_sha256
    assert p.task_pairs == header[3] and struct.unpack_from("<9Q", p.table_bytes) == header
    assert len(p.table_bytes) == 8 * (9 + sum(a * b for a, b in zip(header[4:], (3, 14, 8, 6, 19))))
    # Neither a stale v2 header nor a short or trailing row can reserve W1 credit.
    for bad in (
      replace(p, table_bytes=p.table_bytes[:-8]),
      replace(p, table_bytes=p.table_bytes + bytes(8)),
      replace(p, table_version=2),
    ):
      with pytest.raises(ValueError):
        _ = bad.task_pairs
    damaged = replace(loaded, text=loaded.text[:-4] + bytes(4))
    with pytest.raises(PackageError):
      project_exec(damaged, target=target, program_epoch=epoch)


def test_r5_mixed_pair_cannot_open_a_legacy_session(packages):
  from pipeline_validator.cosim.abi import CnAbiError

  cfg = yaml.safe_load(CU.read_bytes())
  a, b = (
    project_exec(image, target=cfg, program_epoch=4)
    for image in release(packages["cu_affine_frame"]).packages.values()
  )
  with pytest.raises(CnAbiError, match="EXEC_TABLE_VERSION"):
    RtlTileBackend(
      0,
      library="unopened",
      is_unit_stub=False,
      exec_projections=(a, replace(b, table_version=3)),
      exec_target=cfg,
    )


@pytest.fixture(scope="module")
def r5_native(tmp_path_factory):
  out = tmp_path_factory.mktemp("r5-exec-check")
  subprocess.run(
    [
      sys.executable,
      H / "scripts/lib/gen_cu_caps_table.py",
      "--r5-stage-header",
      H / "protocol/cu_exec_v3.json",
      H / "protocol/cu_program_policy_v3.yaml",
      out / "cn_r5_stage.h",
    ],
    check=True,
  )
  lib = out / "authority.so"
  subprocess.run(
    [
      "cc", "-std=c11", "-Werror", "-Wall", "-Wextra", "-fPIC", "-shared", "-DCN_CU_R5_STAGE",
      H / "sim/cabi/cu_exec_bind_check.c", "-I", H / "protocol/generated", "-I", out, "-o", lib,
    ],
    check=True,
  )
  check = ctypes.CDLL(str(lib)).cn_exec_check_r5_exec_table
  check.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint64, ctypes.c_uint]
  check.restype = ctypes.c_int
  return check


@pytest.fixture(scope="module", params=[1, 3])
def short_release(request, tmp_path_factory):
  n = request.param
  out = tmp_path_factory.mktemp(f"short-n{n}") / "release"
  config = H / f"configs/cu_c2_n{n}.yaml"
  result = build(f"cu_short_tail_n{n}_v3", config, out)
  assert result.returncode == 0, result.stdout + result.stderr
  return release(out, config), yaml.safe_load(config.read_bytes())


def test_short_tail_uses_the_owning_family_in_both_physical_tables(short_release, r5_native):
  pair, target = short_release
  n = target["capabilities"]["physical_instance_count"]
  table = json.loads((H / "protocol/w5_c048_mode_tables_v1.json").read_bytes())["c048_tm12"]
  modes = {m["name"]: (m["mtype"], m["vtype"]) for m in table["modes"] if m["enabled"]}
  assert [pair.bindings[k].size_bytes for k in ("A", "B", "Y")] == [120, 110, 264]
  for image in pair.packages.values():
    data = project_exec(image, target=target, program_epoch=11).table_bytes
    words = struct.unpack(f"<{len(data) // 8}Q", data)
    first = 9 + words[4] * 3 + words[5] * 14
    ops = [words[first + i * 8 : first + i * 8 + 8] for i in range(words[6])]
    assert [row[6:] for row in ops] == [
      modes["FP32-TAIL"], modes["BF16-TAIL"], modes["FP32-TAIL"]
    ]
    assert words[-19:-11] == (0, 0, 1, 12, 11, 5, (1 << 12) - 1, (1 << 11) - 1)
    assert r5_native(data, len(data), len(image.text), n) == 0
    for index, altered in (
      (-17, 0), (-16, 16), (-15, 10), (-13, (1 << 13) - 1), (-12, (1 << 11) + 1),
      (first + 14, modes["BF16-TAIL"][0] | (1 << 32)),
    ):
      corrupt = bytearray(data)
      struct.pack_into("<Q", corrupt, index * 8, altered)
      assert r5_native(bytes(corrupt), len(data), len(image.text), n) != 0


@pytest.mark.parametrize("defect", ["extra_k", "short_k", "missing_col", "extra_col", "reuse", "mode", "tm"])
def test_short_tail_word_replay_rejects_parameter_and_register_drift(short_release, defect):
  pair, target = short_release
  image = pair.packages["B"]
  kernel = image.to_dict()["binding_manifest"]["kernels"][0]
  words = [w for w, in struct.iter_unpack("<I", image.text)]
  if defect in ("extra_k", "short_k"):
    # Change the authorized extent, keeping five actual TK1 steps and both input sizes.
    kernel["setup_policy"]["chains"][0]["k"] = 4 if defect == "extra_k" else 6
  elif defect in ("missing_col", "extra_col"):
    at = next(i for i, w in enumerate(words) if _form(w) == "vfncvtbf16.f.f.w") - 1
    assert _form(words[at]) == "vsetivli" and (words[at] >> 15) & 31 == 11
    words[at] = (words[at] & ~(31 << 15)) | ((10 if defect == "missing_col" else 12) << 15)
  elif defect == "reuse":
    # No skipped VLEs: the wrong pointer increment presents K0 five times.
    at = words.index((24 << 20) | (5 << 15) | (5 << 7) | 0x13)
    words[at] &= ~(4095 << 20)
  elif defect == "mode":
    # MSETTN repeated with a live VL is not a restore.
    mac = kernel["setup_policy"]["operations"][1]["pc_begin"] // 4
    dim = mac - (1 if target["name"] == "cu_c2_n1" else 2)
    words[mac + 1] = words[dim]
  else:
    kernel["setup_policy"]["chains"][0]["m_mask"] ^= 1 << 11
  with pytest.raises(PackageError):
    audit_cu_progress(
      struct.pack(f"<{len(words)}I", *words),
      entry_offset=0,
      policy=kernel["setup_policy"],
      frame_envelope=kernel["frame_envelope"],
      target=target,
    )
