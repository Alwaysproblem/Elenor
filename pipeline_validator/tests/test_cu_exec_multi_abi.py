"""Real C++ projection reader, generated target identity and counted store, no DUT."""

from __future__ import annotations

import ctypes as ct
import hashlib
import json
import struct
import subprocess
from pathlib import Path

import pytest
import yaml

from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt
from hardware.coral_nexus.scripts.lib.gen_cu_exec_multi_table import generate
from pipeline_validator.cosim.abi import CN_ABI_VERSION, CnBeginCfg, CnProgramSetup
from pipeline_validator.cosim.cu_exec_abi import (
  CN_ERR_ABI,
  CN_ERR_RANGE,
  CN_OK,
  FREEZE_V3_JSON,
  MULTI_JSON,
  CnCuExecCapsV1,
  CnCuExecCommitV1,
  CnCuExecUploadV1,
  CuExecError,
  H,
  expected_exec_digests,
)

MODES = H / "protocol/w3_vme_mode_tables_v1.json"


def _target(n: int) -> Path:
  return H / f"configs/cu_c2_n{n}.yaml"


def _generate(n: int, target: Path, modes: Path = MODES, contract: Path = MULTI_JSON) -> tuple[str, bytes]:
  return generate(
    n,
    contract,
    FREEZE_V3_JSON,
    target,
    H / "protocol/cu_operation_v2.yaml",
    modes,
    H / "sim/cabi/cu_provider_caps_c2.json",
    *(
      (
        H / "protocol/cu_exec_quad.json",
        H / "protocol/CU_PROTOCOL_FREEZE.v4.json",
        H / "protocol/cu_quad_v1.json",
      )
      if n == 4
      else ()
    ),
  )


def test_rehashed_foreign_target_and_changed_modes_refused(tmp_path: Path) -> None:
  target = yaml.safe_load(_target(3).read_bytes())
  target["capabilities"]["task_limit"] = 1
  caps = json.dumps(target["capabilities"], sort_keys=True, separators=(",", ":")).encode()
  target["capabilities_sha256"] = hashlib.sha256(caps).hexdigest()
  with pytest.raises(CuExecError, match="EXEC_TARGET"):
    expected_exec_digests(target=target)
  with pytest.raises(CuExecError, match="EXEC_TARGET"):
    expected_exec_digests(target=yaml.safe_load((H / "configs/cu_c2_n3_rvv.yaml").read_bytes()))
  with pytest.raises(ValueError, match="member mismatch"):
    _generate(3, _target(2))
  modes = json.loads(MODES.read_bytes())
  modes["reference"]["modes"][0]["vtype"] ^= 1
  changed = tmp_path / MODES.name
  changed.write_text(json.dumps(modes))
  with pytest.raises(ValueError, match="member mismatch"):
    _generate(3, _target(3), changed)
  contract = json.loads(MULTI_JSON.read_bytes())
  cols = contract["table"]["operations"]
  cols[1], cols[2] = cols[2], cols[1]
  changed = tmp_path / MULTI_JSON.name
  changed.write_text(json.dumps(contract))
  with pytest.raises(ValueError, match="projection order"):
    _generate(3, _target(3), contract=changed)


def test_quad_requires_its_own_seal_and_exact_inherited_projection(tmp_path: Path) -> None:
  with pytest.raises(ValueError, match="member mismatch"):
    _generate(4, _target(3))
  changed = tmp_path / MULTI_JSON.name
  changed.write_bytes(MULTI_JSON.read_bytes() + b" ")
  with pytest.raises(ValueError, match="projection"):
    _generate(4, _target(4), contract=changed)
  three, four = (expected_exec_digests(target=yaml.safe_load(_target(n).read_bytes())) for n in (3, 4))
  assert all(three[key] != four[key] for key in ("target", "contract", "t002"))


