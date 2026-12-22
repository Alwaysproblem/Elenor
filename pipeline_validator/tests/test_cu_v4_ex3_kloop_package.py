"""Card V4-19 host acceptance: Ex3 (`cu_n4_matmul_kloop`) adapter, dual-slot package, ELF preload
markers, disasm (zero `<unknown>`), and hand-edited / Slot-B PC-mismatch counterexamples.
"""

from __future__ import annotations

import copy
import json
import re
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  _extract_elf32_text,
  verify_preload_slot_markers,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  AdapterLayoutError,
  ex3_matmul_kloop_contracts,
  pack_a,
  pack_b,
  pack_y,
  unpack_a,
  unpack_b,
  unpack_y,
  verify_adapter_package_consistency,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_ONE,
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  bf16_pack,
  eval_logical_matmul_bf16,
)
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.instruction_coverage import decode_form
from pipeline_validator.package.seal import elf_exec_symbols
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release
from pipeline_validator.workload_ir import parse_workload_ir

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_SCRIPTS_ROOT = str(REPO_ROOT / "scripts")
if _SCRIPTS_ROOT not in sys.path:
  sys.path.insert(0, _SCRIPTS_ROOT)
import format_mlir  # noqa: E402


def _cfg_n4() -> dict[str, Any]:
  return yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())


def _bf16_exact(val: float) -> int:
  return struct.unpack("<I", struct.pack("<f", val))[0] >> 16


def _ex3_dual_inputs() -> tuple[tuple[bytes, bytes], tuple[bytes, bytes]]:
  """Build asymmetric 16x32x256 inputs: ctx0 triggers (vme=FLAG_OF, rvv=0); ctx1 (vme=0, rvv=FLAG_NX)."""
  a0 = [0x0000] * (16 * 256)
  b0 = [0x0000] * (256 * 32)
  # Spread distinct small exact values across all 8 K slices (0..7) so wrong slice order changes Y!
  for s in range(8):
    k0 = s * 32
    for r in range(16):
      a0[r * 256 + k0] = _bf16_exact(float(((r + s + 1) % 5) - 2) * 0.25)
    for c in range(32):
      b0[k0 * 32 + c] = _bf16_exact(float(((c * 3 + s + 1) % 7) - 3) * 0.25)
  # OVF-MUL-01 on row 0, col 0, slice 7 (k=255): 0x7F00 * 0x7F00 -> +Inf (vme=FLAG_OF, rvv=0)
  a0[0 * 256 + 255] = 0x7F00
  b0[255 * 32 + 0] = 0x7F00

  a1 = [0x0000] * (16 * 256)
  b1 = [0x0000] * (256 * 32)
  for s in range(8):
    k0 = s * 32 + 1
    for r in range(16):
      a1[r * 256 + k0] = _bf16_exact(float(((r * 5 + s + 2) % 7) - 3) * 0.5)
    for c in range(32):
      b1[k0 * 32 + c] = _bf16_exact(float(((c + 2 * s + 1) % 5) - 2) * 0.5)
  # Trigger exact RVV narrow NX (0x4100 + 0x3B80 -> inexact RNE narrow) on row 1, col 17 (B1)
  a1[1 * 256 + 0] = 0x4100  # 8.0
  b1[0 * 32 + 17] = BF16_ONE
  a1[1 * 256 + 2] = 0x3B80  # 2^-8
  b1[2 * 32 + 17] = BF16_ONE
  return (bf16_pack(a0), bf16_pack(b0)), (bf16_pack(a1), bf16_pack(b1))


