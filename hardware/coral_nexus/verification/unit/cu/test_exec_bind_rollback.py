"""T004 reversible HOLD boundary: C decoder of actual wire frames and a real W1 compensation receipt."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from pipeline_validator.cosim import wire
from pipeline_validator.cosim.abi import CnProgramSetup
from pipeline_validator.cosim.cu_exec_abi import exec_counted_setup
from pipeline_validator.cosim.cu_exec_projection import project_exec_n1
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_package_build import CU, NAMES, build


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
  out = tmp_path_factory.mktemp("p0-bind")
  release = out / "affine"
  p = build(NAMES[1], CU, release)
  assert p.returncode == 0, p.stdout + p.stderr
  return out, release


def test_native_structural_bind_preflight(inputs):
  out, path = inputs
  so = out / "preflight.so"
  cabi = H / "sim/cabi"
  subprocess.run(
    [
      "cc",
      "-std=c11",
      "-Wall",
      "-Wextra",
      "-Werror",
      "-fPIC",
      "-shared",
      str(cabi / "cu_exec_bind_check.c"),
      "-I",
      str(H / "protocol/generated"),
      "-o",
      str(so),
    ],
    check=True,
  )
  lib = ctypes.CDLL(str(so))
  f = lib.cn_exec_match_bind
  f.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(CnProgramSetup), ctypes.c_uint]
  f.restype = ctypes.c_int
  release = load_program_release(path / "release.yaml", path, config_path=CU)
  rows = (CnProgramSetup * 2)()
  for n, pkg in enumerate(release.packages.values()):
    i = project_exec_n1(pkg, target=yaml.safe_load(CU.read_bytes()), program_epoch=0x100000003).identity
    rows[n] = exec_counted_setup(i)
  fields = {
    "txn_id": 5,
    "ctx_slot": 0,
    "ctx_generation": 6,
    "desc_count": 2,
    "program_id": rows[0].program_id,
    "version": rows[0].version,
    "package_hash": bytes(rows[0].package_hash),
    "program_epoch": rows[0].program_epoch,
  }
  valid = wire.pack("TASK_BIND", fields, 5)
  assert f(valid, len(valid), rows, 2) == 0
  for key in ("program_id", "version", "program_epoch", "package_hash"):
    wrong = bytes(rows[1].package_hash) if key == "package_hash" else int(fields[key]) ^ (1 << 32)
    blob = wire.pack("TASK_BIND", fields | {key: wrong}, 5)
    assert f(blob, len(blob), rows, 2) == 4, key
  assert f(valid[:-1], len(valid) - 1, rows, 2) == 3
  rows[1] = rows[0]
  assert f(valid, len(valid), rows, 2) == 4


def test_wrong_package_releases_actual_w1_hold(inputs):
  out, release = inputs
  build_dir = out / "unit-c2"
  subprocess.run(
    [
      "bash",
      str(H / "sim/cabi/build_cn_ctrl_endpoint_unit.sh"),
      "--contexts",
      "2",
      "--out",
      str(build_dir),
    ],
    check=True,
  )
  prefix = Path(sys.prefix).resolve()
  repo = H.parents[1]
  image = json.loads((H / "env/image.lock").read_bytes())["tag"]
  result = "w1-rollback.json"
  driver = Path(__file__).with_name("exec_bind_rollback.py").resolve().relative_to(repo)
  subprocess.run(
    [
      "docker",
      "run",
      "--rm",
      "--network=none",
      "--user",
      f"{os.getuid()}:{os.getgid()}",
      "-e",
      "HOME=/tmp",
      "-e",
      "PYTHONPATH=/repo",
      "-e",
      "PYTHONDONTWRITEBYTECODE=1",
      "-v",
      f"{repo}:/repo:ro",
      "-v",
      f"{prefix}:{prefix}:ro",
      "-v",
      f"{out}:/out",
      "-w",
      "/repo",
      image,
      str(prefix / "bin/python"),
      str(driver),
      "/out/unit-c2/libcn_ctrl_endpoint_unit.so",
      f"/out/{release.name}",
      str(CU.relative_to(repo)),
      f"/out/{result}",
    ],
    check=True,
  )
  r = json.loads((out / result).read_bytes())
  assert r["acks"][-1] == ["TICKET_ROLLBACK", "COMPENSATED"]
  assert r["pins"] == r["leases"] == r["participant_refs"] == 0