def test_same_paths_do_not_authenticate_stale_source_bytes(tmp_path: Path) -> None:
  lock_rel = "hardware/coral_nexus/env/sources.lock"
  lock = tmp_path / lock_rel
  lock.parent.mkdir(parents=True)
  source = {"archive_sha256": hashlib.sha256(b"archive").hexdigest()}
  lock.write_text(
    json.dumps(
      {
        "sources": [{"name": "coralnpu", **source}],
        "overlay": "overlay.yaml",
        "patches": {"series": "series"},
      }
    )
  )
  (tmp_path / "overlay.yaml").write_text(
    "entries:\n  - source: coralnpu\n    src: unit.sv\n    dst: u.sv\n"
  )
  (tmp_path / "series").write_text("coralnpu:unit.patch\n")
  overlay = tmp_path / "unit.sv"
  patch = tmp_path / "unit.patch"
  overlay.write_bytes(b"source")
  patch.write_bytes(b"patch")
  manifest = {
    "schema": "cn_materialize_manifest/v1",
    "lock": lock_rel,
    "sources": {"coralnpu": source},
    "overlay_applied": ["coralnpu:u.sv"],
    "patches_applied": ["coralnpu:unit.patch"],
    "work_tree_digest": hashlib.sha256(b"tree").hexdigest(),
  }
  receipt = source_receipt(tmp_path, manifest)
  for path in (overlay, patch):
    original = path.read_bytes()
    path.write_bytes(original + b"x")
    assert source_receipt(tmp_path, manifest) != receipt
    path.write_bytes(original)
  with pytest.raises(ValueError, match="does not cover"):
    source_receipt(tmp_path, {**manifest, "patches_applied": []})


@pytest.fixture(scope="module", params=[2, 3, 4])
def native(request, tmp_path_factory):
  n = request.param
  root = tmp_path_factory.mktemp(f"exec-n{n}")
  header, transport = _generate(n, _target(n))
  (root / "cn_cu_exec_multi_table.h").write_text(header)
  receiver = json.loads(transport)
  assert receiver["physical_instance_count"] == n and receiver["cu_execute_grant"] == 0
  lib = root / "reader.so"
  subprocess.run(
    [
      "c++",
      "-std=c++17",
      "-fPIC",
      "-shared",
      "-Wall",
      "-Wextra",
      "-Werror",
      f"-I{root}",
      f"-I{H}/verification/contracts",
      f"-I{H}/sim/cabi",
      str(H / "verification/contracts/cu_exec_multi_vectors.cc"),
      "-o",
      str(lib),
    ],
    check=True,
  )
  receive = ct.CDLL(str(lib)).receive
  receive.argtypes = [
    ct.POINTER(CnCuExecCapsV1),
    ct.POINTER(CnBeginCfg),
    ct.POINTER(CnCuExecCommitV1),
    ct.POINTER(CnCuExecUploadV1),
  ]
  receive.restype = ct.c_int
  return n, receive


def _table(pairs: int) -> list[list[int]]:
  # Selectors point to overlapping PC intervals, not unique PCs. The two
  # chains reverse logical slot order and share an architectural bank index.
  ref = json.loads(MODES.read_bytes())["reference"]
  modes = {m["name"]: (m["mtype"], m["vtype"]) for m in ref["modes"]}
  fp = modes["FP32-MAC"]
  actions = [
    [1, 0, 0, 0, 0, 0, 0, 0, 32, 0, 0, 0, 0, 0],
    [0, 0, 1, 0, 0, 0, 0, 0, 0, pairs, 0, 0, 1, 1],
  ]
  ops = []
  for i in range(pairs):
    actions.append([0, 0, 0, 1, 0, 0, 0, 0, 0, 0, pairs - i - 1, 0, i + 2, 2])
    ops.extend(
      [
        [i, 1, 0, 0, 4, 64, *fp, 0],
        [i, 0, 1, 0, 4, 64, *modes[f"BF16-MAC-TK{i + 1}"], 1],
        [i, 0, 0, 1, 4, 64, *fp, 0],
      ]
    )
  return [[64, 32, 64, pairs, 1, len(actions), len(ops)], [1, 0, 32], *actions, *ops]