def test_ex3_kloop_dual_slot_package_disasm_mlir_markers_and_four_way_consistency(tmp_path: Path) -> None:
  mlir_path = H / "kernels/library/cu/cu_n4_matmul_kloop.mlir"
  binding_path = H / "kernels/bindings/cu_n4_matmul_kloop.yaml"
  mlir_text = mlir_path.read_text(encoding="utf-8")
  assert format_mlir.format_text(mlir_text) == mlir_text

  binding_doc = yaml.safe_load(binding_path.read_bytes())
  # Formal binding must NEVER contain hand-edited load_{a,b}_{begin,end}
  for c_idx, ch in enumerate(binding_doc["manifest_kernel"]["setup_policy"]["chains"]):
    for key in ("load_a_begin", "load_a_end", "load_b_begin", "load_b_end"):
      assert key not in ch, f"chains[{c_idx}] must derive {key} from ELF markers, not hand-edit YAML"

  out = tmp_path / "cu_n4_matmul_kloop"
  report = cu_kernel_build.build(binding_doc, _cfg_n4(), out)
  assert report["reload_identical"] is True
  assert set(report["packages"]) == {"A", "B"}

  prog = compile_program(parse_workload_ir(mlir_text), HardwareConfig(), SimConfig(fidelity="runtime"))
  rel_bounds_by_slot: dict[str, dict[tuple[int, str], tuple[int, int]]] = {}
  abs_bounds_by_slot: dict[str, dict[tuple[int, str], tuple[int, int]]] = {}
  text_bases: dict[str, int] = {}

  for slot in ("A", "B"):
    pkg_view = json.loads((out / slot / "package.json").read_text(encoding="utf-8"))
    (kernel,) = pkg_view["binding_manifest"]["kernels"]
    pol = kernel["setup_policy"]
    assert pol["schema"] == "cn_cu_setup_policy/v4"
    assert kernel["cu_progress"]["version"] == "cn_cu_progress_audit/v7"
    assert kernel["frame_envelope"]["reserved_bytes"] == 25600
    res = verify_adapter_package_consistency(
      ex3_matmul_kloop_contracts(), binding_doc=binding_doc, task=prog.entry, package_view=pkg_view
    )
    assert res["four_way_consistent"] is True

    # Independently verify ELF __cn_load_* bounds vs sealed policy AND Slot A vs B absolute relocation
    elf_bytes = (out / slot / "image.elf").read_bytes()
    tbase, tbytes = _extract_elf32_text(elf_bytes)
    text_bases[slot] = tbase
    syms, tlen = elf_exec_symbols(elf_bytes)
    assert tlen == len(tbytes)
    words = [w for (w,) in struct.iter_unpack("<I", tbytes)]
    rel_map: dict[tuple[int, str], tuple[int, int]] = {}
    abs_map: dict[tuple[int, str], tuple[int, int]] = {}
    for ch_idx in (0, 1):
      ch = pol["chains"][ch_idx]
      for side in ("a", "b"):
        mb = syms[f"__cn_load_{side}_begin_{ch_idx}"]
        me = syms[f"__cn_load_{side}_end_{ch_idx}"]
        vles = [pc for pc in range(mb, me, 4) if decode_form(words[pc // 4]) == "vle16.v"]
        assert vles
        exp = (min(vles), max(vles) + 4)
        got = (int(ch[f"load_{side}_begin"]), int(ch[f"load_{side}_end"]))
        assert got == exp
        rel_map[(ch_idx, side)] = got
        abs_map[(ch_idx, side)] = (tbase + got[0], tbase + got[1])
    rel_bounds_by_slot[slot] = rel_map
    abs_bounds_by_slot[slot] = abs_map

  assert text_bases == {"A": 0x0, "B": 0x1000}
  assert rel_bounds_by_slot["A"] == rel_bounds_by_slot["B"]
  for bkey in abs_bounds_by_slot["A"]:
    a0, a1 = abs_bounds_by_slot["A"][bkey]
    b0, b1 = abs_bounds_by_slot["B"][bkey]
    assert (b0 - a0, b1 - a1) == (0x1000, 0x1000)

  dis = verify_slot_disasm_zero_unknown(out, ("A", "B"))
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0
  assert dis["A"]["nexus_csr_insns"] >= 20 and dis["B"]["nexus_csr_insns"] >= 20


def test_ex3_kloop_adapter_four_way_five_coded_mismatches(tmp_path: Path) -> None:
  mlir_path = H / "kernels/library/cu/cu_n4_matmul_kloop.mlir"
  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  out = tmp_path / "pkg"
  cu_kernel_build.build(binding_doc, _cfg_n4(), out)
  pkg_view = json.loads((out / "A/package.json").read_text(encoding="utf-8"))
  prog = compile_program(
    parse_workload_ir(mlir_path.read_text(encoding="utf-8")),
    HardwareConfig(),
    SimConfig(fidelity="runtime"),
  )
  contracts = ex3_matmul_kloop_contracts()

  # 1. Swapped B0/B1 offsets (equal byte count 8192+8192)
  p_swap_b = copy.deepcopy(pkg_view)
  vals = p_swap_b["binding_manifest"]["kernels"][0]["setup_policy"]["values"]
  vals[1]["offset"], vals[2]["offset"] = vals[2]["offset"], vals[1]["offset"]
  with pytest.raises(AdapterLayoutError) as e1:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_swap_b
    )
  assert e1.value.code == "ADAPTER_SWAPPED_HALVES"

  # 2. Wrong axis on A: [16, 256] instead of [256, 16] (identical bytes 8192)
  b_axis = copy.deepcopy(binding_doc)
  b_axis["manifest_kernel"]["ins"][0]["shape"] = [16, 256]
  with pytest.raises(AdapterLayoutError) as e2:
    verify_adapter_package_consistency(
      contracts, binding_doc=b_axis, task=prog.entry, package_view=pkg_view
    )
  assert e2.value.code == "ADAPTER_WRONG_AXIS"

  # 3. Wrong stride on B: [256, 32] instead of [512, 16] (identical bytes 16384)
  b_stride = copy.deepcopy(binding_doc)
  b_stride["manifest_kernel"]["ins"][1]["shape"] = [256, 32]
  with pytest.raises(AdapterLayoutError) as e3:
    verify_adapter_package_consistency(
      contracts, binding_doc=b_stride, task=prog.entry, package_view=pkg_view
    )
  assert e3.value.code == "ADAPTER_WRONG_STRIDE"

  # 4. Declaration mismatch on MOVE frame_offset (identical bytes)
  p_decl = copy.deepcopy(pkg_view)
  p_decl["binding_manifest"]["kernels"][0]["setup_policy"]["actions"][0]["frame_offset"] = 8192
  with pytest.raises(AdapterLayoutError) as e4:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_decl
    )
  assert e4.value.code == "ADAPTER_DECLARATION_MISMATCH"

  # 5. Tail mask mismatch on chains[0].m_mask (identical bytes)
  p_mask = copy.deepcopy(pkg_view)
  p_mask["binding_manifest"]["kernels"][0]["setup_policy"]["chains"][0]["m_mask"] = 0x0FFF
  with pytest.raises(AdapterLayoutError) as e5:
    verify_adapter_package_consistency(
      contracts, binding_doc=binding_doc, task=prog.entry, package_view=p_mask
    )
  assert e5.value.code == "ADAPTER_TAIL_MASK_MISMATCH"


def test_ex3_kloop_hand_edited_preload_pc_rejected(tmp_path: Path) -> None:
  """Traceability counterexample `hand_edited_preload_pc` (dual authority AND shifted explicit bounds)."""
  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  cfg = _cfg_n4()

  # First build cleanly to learn exact derived bounds
  clean_out = tmp_path / "clean"
  cu_kernel_build.build(binding_doc, cfg, clean_out)
  clean_pol = json.loads((clean_out / "A/package.json").read_text(encoding="utf-8"))["binding_manifest"][
    "kernels"
  ][0]["setup_policy"]

  # Case A: Dual authority — hand-edited explicit load_a_begin/end alongside ELF __cn_load_* markers
  dual_doc = copy.deepcopy(binding_doc)
  dual_doc["manifest_kernel"]["setup_policy"]["chains"][0]["load_a_begin"] = clean_pol["chains"][0][
    "load_a_begin"
  ]
  dual_doc["manifest_kernel"]["setup_policy"]["chains"][0]["load_a_end"] = clean_pol["chains"][0][
    "load_a_end"
  ]
  with pytest.raises(cu_kernel_build.BuildError, match=r"dual authority") as exc_dual:
    cu_kernel_build.build(dual_doc, cfg, tmp_path / "dual_auth")
  assert exc_dual.value.code == "CU_PRELOAD_PC"

  # Case B: Stripped markers + shifted hand-edited load_a_begin (+4, still non-empty vle16.v span)
  # -> passes cu_kernel_build empty-span check and is rejected by cu_progress / cu_operand proof!
  asm_src = (H / "kernels/library/cu/cu_n4_matmul_kloop.S").read_text(encoding="utf-8")
  stripped_asm = (
    "\n".join(ln for ln in asm_src.splitlines() if not re.search(r"__cn_load_[ab]_(begin|end)_[01]", ln))
    + "\n"
  )
  mlir_src = (H / "kernels/library/cu/cu_n4_matmul_kloop.mlir").read_text(encoding="utf-8")
  tmp_stem = "_tmp_ex3_hand_pc_neg"
  shifted_doc = copy.deepcopy(binding_doc)
  shifted_doc["kernel"] = tmp_stem
  shifted_doc["assembly"] = tmp_stem
  for c_idx in (0, 1):
    for side in ("a", "b"):
      shifted_doc["manifest_kernel"]["setup_policy"]["chains"][c_idx][f"load_{side}_begin"] = clean_pol[
        "chains"
      ][c_idx][f"load_{side}_begin"]
      shifted_doc["manifest_kernel"]["setup_policy"]["chains"][c_idx][f"load_{side}_end"] = clean_pol[
        "chains"
      ][c_idx][f"load_{side}_end"]
  # Shift load_a_begin of chain 0 by +4 so first A0 vle16.v falls outside the preload PC span!
  shifted_doc["manifest_kernel"]["setup_policy"]["chains"][0]["load_a_begin"] += 4
  with pytest.raises(cu_kernel_build.BuildError) as exc_shift:
    _build_custom_v4_release(tmp_path, tmp_stem, mlir_src, stripped_asm, shifted_doc, 4)
  assert exc_shift.value.code in ("CU_OPERAND_LOAD", "CU_OPERAND_ROW", "CU_OPERAND_SOURCE", "CU_PRELOAD_PC")


def test_ex3_kloop_slot_b_preload_pc_mismatch_rejected(tmp_path: Path) -> None:
  """Traceability counterexample `slot_b_preload_pc_mismatch`: drifted Slot B load_a_begin rejected."""
  from types import SimpleNamespace

  binding_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_kloop.yaml").read_bytes())
  out = tmp_path / "rel"
  cu_kernel_build.build(binding_doc, _cfg_n4(), out)

  pkgs = {}
  for slot in ("A", "B"):
    pkgs[slot] = SimpleNamespace(
      elf=(out / slot / "image.elf").read_bytes(),
      view=json.loads((out / slot / "package.json").read_text(encoding="utf-8")),
    )
  fake_launch: Any = SimpleNamespace(program=SimpleNamespace(release=SimpleNamespace(packages=pkgs)))

  # Clean release passes
  info = verify_preload_slot_markers(fake_launch)
  assert info["A"]["text_base"] == 0x0 and info["B"]["text_base"] == 0x1000

  # Mutate Slot B's load_a_begin by +4 -> rejected with FAIL at exact slot B mismatch!
  pkgs["B"].view["binding_manifest"]["kernels"][0]["setup_policy"]["chains"][0]["load_a_begin"] += 4
  with pytest.raises(CaptureError, match=r"slot B chain 0 side a: preload PC bounds") as exc:
    verify_preload_slot_markers(fake_launch)
  assert exc.value.verdict == "FAIL"


def test_ex3_kloop_logical_oracle_vs_adapter_roundtrip_16x32x256() -> None:
  (a0, b0), (a1, b1) = _ex3_dual_inputs()
  pa0 = pack_a(a0, m=16, k=256, tensor_name="A0")
  pb0 = pack_b(b0, k=256, n=32, tensor_name="B0")
  assert pa0.counts_toward_dut_cycles is False and pb0.counts_toward_dut_cycles is False
  assert len(pa0.physical_bytes) == 8192 and len(pb0.physical_bytes) == 16384
  assert unpack_a(pa0.physical_bytes, m=16, k=256).logical_bytes == a0
  assert unpack_b(pb0.physical_bytes, k=256, n=32).logical_bytes == b0

  tk_sched = (2,) * 128
  led0, led1 = OracleLedger(), OracleLedger()
  y0 = eval_logical_matmul_bf16(a0, b0, m=16, n=32, k=256, tk_schedule=tk_sched, ledger=led0)
  y1 = eval_logical_matmul_bf16(a1, b1, m=16, n=32, k=256, tk_schedule=tk_sched, ledger=led1)
  assert led0.vme_flags == FLAG_OF and led0.rvv_flags == 0
  assert led1.vme_flags == 0 and led1.rvv_flags == FLAG_NX
  assert y0 != y1
  assert unpack_y(pack_y(y0, m=16, n=32).physical_bytes, m=16, n=32).logical_bytes == y0
  assert unpack_y(pack_y(y1, m=16, n=32).physical_bytes, m=16, n=32).logical_bytes == y1
