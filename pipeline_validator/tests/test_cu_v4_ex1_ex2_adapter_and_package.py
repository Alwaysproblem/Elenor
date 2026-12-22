"""Card V4-18 host verification: standard matrix adapter (§5.1), Ex1/Ex2 dual-slot packaging,
zvt_disasm Nexus CSR annotation (§6.2(4)), MLIR format check, and legacy-package refusal.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_example_check import verify_slot_disasm_zero_unknown
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  ADAPTER_MAPPING_VERSION,
  TILE_BYTES,
  TILE_ROW_STRIDE_BYTES,
  AdapterLayoutError,
  ex1_pow_contracts,
  ex2_matmul_contracts,
  pack_a,
  pack_b,
  pack_d,
  pack_identity,
  pack_w,
  pack_y,
  unpack_a,
  unpack_b,
  unpack_d,
  unpack_identity,
  unpack_w,
  unpack_y,
  verify_adapter_package_consistency,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_SNAN,
  OracleLedger,
  bf16_pack,
  bf16_unpack,
  eval_logical_matmul_bf16,
  eval_logical_pow_bf16,
  eval_vme_matmul_bf16,
  make_asymmetric_bf16_lanes,
)
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.cu_launch import prepare_v4_launch
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, default_v4_capture
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError
from pipeline_validator.package.binding_ir import H
from pipeline_validator.workload_ir import parse_workload_ir

_SCRIPTS_DIR = H / "scripts"
_SCRIPTS_LIB_DIR = H / "scripts/lib"
for _p in (str(_SCRIPTS_DIR), str(_SCRIPTS_LIB_DIR)):
  if _p not in sys.path:
    sys.path.insert(0, _p)

import cu_carriers  # noqa: E402
import cu_kernel_build  # noqa: E402
import zvt_disasm  # noqa: E402

import scripts.format_mlir as format_mlir  # noqa: E402


def _cfg_n4() -> dict[str, Any]:
  return yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())


def _coord_encoded_bf16(rows: int, cols: int) -> bytes:
  """Unique finite BF16 value per `(r, c)` cell (bijection over up to 2^12 distinct cells)."""
  out: list[int] = []
  for r in range(rows):
    for c in range(cols):
      idx = r * cols + c
      # Keep exponent in [120..135] (finite normal BF16, zero NaN/Inf) with unique bit pattern.
      exp = 120 + ((idx >> 7) & 0x0F)
      mant = idx & 0x7F
      sign = (idx >> 11) & 1
      out.append((sign << 15) | (exp << 7) | mant)
  return bf16_pack(out)


def _single_hotspot_bf16(rows: int, cols: int, hot_r: int, hot_c: int, val: int = 0x3F80) -> bytes:
  buf = [0] * (rows * cols)
  buf[hot_r * cols + hot_c] = val
  return bf16_pack(buf)


# ---------------------------------------------------------------------------
# 1. zvt_disasm Nexus CSR friendly names + NOTE-2 PC-at-0x7d4 safety
# ---------------------------------------------------------------------------


def test_zvt_disasm_nexus_csr_names_match_allocator_and_preserve_pc() -> None:
  csr_map = zvt_disasm.nexus_csr_names()
  alloc_csrs, _ = cu_carriers.allocate()
  expected = {int(r["address"]): str(r["name"]) for r in alloc_csrs}
  expected[int(cu_carriers.operation_address())] = str(cu_carriers.OPERATION_CSR)
  assert csr_map == expected
  assert len(csr_map) == 19

  # NOTE-2: instruction located AT PC 0x7d4 must NOT corrupt the address column!
  sample = (
    "     7d4: 7d405073     \tcsrwi\t0x7d4, 0x0\n"
    "     7d8: 7da15073     \tcsrwi\t0x7da, 0x2\n"
    "     7dc: 7d905073     \tcsrwi\t0x7d9, 0x0\n"
    "     7e0: 7d305073     \tcsrwi\t0x7d3, 0x0\n"
    "     7e4: 00050293     \tmv\tt0, a0\n"
  )
  done = zvt_disasm.complete(sample)
  lines = done.splitlines()
  assert lines[0] == "     7d4: 7d405073     \tcsrwi\tnexus.cu.action.submit, 0x0  # csr=0x7d4"
  assert lines[1] == "     7d8: 7da15073     \tcsrwi\tnexus.cu.chain.select, 0x2  # csr=0x7da"
  assert lines[2] == "     7dc: 7d905073     \tcsrwi\tnexus.cu.chain.end, 0x0  # csr=0x7d9"
  assert lines[3] == "     7e0: 7d305073     \tcsrwi\tnexus.task.ret, 0x0  # csr=0x7d3"
  assert lines[4] == "     7e4: 00050293     \tmv\tt0, a0"


# ---------------------------------------------------------------------------
# 2. Plan §5.1 Standard Matrix Adapter: identity zero-copy + 4 test patterns
# ---------------------------------------------------------------------------


def test_adapter_identity_zero_copy_and_metadata() -> None:
  x_log = bf16_pack(make_asymmetric_bf16_lanes(1, 8, seed=11))
  p = pack_identity(x_log, shape=(8,), tensor_name="X")
  assert p.mapping_version == ADAPTER_MAPPING_VERSION
  assert p.physical_bytes is x_log
  assert p.logical_bytes is x_log
  assert p.copied_bytes == 0
  assert p.processed_bytes == 16
  assert p.zero_copy is True
  assert p.counts_toward_dut_cycles is False
  assert p.host_time_ns >= 0
  assert p.logical_sha256 == p.physical_sha256 == hashlib.sha256(x_log).hexdigest()

  u = unpack_identity(p.physical_bytes, shape=(8,), tensor_name="Y")
  assert u.logical_bytes is x_log
  assert u.copied_bytes == 0
  assert u.zero_copy is True
  assert u.counts_toward_dut_cycles is False
  meta = u.to_metadata_dict()
  assert meta["counts_toward_dut_cycles"] is False
  assert meta["mapping_version"] == ADAPTER_MAPPING_VERSION
  assert meta["copied_bytes"] == 0


def test_adapter_roundtrip_all_transforms_four_patterns() -> None:
  # Pattern 1 & 3: Asymmetric + unique (row, col) coordinate encoding across A, B, D, W, Y
  for k in (32, 256):
    a_log = _coord_encoded_bf16(16, k) if k == 32 else bf16_pack(make_asymmetric_bf16_lanes(16, k, seed=3))
    pa = pack_a(a_log, m=16, k=k)
    assert pa.physical_shape == (k, 16)
    assert pa.physical_row_stride_bytes == TILE_ROW_STRIDE_BYTES
    assert pa.copied_bytes == k * 32
    assert pa.counts_toward_dut_cycles is False
    assert unpack_a(pa.physical_bytes, m=16, k=k).logical_bytes == a_log

    b_log = _coord_encoded_bf16(k, 32) if k == 32 else bf16_pack(make_asymmetric_bf16_lanes(k, 32, seed=7))
    pb = pack_b(b_log, k=k, n=32)
    assert pb.physical_shape == (2 * k, 16)
    assert len(pb.segments) == 2
    assert pb.segments[0].physical_byte_offset == 0
    assert pb.segments[1].physical_byte_offset == k * 32
    assert unpack_b(pb.physical_bytes, k=k, n=32).logical_bytes == b_log

  d_log = _coord_encoded_bf16(16, 32)
  pd = pack_d(d_log, m=16, n=32)
  assert pd.physical_shape == (32, 16)
  assert len(pd.segments) == 2
  assert pd.segments[0].byte_length == TILE_BYTES
  assert pd.segments[1].physical_byte_offset == TILE_BYTES
  assert unpack_d(pd.physical_bytes, m=16, n=32).logical_bytes == d_log

  w_log = _coord_encoded_bf16(32, 32)
  pw = pack_w(w_log, k=32, n=32)
  assert pw.physical_shape == (64, 16)
  assert unpack_w(pw.physical_bytes, k=32, n=32).logical_bytes == w_log

  y_log = _coord_encoded_bf16(16, 32)
  py = pack_y(y_log, m=16, n=32)
  assert unpack_y(py.physical_bytes, m=16, n=32).logical_bytes == y_log

  # Pattern 2: Single-hotspot impulse verifies exact single destination offset!
  a_hot = _single_hotspot_bf16(16, 32, hot_r=11, hot_c=19, val=0x4242)
  pa_hot = pack_a(a_hot, m=16, k=32)
  a_lanes = bf16_unpack(pa_hot.physical_bytes)
  assert a_lanes[19 * 16 + 11] == 0x4242
  assert sum(1 for v in a_lanes if v != 0) == 1

  b_hot = _single_hotspot_bf16(32, 32, hot_r=23, hot_c=29, val=0x4343)  # b=1, n=13, k=23
  pb_hot = pack_b(b_hot, k=32, n=32)
  b_lanes = bf16_unpack(pb_hot.physical_bytes)
  assert b_lanes[(1 * 32 + 23) * 16 + 13] == 0x4343
  assert sum(1 for v in b_lanes if v != 0) == 1

  y_hot = _single_hotspot_bf16(16, 32, hot_r=9, hot_c=27, val=0x4545)  # b=1, m=9, n=11
  py_hot = pack_y(y_hot, m=16, n=32)
  y_lanes = bf16_unpack(py_hot.physical_bytes)
  assert y_lanes[(1 * 16 + 9) * 16 + 11] == 0x4545
  assert sum(1 for v in y_lanes if v != 0) == 1
  assert unpack_y(py_hot.physical_bytes, m=16, n=32).logical_bytes == y_hot


def test_adapter_tail_masks_and_inactive_lane_poison_isolation() -> None:
  # Pattern 4: Tail-masked 12x11x5 and 12x27 with sNaN poison in inactive physical lanes!
  a_tail = _coord_encoded_bf16(12, 5)
  pa = pack_a(a_tail, m=12, k=5, m_mask=0x0FFF, pad_value=BF16_SNAN)
  assert pa.physical_shape == (5, 16)
  pa_lanes = bf16_unpack(pa.physical_bytes)
  for kk in range(5):
    for m_inact in range(12, 16):
      assert pa_lanes[kk * 16 + m_inact] == BF16_SNAN
  assert unpack_a(pa.physical_bytes, m=12, k=5, m_mask=0x0FFF).logical_bytes == a_tail

  b_tail = _coord_encoded_bf16(5, 11)
  pb = pack_b(b_tail, k=5, n=11, n_masks=(0x07FF,), pad_value=BF16_SNAN)
  assert pb.physical_shape == (5, 16)
  assert unpack_b(pb.physical_bytes, k=5, n=11, n_masks=(0x07FF,)).logical_bytes == b_tail

  # 12x27 (2 blocks: block 0 = 16 cols 0xFFFF, block 1 = 11 cols 0x07FF) on D / Y
  d_tail = _coord_encoded_bf16(12, 27)
  pd = pack_d(d_tail, m=12, n=27, m_mask=0x0FFF, n_masks=(0xFFFF, 0x07FF), pad_value=BF16_SNAN)
  assert pd.physical_shape == (32, 16)
  # Poison every inactive row [12..15] and block-1 inactive col [11..15] with sNaN; unpack must ignore them!
  pd_lanes = list(bf16_unpack(pd.physical_bytes))
  for b in (0, 1):
    for r in range(12, 16):
      for c in range(16):
        assert pd_lanes[(b * 16 + r) * 16 + c] == BF16_SNAN
  for r in range(12):
    for c in range(11, 16):
      assert pd_lanes[(16 + r) * 16 + c] == BF16_SNAN
  assert (
    unpack_y(pd.physical_bytes, m=12, n=27, m_mask=0x0FFF, n_masks=(0xFFFF, 0x07FF)).logical_bytes == d_tail
  )

  # Invalid tail masks must raise ADAPTER_TAIL_MASK_MISMATCH
  with pytest.raises(AdapterLayoutError) as exc_m:
    pack_a(a_tail, m=12, k=5, m_mask=0xFFFF)
  assert exc_m.value.code == "ADAPTER_TAIL_MASK_MISMATCH"
  with pytest.raises(AdapterLayoutError) as exc_n:
    pack_y(d_tail, m=12, n=27, m_mask=0x0FFF, n_masks=(0xFFFF, 0xFFFF))
  assert exc_n.value.code == "ADAPTER_TAIL_MASK_MISMATCH"


def test_independent_logical_oracle_catches_synchronized_pack_unpack_bug() -> None:
  """Plan §5.1: independent logical reference catches same-bug cancellation between pack & unpack."""
  a_log = bf16_pack(make_asymmetric_bf16_lanes(16, 32, seed=13))
  b_log = bf16_pack(make_asymmetric_bf16_lanes(32, 32, seed=29))
  tk_sched = (2,) * 16

  # 1. Ground truth from independent logical oracle (zero calls to adapter)
  led_log = OracleLedger()
  y_logical_ref = eval_logical_matmul_bf16(
    a_log, b_log, m=16, n=32, k=32, tk_schedule=tk_sched, ledger=led_log
  )

  # 2. Honest adapter pack -> physical 2-block VME matmul -> adapter unpack matches bit-for-bit!
  pa = pack_a(a_log, m=16, k=32)
  pb = pack_b(b_log, k=32, n=32)
  led_phys = OracleLedger()
  y0 = eval_vme_matmul_bf16(
    pa.physical_bytes,
    pb.physical_bytes[:1024],
    m=16,
    n=16,
    k=32,
    a_stride=32,
    b_stride=32,
    tk_schedule=tk_sched,
    ledger=led_phys,
  )
  y1 = eval_vme_matmul_bf16(
    pa.physical_bytes,
    pb.physical_bytes[1024:],
    m=16,
    n=16,
    k=32,
    a_stride=32,
    b_stride=32,
    tk_schedule=tk_sched,
    ledger=led_phys,
  )
  y_phys = bf16_pack(y0) + bf16_pack(y1)
  uy = unpack_y(y_phys, m=16, n=32)
  assert uy.logical_bytes == y_logical_ref
  assert led_phys.as_tuple() == led_log.as_tuple()

  # 3. Synchronized pack+unpack bug (swap B0/B1 on pack AND swap Y0/Y1 on unpack):
  #    roundtripping a buggy adapter against itself would cancel out, while evaluating against the
  #    independent logical oracle with a single-side bug immediately fails!
  b_swapped = pb.physical_bytes[1024:] + pb.physical_bytes[:1024]
  led_bug = OracleLedger()
  y0_bug = eval_vme_matmul_bf16(
    pa.physical_bytes,
    b_swapped[:1024],
    m=16,
    n=16,
    k=32,
    a_stride=32,
    b_stride=32,
    tk_schedule=tk_sched,
    ledger=led_bug,
  )
  y1_bug = eval_vme_matmul_bf16(
    pa.physical_bytes,
    b_swapped[1024:],
    m=16,
    n=16,
    k=32,
    a_stride=32,
    b_stride=32,
    tk_schedule=tk_sched,
    ledger=led_bug,
  )
  assert unpack_y(bf16_pack(y0_bug) + bf16_pack(y1_bug), m=16, n=32).logical_bytes != y_logical_ref

  # Also check logical pow oracle
  x_log = bf16_pack(make_asymmetric_bf16_lanes(1, 8, seed=5))
  lp = OracleLedger()
  y_pow = eval_logical_pow_bf16(x_log, lp)
  assert len(y_pow) == 16


# ---------------------------------------------------------------------------
# 3. Dual-slot cn package builds + 4-way layout consistency + equal-byte negatives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
  ("stem", "expected_reserved", "contracts_fn"),
  [("cu_n4_pow", 3072, ex1_pow_contracts), ("cu_n4_matmul", 4096, ex2_matmul_contracts)],
)
def test_ex1_ex2_dual_slot_package_disasm_mlir_and_four_way_consistency(
  tmp_path: Path, stem: str, expected_reserved: int, contracts_fn: Any
) -> None:
  mlir_path = H / f"kernels/library/cu/{stem}.mlir"
  binding_path = H / f"kernels/bindings/{stem}.yaml"
  assert format_mlir.format_text(mlir_path.read_text(encoding="utf-8")) == mlir_path.read_text(
    encoding="utf-8"
  ), f"{mlir_path} failed format_mlir.py --check"

  binding_doc = yaml.safe_load(binding_path.read_bytes())
  cfg = _cfg_n4()
  out = tmp_path / stem
  report = cu_kernel_build.build(binding_doc, cfg, out)
  assert report["reload_identical"] is True
  assert set(report["packages"]) == {"A", "B"}

  prog = compile_program(
    parse_workload_ir(mlir_path.read_text(encoding="utf-8")),
    HardwareConfig(),
    SimConfig(fidelity="runtime"),
  )
  for slot in ("A", "B"):
    pkg_view = json.loads((out / slot / "package.json").read_text(encoding="utf-8"))
    (kernel,) = pkg_view["binding_manifest"]["kernels"]
    assert kernel["setup_policy"]["schema"] == "cn_cu_setup_policy/v4"
    assert kernel["cu_progress"]["version"] == "cn_cu_progress_audit/v7"
    assert kernel["frame_envelope"]["reserved_bytes"] == expected_reserved
    res = verify_adapter_package_consistency(
      contracts_fn(), binding_doc=binding_doc, task=prog.entry, package_view=pkg_view
    )
    assert res["four_way_consistent"] is True

  dis = verify_slot_disasm_zero_unknown(out, ("A", "B"))
  assert dis["A"]["text_base"] == 0x0
  assert dis["B"]["text_base"] == 0x1000
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0
  assert dis["A"]["nexus_csr_insns"] >= 6
  assert dis["B"]["nexus_csr_insns"] == dis["A"]["nexus_csr_insns"]


def test_adapter_four_way_consistency_rejects_equal_byte_count_mutations(tmp_path: Path) -> None:
  """Plan §5.1 + BLOCKER-3: equal-byte swapped halves, wrong axis, wrong stride, declaration, tail mask."""
  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul.yaml").read_bytes())
  cfg = _cfg_n4()
  out = tmp_path / "cu_n4_matmul"
  cu_kernel_build.build(binding_doc, cfg, out)
  pkg_view = json.loads((out / "A/package.json").read_text(encoding="utf-8"))
  mlir_text = (H / "kernels/library/cu/cu_n4_matmul.mlir").read_text(encoding="utf-8")
  prog = compile_program(parse_workload_ir(mlir_text), HardwareConfig(), SimConfig(fidelity="runtime"))
  contracts = ex2_matmul_contracts()

  # 1. Swapped B0/B1 halves in chain_inputs (identical total bytes = 2048!)
  p_swap_b = copy.deepcopy(pkg_view)
  cins = p_swap_b["binding_manifest"]["kernels"][0]["setup_policy"]["chain_inputs"]
  cins[0]["b"], cins[1]["b"] = cins[1]["b"], cins[0]["b"]
  with pytest.raises(AdapterLayoutError) as e1:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_swap_b
    )
  assert e1.value.code == "ADAPTER_SWAPPED_HALVES"

  # 2. Swapped Y0/Y1 halves in outputs (identical total bytes = 1024!)
  p_swap_y = copy.deepcopy(pkg_view)
  outs = p_swap_y["binding_manifest"]["kernels"][0]["setup_policy"]["outputs"]
  outs[0]["value_id"], outs[1]["value_id"] = outs[1]["value_id"], outs[0]["value_id"]
  with pytest.raises(AdapterLayoutError) as e2:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_swap_y
    )
  assert e2.value.code == "ADAPTER_SWAPPED_HALVES"

  # 3. Wrong axis on A: [16, 32] instead of [32, 16] (identical total bytes = 1024!)
  b_axis = copy.deepcopy(binding_doc)
  b_axis["manifest_kernel"]["ins"][0]["shape"] = [16, 32]
  with pytest.raises(AdapterLayoutError) as e3:
    verify_adapter_package_consistency(
      contracts, binding_doc=b_axis, task=prog.entry, package_view=pkg_view
    )
  assert e3.value.code == "ADAPTER_WRONG_AXIS"

  # 4. Wrong axis layout tag on A value node: contiguous_row_major instead of k_major (same bytes!)
  p_layout = copy.deepcopy(pkg_view)
  p_layout["binding_manifest"]["kernels"][0]["setup_policy"]["values"][0]["layout"] = "contiguous_row_major"
  with pytest.raises(AdapterLayoutError) as e4:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_layout
    )
  assert e4.value.code == "ADAPTER_WRONG_AXIS"

  # 5. Wrong stride on B: [32, 32] instead of [64, 16] (identical total bytes = 2048!)
  b_stride = copy.deepcopy(binding_doc)
  b_stride["manifest_kernel"]["ins"][1]["shape"] = [32, 32]
  with pytest.raises(AdapterLayoutError) as e5:
    verify_adapter_package_consistency(
      contracts, binding_doc=b_stride, task=prog.entry, package_view=pkg_view
    )
  assert e5.value.code == "ADAPTER_WRONG_STRIDE"

  # 6. Declaration mismatch on MOVE frame_offset (identical total bytes!)
  p_decl = copy.deepcopy(pkg_view)
  p_decl["binding_manifest"]["kernels"][0]["setup_policy"]["actions"][0]["frame_offset"] = 1024
  with pytest.raises(AdapterLayoutError) as e6:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_decl
    )
  assert e6.value.code == "ADAPTER_DECLARATION_MISMATCH"

  # 7. Tail-mask mismatch on chain 1 (n_mask 0x0FFF instead of 0xFFFF!)
  p_mask = copy.deepcopy(pkg_view)
  p_mask["binding_manifest"]["kernels"][0]["setup_policy"]["chains"][1]["n_mask"] = 0x0FFF
  with pytest.raises(AdapterLayoutError) as e7:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_mask
    )
  assert e7.value.code == "ADAPTER_TAIL_MASK_MISMATCH"


def test_v4_launch_refuses_legacy_v3_package_substitution(tmp_path: Path) -> None:
  """Plan §8.3: never substitute a legacy v3 package into a v4 N=4 scenario."""
  legacy_binding = yaml.safe_load((H / "kernels/bindings/cu_matmul_pure_v3.yaml").read_bytes())
  cfg_n3 = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  legacy_rel = tmp_path / "legacy_v3_rel"
  cu_kernel_build.build(legacy_binding, cfg_n3, legacy_rel)

  # Stage inside a unique per-invocation directory under out/coral_nexus/V4-18/ (race-safe under -n > 0)
  import os
  import shutil
  import tempfile

  build_root = Path(
    os.environ.get("CN_CU_V4_BUILD_ROOT")
    or str(REPO_ROOT / "out/coral_nexus/V4-16/attempt-001/builds_sync")
  )
  lib_path = build_root / "v4_n4/libcn_cosim.so"
  if not lib_path.is_file():
    pytest.skip("synchronized V4-16 v4_n4 build not present on disk")
  meta = json.loads((lib_path.parent / "build_meta.json").read_text(encoding="utf-8"))
  receipt_sha = hashlib.sha256((lib_path.parent / "build_meta.json").read_bytes()).hexdigest()
  assert meta["target"] == "cu_c2_n4"

  stage_parent = REPO_ROOT / "out/coral_nexus/V4-18"
  stage_parent.mkdir(parents=True, exist_ok=True)
  stage = Path(tempfile.mkdtemp(prefix="host_neg_", dir=str(stage_parent)))
  rel_copy = stage / "legacy_rel"
  shutil.copytree(legacy_rel, rel_copy)
  a_path = stage / "A.bin"
  b_path = stage / "B.bin"
  a_bytes = b"\x00" * 1024
  b_bytes = b"\x00" * 1024
  a_path.write_bytes(a_bytes)
  b_path.write_bytes(b_bytes)
  scen_path = stage / "scen.yaml"
  scen = {
    "schema": V4_SCHEMA,
    "target": "cu_c2_n4",
    "release": rel_copy.relative_to(REPO_ROOT).as_posix(),
    "receipt_sha256": receipt_sha,
    "program_epoch": 1,
    "mode": "ctx0",
    "pins": [0],
    "slots_by_context": {0: "A"},
    "inputs": {
      "A": {
        "path": a_path.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(a_bytes).hexdigest(),
      },
      "B": {
        "path": b_path.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(b_bytes).hexdigest(),
      },
    },
    "budget": {"max_cycles": 200000},
    "capture": default_v4_capture(4, include_rvv=True),
    "oracle_profile": {"id": "legacy_sub_neg", "numeric_profile": "w3_bf16_fp32_rod_v1"},
    "witness": None,
  }
  scen_path.write_text(yaml.safe_dump(scen, sort_keys=False), encoding="utf-8")
  try:
    with pytest.raises(CosimInputError):
      prepare_v4_launch(scen, scen_path, H / "configs/cu_c2_n4.yaml", lib_path, mask=1)
  finally:
    shutil.rmtree(stage, ignore_errors=True)


def test_dual_vme_overlap_distinguishes_2inst_vs_4inst_and_span_vs_same_edge() -> None:
  """BLOCKER-1 guard: interleaved span != same-edge MAC beat; 2-inst beat != 4-VME parallel compute."""
  from hardware.coral_nexus.verification.checkers.cu_v4_example_check import summarize_dual_vme_overlap

  owners = {(0, 0), (1, 0)}
  owner_instances = {(0, 0): {0, 1}, (1, 0): {2, 3}}

  # Case A: Ex2-like interleaved spans with ZERO same-edge 2-VME or 4-VME MAC beats
  inst_a = {0: {100, 120}, 1: {110, 130}, 2: {200, 220}, 3: {210, 230}}
  res_a = summarize_dual_vme_overlap(
    owners=owners,
    owner_instances=owner_instances,
    inst_compute_edges=inst_a,
    owner_compute_edges={(0, 0): inst_a[0] | inst_a[1], (1, 0): inst_a[2] | inst_a[3]},
    owner_engine_edges={(0, 0): {90, 100, 205}, (1, 0): {115, 200, 230}},
  )
  assert res_a["intra_owner_vme_interleaved_span_edges"] == {"ctx0_gen0": 10, "ctx1_gen0": 10}
  assert res_a["intra_owner_same_edge_vme_mac_beats"] == {"ctx0_gen0": 0, "ctx1_gen0": 0}
  assert res_a["cross_owner_same_edge_vme_mac_beats"] == 0
  assert res_a["same_edge_4vme_mac_beats"] == 0
  assert res_a["cross_owner_parallel_4vme_compute_observed"] is False

  # Case B: Synthetic 2-instance cross-owner beat (inst 0 + inst 2 on edge 500) -> NOT 4-VME parallel!
  inst_b = {0: {400, 500}, 1: {410, 510}, 2: {500, 600}, 3: {520, 620}}
  res_b = summarize_dual_vme_overlap(
    owners=owners,
    owner_instances=owner_instances,
    inst_compute_edges=inst_b,
    owner_compute_edges={(0, 0): inst_b[0] | inst_b[1], (1, 0): inst_b[2] | inst_b[3]},
    owner_engine_edges={(0, 0): inst_b[0] | inst_b[1], (1, 0): inst_b[2] | inst_b[3]},
  )
  assert res_b["cross_owner_same_edge_vme_mac_beats"] == 1
  assert res_b["same_edge_4vme_mac_beats"] == 0
  assert res_b["cross_owner_parallel_4vme_compute_observed"] is False

  # Case C: True 4-instance common edge (0, 1, 2, 3 all fire on edge 600) -> 4-VME parallel!
  inst_c = {0: {500, 600}, 1: {510, 600}, 2: {520, 600}, 3: {530, 600}}
  res_c = summarize_dual_vme_overlap(
    owners=owners,
    owner_instances=owner_instances,
    inst_compute_edges=inst_c,
    owner_compute_edges={(0, 0): inst_c[0] | inst_c[1], (1, 0): inst_c[2] | inst_c[3]},
    owner_engine_edges={(0, 0): inst_c[0] | inst_c[1], (1, 0): inst_c[2] | inst_c[3]},
  )
  assert res_c["same_edge_4vme_mac_beats"] == 1
  assert res_c["cross_owner_parallel_4vme_compute_observed"] is True


def test_logical_matmul_oracle_rejects_non_prefix_masks() -> None:
  """CONCERN-1 guard: logical matmul oracle rejects non-prefix masks unsupported by VME MSETTM/MSETTN."""
  a_bytes = bf16_pack([0x3F80] * 4)
  b_bytes = bf16_pack([0x3F80] * 4)
  with pytest.raises(ValueError, match="contiguous prefix mask"):
    eval_logical_matmul_bf16(
      a_bytes, b_bytes, m=2, n=2, k=2, tk_schedule=(2,), ledger=OracleLedger(), m_mask=0b101
    )
  with pytest.raises(ValueError, match="contiguous prefix mask"):
    eval_logical_matmul_bf16(
      a_bytes, b_bytes, m=2, n=2, k=2, tk_schedule=(2,), ledger=OracleLedger(), n_masks=(0b101,)
    )