def _transaction(n: int, rows: list[list[int]]):
  target = yaml.safe_load(_target(n).read_bytes())
  digests = expected_exec_digests(target=target)
  caps = CnCuExecCapsV1(2, 1, 2, n)
  caps.contract_sha256[:] = digests["contract"]
  caps.target_sha256[:] = digests["target"]
  caps.t002_candidate_sha256[:] = digests["t002"]
  setups = (CnProgramSetup * 2)()
  commits = (CnCuExecCommitV1 * 2)()
  uploads = (CnCuExecUploadV1 * 2)()
  for i, table in enumerate((_table(1), rows)):
    blob = b"".join(struct.pack(f"<{len(row)}Q", *row) for row in table)
    setup = setups[i]
    setup.program_id = i + 1
    setup.program_epoch = (1 << 48) + i
    setup.text_bytes = 64
    setup.text_base = setup.entry_pc = setup.slot_address = i * (target["memory"]["itcm_bytes"] // 2)
    commits[i].setup = uploads[i].setup = setup
    commits[i].target_sha256[:] = digests["target"]
    commits[i].table_sha256[:] = hashlib.sha256(blob).digest()
    commits[i].table_bytes = uploads[i].table_bytes = len(blob)
    uploads[i].table = (ct.c_uint8 * len(blob)).from_buffer_copy(blob)
  cfg = CnBeginCfg(abi_version=CN_ABI_VERSION, tile_count=1, setup_count=2, setups=setups)
  return caps, cfg, commits, uploads


def test_counted_setup_and_atomic_retry(native) -> None:
  n, receive = native
  caps, cfg, commits, uploads = _transaction(n, _table(min(2, n - 1)))
  assert receive(caps, cfg, commits, uploads) == CN_OK
  for field in ("target_sha256", "contract_sha256", "t002_candidate_sha256"):
    wrong = CnCuExecCapsV1.from_buffer_copy(caps)
    getattr(wrong, field)[7] ^= 1
    assert receive(wrong, cfg, commits, uploads) == CN_ERR_ABI
  for field, value in (("version", 1), ("physical_instance_count", 3 if n == 4 else 4)):
    wrong = CnCuExecCapsV1.from_buffer_copy(caps)
    setattr(wrong, field, value)
    assert receive(wrong, cfg, commits, uploads) == CN_ERR_ABI
  commits[1].setup.text_sha256[31] ^= 1
  assert receive(caps, cfg, commits, uploads) == CN_ERR_ABI
  commits[1].setup.text_sha256[31] ^= 1
  commits[1].setup.text_base = 0
  assert receive(caps, cfg, commits, uploads) == CN_ERR_RANGE
  commits[1].setup = uploads[1].setup
  uploads[1].table[0] ^= 1
  assert receive(caps, cfg, commits, uploads) == CN_ERR_ABI


@pytest.mark.parametrize(
  "row,field,value",
  [
    (0, 6, 1 << 63),  # operation count overflow
    (0, 3, 3),  # quota
    (2, 6, (1 << 64) - 32),  # L2 offset wrap
    (2, 7, 2),  # stack alias
    (2, 13, 2),  # event cycle
    (3, 9, 3),  # phase demand
    (4, 11, 2),  # bank
    (-3, 1, 2),  # non-bit
    (-3, 8, 1),  # seed operand
    (-2, 0, 2),  # nonexistent chain
    (-2, 2, 0),  # missing MAC
    (-2, 4, 0),  # selector must precede parent
    (-2, 4, 6),  # misalignment
    (-2, 5, 68),  # exceeds actual counted text despite fitting slot
    (-2, 6, (1 << 32) + 1),  # full-width mode comparison
    (-2, 8, 2),  # nonexistent group
    (-1, 7, 0),  # wrong paired vtype
  ],
)
def test_rehashed_second_table_rejected(native, row, field, value) -> None:
  n, receive = native
  rows = _table(min(2, n - 1))
  rows[row][field] = value
  assert receive(*_transaction(n, rows)) == CN_ERR_RANGE


def test_no_implicit_upgrade_or_permission_borrowing(native) -> None:
  n, receive = native
  rows = _table(1)
  rows[0].pop()
  del rows[-3:]
  assert receive(*_transaction(n, rows)) == CN_ERR_ABI
  rows = _table(min(2, n - 1))
  rows.append(rows[-1])
  rows[0][-1] += 1
  assert receive(*_transaction(n, rows)) == CN_ERR_RANGE
  rows = _table(min(2, n - 1))
  rows[-1] = [*rows[-3][:4], 8, *rows[-3][5:]]  # legal extra seed, missing drain
  assert receive(*_transaction(n, rows)) == CN_ERR_RANGE
  if n == 2:
    assert receive(*_transaction(n, _table(2))) == CN_ERR_RANGE
