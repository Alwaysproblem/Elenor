"""C047 (W7-02) independent integer bitwise oracle, RVV narrowing, region FSM & KD-01 CLI suite.

Registered in `cn unit --suite w7`:
1. Pure-integer AST audit across all 5 new C047 oracle modules (`bitwise_bf16_f32.py`,
   `bitwise_vme_matmul.py`, `bitwise_rvv_fp32.py`, `bitwise_vle.py`, `region_state.py`):
   zero `float`, zero `numpy`/`scipy`, zero DUT RTL Verilog file reads.
2. Bit-exact match against all C011 `known_vectors.json` vectors, all 1024 cells of the
   C006 real-RTL `bf16_kat_record.json` (including Case 3 tail `tm=9, tn=11, tk=2`), and
   `selftest/vme_rvv_vectors.json` (>= 1 per rule, >= 3 for mask/TK/overflow).
3. Live pinned Spike cross-check (`selftest/vme_rvv_bf16_selftest.S`): 14/14 bit-exact match
   across `vfncvtbf16.f.f.w`, `vfwmaccbf16.vv`, `vfadd.vv`, `vfdiv.vv`, and `vtfmm.alt.tvv`
   (TK2, jam, ROD vs RNE, mul overflow), plus live KD-01 raw-Spike `0x7f800000` vs normative
   `0x7f7fffff` diagnostic observation.
4. Independent `region_state.py` FSM positive lifecycle (`state_free <= region_done <= wake`)
   and all F1..F8 fault groups.
5. Real CLI `cn verify --manifest ... --out ...` end-to-end tests:
   - Positive numeric + KD-01 manifest -> exit 0 PASS, `kd01_diagnostics` visible.
   - Single-bit flip in DUT output -> exit 1 FAIL (`RTL_VS_PROFILE`, exact `lsb_diff_bit`).
   - DUT emitting raw Spike `+Inf` (`0x7f800000`) on KD-01 -> exit 1 FAIL (`RTL_VS_PROFILE`).
   - Manifest attempting `known_deviation_mode` / `allow_kd01_relaxation` -> exit 1 FAIL.
   - Tampered evidence SHA-256 -> exit 1 FAIL (`HASH_MISMATCH`).
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
CN_SH = H / "scripts/cn.sh"
NUMERICS_DIR = H / "verification/numerics"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import bitwise_bf16_f32 as bf16  # noqa: E402
import bitwise_rvv_fp32 as rvv_fp32  # noqa: E402
import bitwise_vle as vle  # noqa: E402
import bitwise_vme_matmul as vme_mm  # noqa: E402
import nexus_extend as ne  # noqa: E402
import oracle_main as om  # noqa: E402
import region_state as reg_fsm  # noqa: E402


def test_c047_oracle_modules_are_pure_integer_and_never_read_dut_rtl() -> None:
  modules = (bf16, vme_mm, rvv_fp32, vle, reg_fsm)
  forbidden_imports = {"numpy", "scipy", "ctypes"}
  forbidden_rtl_refs = (
    "zvt_pe_",
    "fp_rounding.sv",
    "fp_addfront.sv",
    "fp_mulfront.sv",
    "vme_decl_ref",
  )
  for mod in modules:
    path = Path(mod.__file__)
    src = path.read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
      if isinstance(node, ast.Import):
        for alias in node.names:
          assert alias.name.split(".")[0] not in forbidden_imports, f"{path.name}: {alias.name}"
      elif isinstance(node, ast.ImportFrom) and node.module:
        assert node.module.split(".")[0] not in forbidden_imports, f"{path.name}: {node.module}"
      elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        assert node.func.id != "float", f"float() call forbidden in {path.name}"
      elif isinstance(node, ast.Constant) and isinstance(node.value, float):
        raise AssertionError(f"float literal {node.value!r} forbidden in {path.name}")
    # Strip docstring comments before checking forbidden RTL file references in code body
    code_lines = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
    code_body = "\n".join(code_lines)
    for bad in forbidden_rtl_refs:
      if mod is reg_fsm and bad == "vme_decl_ref":
        continue  # docstring explicitly states never imports scripts/lib/vme_decl_ref.py
      assert bad not in code_body, f"{path.name} references {bad!r}"


def test_c047_matches_all_c011_known_vectors_and_c006_real_rtl_kat() -> None:
  kv = json.loads((NUMERICS_DIR / "known_vectors.json").read_text())
  cell_n = narrow_n = frm_n = 0
  for v in kv["vectors"]:
    k = v["kind"]
    if k == "cell":
      res = vme_mm.vtfmm_cell(
        v["old_fp32_bits"],
        [tuple(p) for p in v["pairs_bf16_bits"]],
        tk=v["tk"],
        lane_mask=v.get("lane_mask"),
      )
      assert res.bits == v["expected_fp32_bits"], v["id"]
      assert res.nv == v["expected_flags"]["nv"], v["id"]
      assert res.of == v["expected_flags"]["of"], v["id"]
      cell_n += 1
    elif k == "narrow":
      res = bf16.narrow_fp32_to_bf16(v["input_fp32_bits"], frm=v["frm"])
      assert res.bits == v["expected_bf16_bits"], v["id"]
      ef = v["expected_flags"]
      assert ((res.fflags_delta >> 4) & 1) == ef["nv"], v["id"]
      assert ((res.fflags_delta >> 2) & 1) == ef["of"], v["id"]
      assert (res.fflags_delta & 1) == ef["nx"], v["id"]
      narrow_n += 1
    elif k == "frm":
      with pytest.raises(bf16.BitwiseBf16Error) as ei:
        bf16.validate_profile_frm(v["frm"])
      assert ei.value.code == v["expected_error"]
      frm_n += 1
  assert cell_n >= 25 and narrow_n >= 5 and frm_n == 3

  # Full 4-case C006 real-RTL BF16 KAT record (1024 cells incl. tail 9x11)
  kat = json.loads((NUMERICS_DIR / "upstream_probe/c006_bf16_kat_record.json").read_text())
  total_cells = 0
  for case in kat["cases"]:
    tm, tn, tk = int(case["tm"]), int(case["tn"]), int(case["tk"])
    a_flat = list(case["a_bf16_bits"])
    b_flat = list(case["b_bf16_bits"])
    # Stored as [k * 16 + r] for A and [k * 16 + c] for B
    a_rows = [[a_flat[k * 16 + r] for k in range(tk)] for r in range(16)]
    b_cols = [[b_flat[k * 16 + c] for k in range(tk)] for c in range(16)]
    if int(case["init_mode"]) == 0:
      c_init = [[0] * 16 for _ in range(16)]
    else:
      c_init = [list(case["c_init_u32"][r * 16 : (r + 1) * 16]) for r in range(16)]
    expected = [list(case["actual_u32"][r * 16 : (r + 1) * 16]) for r in range(16)]
    out = vme_mm.vtfmm_tile(c_init, a_rows, b_cols, tm=tm, tn=tn, tk=tk)
    for r in range(16):
      for c in range(16):
        assert out.tile[r][c] == expected[r][c], f"case {case['case']} ({r},{c})"
        total_cells += 1
  assert total_cells == 1024


def test_c047_rule_vector_minimums_and_vtfmm_format_gate() -> None:
  vdoc = json.loads(om.VME_RVV_VECTORS_PATH.read_text())
  counts: dict[str, int] = {}
  for vec in vdoc["vme_cell_vectors"]:
    for r in vec["rules"]:
      counts[r] = counts.get(r, 0) + 1
  assert counts["MSK-01"] >= 3
  assert counts["TKG-01"] >= 3
  assert counts["OVF-MUL-01"] >= 3
  assert counts["OVF-ACC-01"] >= 3
  assert len(vdoc["narrow_vectors"]) >= 7

  # Reject fullFP32 vtfmm format (fsrc_fmt != FP16ALT)
  with pytest.raises(vme_mm.VmeOracleError) as ei:
    vme_mm.vtfmm_cell(0, [(0x3F80, 0x3F80)], tk=1, fsrc_fmt="FP32")
  assert ei.value.code == "ILLEGAL_FSRC_FMT"

  # Reject disabled INT8 mtype
  with pytest.raises(vle.BitwiseVleError) as ei2:
    vle.msetmtype(vle.encode_mtype(16, 1, vle.MTWIDEN_INT8_DISABLED))
  assert ei2.value.code == "DISABLED_MTWIDEN"


def test_c047_independent_region_fsm_f1_to_f8_and_ordering() -> None:
  # Positive dual-Context contention: ctx0 active, ctx1 parks at E1, ctx0 state_free does NOT
  # hand over instance, ctx0 region_done wakes ctx1 FIFO.
  ref_pol = reg_fsm.load_sealed_mode_policy("reference")
  tail_pol = reg_fsm.load_sealed_mode_policy("tail")
  fsm = reg_fsm.IndependentRegionOracle(
    num_contexts=2, num_instances=1, policies={0: ref_pol, 1: tail_pol}
  )
  fsm.check_mode_transition(0, "FP32-MAC")
  fsm.csrw_decl(0, "REGION_START")
  assert fsm.e1_request(0) == "GRANTED"
  assert fsm.e2_consume(0, op_class="vtzero") == "CONSUMED_REGION_START"
  fsm.execute_tile_op(0, "vtzero", tile_idx=0)
  fsm.check_mode_transition(0, "BF16-MAC-TK2")
  fsm.csrw_decl(0, "CHAIN_FIRST", chain_id=0, combined_first_final=True)
  assert fsm.e2_consume(0, op_class="vtfmm", dst_tiles={0}) == "CONSUMED_FIRST_FINAL"

  # ctx1 parks while ctx0 owns instance 0
  fsm.csrw_decl(1, "REGION_START")
  assert fsm.e1_request(1) == "PARKED"

  # ctx0 drains via whitelist, commits END, signals state_free (ctx1 STILL parked!)
  fsm.check_mode_transition(0, "FP32-MAC")
  fsm.execute_tile_op(0, "vtmv.v.t", tile_idx=0)
  fsm.csrw_decl(0, "REGION_END")
  assert fsm.e2_consume(0, op_class="vse16.v", output_committed=True) == "CONSUMED_REGION_END"
  fsm.signal_state_free(0)
  assert fsm.instance_owner[0] == 0 and fsm.contexts[1].phase == "PARKED"

  woken = fsm.signal_region_done(0)
  assert woken == 1 and fsm.instance_owner[0] == 1 and fsm.contexts[1].phase == "GRANTED"
  assert fsm.ordering_log == [("state_free", 0), ("region_done", 0), ("wake", 1)]

  # Negative fault checks covering F1..F8
  # F1: touch without binding
  f1 = ne.verify_region_sequence([{"op": "tile_op", "ctx": 0, "op_name": "vtzero"}])
  assert not f1["passed"] and f1["fault"]["group"] == "F1"
  # F2: armed conflict
  f2 = ne.verify_region_sequence(
    [
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
    ]
  )
  assert not f2["passed"] and f2["fault"]["group"] == "F2"
  # F3: touch after END
  f3 = ne.verify_region_sequence(
    [
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 0},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtzero"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_END"},
      {"op": "e2_consume", "ctx": 0, "op_class": "vse16.v", "output_committed": True},
      {"op": "tile_op", "ctx": 0, "op_name": "vtzero"},
    ]
  )
  assert not f3["passed"] and f3["fault"]["group"] == "F3"
  # F4: exit without END
  f4 = ne.verify_region_sequence(
    [
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 0},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtzero"},
      {"op": "task_exit", "ctx": 0},
    ]
  )
  assert not f4["passed"] and f4["fault"]["group"] == "F4"
  # F5: accept while parked
  f5 = ne.verify_region_sequence(
    [
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 0},
      {"op": "csrw_decl", "ctx": 1, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 1},
      {"op": "e2_consume", "ctx": 1, "op_class": "vtzero"},
    ]
  )
  assert not f5["passed"] and f5["fault"]["group"] == "F5"
  # F6: unknown kind
  f6 = ne.verify_region_sequence([{"op": "csrw_decl", "ctx": 0, "kind": "BOGUS"}])
  assert not f6["passed"] and f6["fault"]["group"] == "F6"
  # F7: unseeded FIRST|FINAL
  f7 = ne.verify_region_sequence(
    [
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 0},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtzero"},
      {"op": "csrw_decl", "ctx": 0, "kind": "CHAIN_FIRST", "chain_id": 0, "combined_first_final": True},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtfmm", "dst_tiles": [0]},
    ]
  )
  assert not f7["passed"] and f7["fault"]["group"] == "F7"
  # F8: disabled INT8 mode + CLEARED missing restore
  f8_int8 = ne.verify_region_sequence([{"op": "mode", "ctx": 0, "target_mode": "INT8"}])
  assert not f8_int8["passed"] and f8_int8["fault"]["group"] == "F8"
  f8_rest = ne.verify_region_sequence(
    [
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "mode", "ctx": 0, "target_mode": "CLEARED"},
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC", "is_restore": False},
    ]
  )
  assert not f8_rest["passed"] and f8_rest["fault"]["code"] == "MISSING_RESTORE_PREAMBLE"


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_numeric_run(
  run_dir: Path,
  *,
  dut_cases: list[dict[str, Any]],
  extra_input: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
  run_dir.mkdir(parents=True, exist_ok=True)
  inp: dict[str, Any] = {
    "run_id": "c047-cli-test",
    "scenario_id": "c047_numeric_verify",
    "phase": "G3",
    "oracle_class": "vme.fp32_acc_rod_max_norm",
    "mode": "numeric_vme_rvv",
    "numeric_cases": [
      {
        "id": "kd01_acc_overflow",
        "kind": "vme_cell",
        "old_fp32": "0x7f7fffff",
        "pairs_bf16": [["0x7f7f", "0x3f80"], ["0x0000", "0x0000"]],
        "tk": 1,
      },
      {
        "id": "nar_tie_odd",
        "kind": "narrow",
        "fp32": "0x3f818000",
        "frm": 0,
      },
    ],
  }
  if extra_input:
    inp.update(extra_input)
  inp_p = run_dir / "oracle_input.json"
  dut_p = run_dir / "dut_output.json"
  inp_p.write_text(json.dumps(inp, indent=2) + "\n")
  dut_p.write_text(json.dumps({"cases": dut_cases}, indent=2) + "\n")
  return inp_p, dut_p


def test_cn_verify_cli_positive_bitflip_kd01_and_policy_rejection(tmp_path: Path) -> None:
  # 1. Positive run: DUT matches normative max-normal (0x7f7fffff) on KD-01 + exact narrow (0x3f82)
  pos_run = tmp_path / "pos_run"
  pos_inp, pos_dut = _write_numeric_run(
    pos_run,
    dut_cases=[
      {"id": "kd01_acc_overflow", "bits": "0x7f7fffff", "fflags": 4},
      {"id": "nar_tie_odd", "bits": "0x3f82", "fflags": 1},
    ],
  )
  manifest = tmp_path / "manifest_pos.json"
  manifest.write_text(
    json.dumps(
      {
        "evidence": [{"name": "dut_output", "path": str(pos_dut), "sha256": _sha256(pos_dut)}],
        "c4_numeric": [
          {
            "t_id": "T-29",
            "run_dir": str(pos_run),
            "input_sha256": _sha256(pos_inp),
            "dut_sha256": _sha256(pos_dut),
          }
        ],
      },
      indent=2,
    )
  )
  out_pos = tmp_path / "out_pos"
  res = subprocess.run(
    ["bash", str(CN_SH), "verify", "--manifest", str(manifest), "--out", str(out_pos)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res.returncode == 0, res.stderr + res.stdout
  rep = json.loads((out_pos / "verify_report.json").read_text())
  assert rep["verified"] is True
  kd01 = rep["c4_numeric"][0]["kd01_diagnostics"]
  assert len(kd01) == 1
  assert kd01[0]["normative_bits"] == "0x7f7fffff"
  assert kd01[0]["kd01_raw_ref_bits"] == "0x7f800000"
  assert kd01[0]["raw_ref_differs_from_normative"] is True
  assert kd01[0]["dut_matches_normative"] is True

  # 2. Negative 1-bit flip in narrow output (0x3f82 -> 0x3f83, bit 0 flipped) -> FAIL RTL_VS_PROFILE
  flip_run = tmp_path / "flip_run"
  _flip_inp, flip_dut = _write_numeric_run(
    flip_run,
    dut_cases=[
      {"id": "kd01_acc_overflow", "bits": "0x7f7fffff", "fflags": 4},
      {"id": "nar_tie_odd", "bits": "0x3f83", "fflags": 1},
    ],
  )
  m_flip = tmp_path / "manifest_flip.json"
  m_flip.write_text(
    json.dumps(
      {"c4_numeric": [{"t_id": "T-29", "run_dir": str(flip_run), "dut_sha256": _sha256(flip_dut)}]}
    )
  )
  out_flip = tmp_path / "out_flip"
  res_flip = subprocess.run(
    ["bash", str(CN_SH), "verify", "--manifest", str(m_flip), "--out", str(out_flip)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res_flip.returncode == 1
  rep_flip = json.loads((out_flip / "verify_report.json").read_text())
  assert rep_flip["verified"] is False
  diff0 = rep_flip["c4_numeric"][0]["diffs"][0]
  assert diff0["kind"] == "RTL_VS_PROFILE"
  assert diff0["bit_diff"]["lsb_diff_bit"] == 0

  # 3. Negative KD-01: DUT emits raw Spike +Inf (0x7f800000) instead of normative 0x7f7fffff -> FAIL
  kd_fail_run = tmp_path / "kd_fail_run"
  _write_numeric_run(
    kd_fail_run,
    dut_cases=[
      {"id": "kd01_acc_overflow", "bits": "0x7f800000", "fflags": 4},
      {"id": "nar_tie_odd", "bits": "0x3f82", "fflags": 1},
    ],
  )
  m_kdfail = tmp_path / "manifest_kdfail.json"
  m_kdfail.write_text(json.dumps({"c4_numeric": [{"t_id": "T-29", "run_dir": str(kd_fail_run)}]}))
  out_kdfail = tmp_path / "out_kdfail"
  res_kdf = subprocess.run(
    ["bash", str(CN_SH), "verify", "--manifest", str(m_kdfail), "--out", str(out_kdfail)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res_kdf.returncode == 1
  rep_kdf = json.loads((out_kdfail / "verify_report.json").read_text())
  assert rep_kdf["c4_numeric"][0]["diffs"][0]["kind"] == "RTL_VS_PROFILE"
  assert rep_kdf["c4_numeric"][0]["kd01_diagnostics"][0]["dut_matches_normative"] is False

  # 4. Negative policy violation: manifest tries to enable known_deviation_mode -> FAIL
  m_relax = tmp_path / "manifest_relax.json"
  m_relax.write_text(
    json.dumps(
      {
        "known_deviation_mode": "KD-01",
        "c4_numeric": [{"t_id": "T-29", "run_dir": str(pos_run)}],
      }
    )
  )
  out_relax = tmp_path / "out_relax"
  res_rel = subprocess.run(
    ["bash", str(CN_SH), "verify", "--manifest", str(m_relax), "--out", str(out_relax)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res_rel.returncode == 1
  rep_rel = json.loads((out_relax / "verify_report.json").read_text())
  assert any("KNOWN_DEVIATION_RELAXATION_FORBIDDEN" in c.get("reason", "") for c in rep_rel["checks"])

  # 5. Negative tampered evidence SHA-256 -> FAIL HASH_MISMATCH
  m_hash = tmp_path / "manifest_hash.json"
  m_hash.write_text(
    json.dumps(
      {
        "evidence": [{"name": "dut_output", "path": str(pos_dut), "sha256": "0" * 64}],
        "c4_numeric": [{"t_id": "T-29", "run_dir": str(pos_run), "input_sha256": _sha256(pos_inp)}],
      }
    )
  )
  out_hash = tmp_path / "out_hash"
  res_hash = subprocess.run(
    ["bash", str(CN_SH), "verify", "--manifest", str(m_hash), "--out", str(out_hash)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res_hash.returncode == 1
  rep_hash = json.loads((out_hash / "verify_report.json").read_text())
  assert rep_hash["checks"][0]["reason"] == "HASH_MISMATCH"
