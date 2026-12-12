"""Pre-seal N1 execution table at the independent Loader/native-reader boundary (not a DUT)."""

from __future__ import annotations

import ctypes
import hashlib
import importlib
import json
import shutil
import struct
import subprocess

import pytest
import yaml

from pipeline_validator.cosim.abi import CnProgramSetup, TrustedProgramSetup
from pipeline_validator.cosim.cu_exec_projection import project_exec_n1
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_package_build import CS1, CU, NAMES, build_releases, release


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
