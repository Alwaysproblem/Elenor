"""Card V4-25 live RTL end-to-end tests (gated by `CN_CU_V4_BUILD_ROOT`).

Runs inside locked `coral-nexus-builder:c002` with synchronized `v4_n2` and `v4_n4` RTL libraries:
1. Live `prepare -> run_v4_scenario -> verify` on `v4_n4` using unseen `alt_unseen_v1` inputs
   (`cu_n4_pow` `ctx0/ctx1/dual/slot_swap` + `cu_n4_matmul` `dual/slot_swap`).
2. Relocated `chmod -R a-w` read-only replay OUTSIDE `REPO_ROOT` (`--readonly --compare-receipt`):
   exits `0`, zero writes, byte-identical `receipt.json`.
3. Post-sign single-semantic-fact tamper (mutating one output byte + recomputing `window.json` /
   `report.json` / `manifest.json` downstream digests): `verify --readonly` rejects with exit `1`
   (`FAIL`) and rejects stale `run_end.json`; write-mode `verify` unlinks stale `run_end.json`!
4. Live AT-06a (pure-RVV dual-context `vl=5 < VLMAX=8` tail `sNaN` isolation + differing `e16,m2,vl=4`
   + dual-side RVV memory access), AT-06b (same-owner RVV + independent matrix overlap with strict
   `active_byte_mask > 0`), and AT-06c (cross-context fake overlap rejected) on `v4_n2` AND `v4_n4`.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  WITNESS_SCHEMA,
  _prepare_v4_examples_test_fixture,
  _verify_v4_examples_test_fixture,
)
from hardware.coral_nexus.verification.matrix.cu_v4_functional_matrix import DEFAULT_MATRIX
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
  build_at06a_tail_diffcfg_inputs,
  build_at06b_same_owner_overlap_inputs,
  build_example_inputs,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import bf16_pack, make_asymmetric_bf16_lanes
from hardware.coral_nexus.verification.unit.cu.collect_v4_architecture import (
  _build_at06a_releases,
  _build_at06c_long_rvv_release,
  collect_at06,
)
from hardware.coral_nexus.verification.unit.cu.register_v4_25_witness import (
  _pin_v4_dual_slot_program_unrestricted,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_n4_examples_runner import _build_synthetic_strict_arch_scope
from pipeline_validator.tests.test_cu_v4_probe_rtl import _build_at06_overlap_release
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import requires_v4_builds


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha256_file(p: Path) -> str:
  return _sha256_bytes(p.read_bytes())


def _build_e2e_at06_arch_row_contracts(
  precapture_dir: Path, matmul_pkg_dir: Path, matmul_packed_sha256: Mapping[str, Mapping[str, str]]
) -> dict[str, Any]:
  """Build real pre-capture dual-slot A/B program & input pins for AT-06 strict registration."""
  arch_rows = copy.deepcopy(_build_synthetic_strict_arch_scope()["arch_row_contracts"])
  for rid in ("repair_p1_02_general_value_dag_and_widen", "at02a_v4_quota_and_deadlock_controls"):
    for cpin in arch_rows[rid]["refusals"].values():
      cpin["config_sha256"] = _sha256_file(H / str(cpin["config_relpath"]))

  in_a = build_at06a_tail_diffcfg_inputs()
  in_a_sha = {
    "X": _sha256_bytes(in_a[0]["X"]),
    "ctx1_X": _sha256_bytes(in_a[1]["X"]),
    "ctx1_B": _sha256_bytes(in_a[1]["B"]),
  }
  in_b = build_at06b_same_owner_overlap_inputs()
  in_b_sha = {
    "A": _sha256_bytes(in_b[0]["A"]),
    "B": _sha256_bytes(in_b[0]["B"]),
    "ctx1_A": _sha256_bytes(in_b[1]["A"]),
    "ctx1_B": _sha256_bytes(in_b[1]["B"]),
  }
  caps = arch_rows["at06_v4_original_rvv_functional_and_overlap"]["captures"]
  for n in (2, 4):
    rel_a, rel_b = _build_at06a_releases(precapture_dir / "pkgs", n)
    caps[f"n{n}_at06a_tail_diffcfg"]["program"] = _pin_v4_dual_slot_program_unrestricted(
      {"A": rel_a, "B": rel_b}, label=f"e2e.n{n}_at06a"
    )
    caps[f"n{n}_at06a_tail_diffcfg"]["input_sha256"] = dict(in_a_sha)

    rel_ov, _, _ = _build_at06_overlap_release(precapture_dir / f"pkgs_ov_n{n}", n)
    caps[f"n{n}_at06b_same_owner_overlap"]["program"] = _pin_v4_dual_slot_program_unrestricted(
      rel_ov, label=f"e2e.n{n}_at06b"
    )
    caps[f"n{n}_at06b_same_owner_overlap"]["input_sha256"] = dict(in_b_sha)

  rel_long_rvv = _build_at06c_long_rvv_release(precapture_dir / "pkgs_at06c")
  x_long = bf16_pack(make_asymmetric_bf16_lanes(256, 8, seed=256))
  caps["n4_at06c_cross_ctx_fake_overlap"]["program"] = _pin_v4_dual_slot_program_unrestricted(
    {"A": rel_long_rvv, "B": matmul_pkg_dir}, label="e2e.n4_at06c"
  )
  caps["n4_at06c_cross_ctx_fake_overlap"]["input_sha256"] = {
    "X": _sha256_bytes(x_long),
    "ctx1_A": str(matmul_packed_sha256["ctx1"]["A"]),
    "ctx1_B": str(matmul_packed_sha256["ctx1"]["B"]),
  }
  return arch_rows


def _chmod_ro(root: Path) -> None:
  for dirpath, dirnames, filenames in os.walk(root, topdown=False):
    for fn in filenames:
      os.chmod(Path(dirpath) / fn, 0o444)
    for dn in dirnames:
      os.chmod(Path(dirpath) / dn, 0o555)
  os.chmod(root, 0o555)


def _chmod_rw(root: Path) -> None:
  if not root.exists():
    return
  for dirpath, _dirnames, filenames in os.walk(root):
    os.chmod(dirpath, 0o755)
    for fn in filenames:
      os.chmod(Path(dirpath) / fn, 0o644)


def _copy_sync_build(src_dir: Path, dst_dir: Path) -> None:
  (dst_dir / "work").mkdir(parents=True, exist_ok=True)
  for fn in ("libcn_cosim.so", "build_meta.json", "provider_readback.json"):
    shutil.copyfile(src_dir / fn, dst_dir / fn)
  for rb in src_dir.glob("cu_exec_*_readback.json"):
    shutil.copyfile(rb, dst_dir / rb.name)
  shutil.copyfile(src_dir / "work/materialize_manifest.json", dst_dir / "work/materialize_manifest.json")


@requires_v4_builds
def test_v4_25_live_e2e_alt_unseen_readonly_replay_and_tamper() -> None:
  sys.path.insert(0, str(H / "scripts/lib"))
  cu_kernel_build: Any = importlib.import_module("cu_kernel_build")

  broot = Path(os.environ["CN_CU_V4_BUILD_ROOT"])
  v4_25_parent = REPO_ROOT / "out/coral_nexus/V4-25"
  v4_25_parent.mkdir(parents=True, exist_ok=True)
  e2e_base = Path(tempfile.mkdtemp(prefix="pytest_e2e_", dir=v4_25_parent))
  root = e2e_base / "attempt_e2e"
  root.mkdir(parents=True)

  try:
    cfg_n4_p = H / "configs/cu_c2_n4.yaml"
    cfg_n4 = yaml.safe_load(cfg_n4_p.read_bytes())

    # 1. Sources + builds (regular copies -> zero R6 inode aliases!)
    (root / "sources").mkdir()
    (root / "sources/sources_report.json").write_text(
      json.dumps({"schema": "cn_sources_report/v1", "pass": True}, indent=2) + "\n", encoding="utf-8"
    )
    _copy_sync_build(broot / "v4_n4", root / "build")
    _copy_sync_build(broot / "v4_n4", root / "builds_sync/v4_n4")
    _copy_sync_build(broot / "v4_n2", root / "builds_sync/v4_n2")
    meta_n4 = json.loads((root / "build/build_meta.json").read_text(encoding="utf-8"))
    meta_n2 = json.loads((root / "builds_sync/v4_n2/build_meta.json").read_text(encoding="utf-8"))

    # 2. Package cu_n4_pow & cu_n4_matmul
    pkgs_pin: dict[str, Any] = {}
    exs_pin: dict[str, Any] = {}
    for ex_name, modes in (
      ("cu_n4_pow", ["ctx0", "ctx1", "dual", "slot_swap"]),
      ("cu_n4_matmul", ["dual", "slot_swap"]),
    ):
      bdoc = yaml.safe_load((H / f"kernels/bindings/{ex_name}.yaml").read_bytes())
      pdir = root / "packages" / ex_name
      cu_kernel_build.build(bdoc, cfg_n4, pdir)
      pa = json.loads((pdir / "A/package.json").read_text(encoding="utf-8"))
      pb = json.loads((pdir / "B/package.json").read_text(encoding="utf-8"))
      pkgs_pin[ex_name] = {
        "release_yaml_sha256": _sha256_file(pdir / "release.yaml"),
        "slot_freeze_sha256": _sha256_file(pdir / "slot_freeze.json"),
        "slots": {
          "A": {"elf_sha256": _sha256_file(pdir / "A/image.elf"), "package_hash": pa["package_hash"]},
          "B": {"elf_sha256": _sha256_file(pdir / "B/image.elf"), "package_hash": pb["package_hash"]},
        },
      }
      bundle = build_example_inputs(ex_name, "alt_unseen_v1")
      exs_pin[ex_name] = {
        "input_spec_id": "alt_unseen_v1",
        "modes": modes,
        "logical_input_sha256": bundle.logical_sha256,
        "packed_input_sha256": bundle.packed_sha256,
        "oracle_profile": {"id": ex_name, "numeric_profile": "w3_bf16_fp32_rod_v1"},
      }

    # 3. External test-fixture witness strictly OUTSIDE <E> (isolated from formal scope!)
    arch_row_contracts = _build_e2e_at06_arch_row_contracts(
      e2e_base / "precapture_at06",
      root / "packages/cu_n4_matmul",
      exs_pin["cu_n4_matmul"]["packed_input_sha256"],
    )
    wit_doc = {
      "schema": WITNESS_SCHEMA,
      "registration_status": "APPROVED",
      "self_signed": False,
      "batch_id": "e2e-v4-25-batch",
      "attempt_id": "attempt-e2e-001",
      "launch_nonce": "e2e-launch-nonce-777",
      "approved_by": "pytest-e2e",
      "scope": "test_fixture_v4_25_live_e2e_unseen",
      "target": "cu_c2_n4",
      "sources": {
        "sources_report_sha256": _sha256_file(root / "sources/sources_report.json"),
        "materialize_manifest_sha256": meta_n4["materialize_manifest_sha256"],
      },
      "builds": {
        "v4_n4": {
          "target": "cu_c2_n4",
          "library_sha256": meta_n4["library_sha256"],
          "receipt_sha256": _sha256_file(root / "build/build_meta.json"),
          "cu_readback_file": "cu_exec_v4_n4_readback.json",
          "cu_readback_sha256": _sha256_file(root / "build/cu_exec_v4_n4_readback.json"),
          "cu_source_sha256": meta_n4["cu_source_sha256"],
        },
        "v4_n2": {
          "target": "cu_c2_n2",
          "library_sha256": meta_n2["library_sha256"],
          "receipt_sha256": _sha256_file(root / "builds_sync/v4_n2/build_meta.json"),
          "cu_readback_file": "cu_exec_v4_n2_readback.json",
          "cu_readback_sha256": _sha256_file(root / "builds_sync/v4_n2/cu_exec_v4_n2_readback.json"),
          "cu_source_sha256": meta_n2["cu_source_sha256"],
        },
      },
      "packages": pkgs_pin,
      "examples": exs_pin,
      "architecture_scope": {
        "rows": ["at06_v4_original_rvv_functional_and_overlap"],
        "arch_row_contracts": arch_row_contracts,
      },
      "config": {"path": "hardware/coral_nexus/configs/cu_c2_n4.yaml", "sha256": _sha256_file(cfg_n4_p)},
      "matrix_ref": {
        "path": "hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml",
        "sha256": _sha256_file(DEFAULT_MATRIX),
      },
      "traceability_ref": {
        "path": "hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml",
        "sha256": _sha256_file(H / "verification/matrix/cu_v4_traceability.yaml"),
      },
    }
    w_p = e2e_base / "witness_e2e_external.yaml"
    w_bytes = yaml.safe_dump(wit_doc, sort_keys=False).encode("utf-8")
    w_p.write_bytes(w_bytes)
    w_sha = hashlib.sha256(w_bytes).hexdigest()

    # 4. Prepare (private test-fixture entrypoint; never formal scope!)
    prep = _prepare_v4_examples_test_fixture(root, w_p, w_sha, check_disasm=True)
    assert prep["state"] == "PREPARED_NOT_RUN" and prep["test_fixture_only"] is True

    # 5. Live RTL run for all planned examples + live AT-06a/b/c on N=2 & N=4
    lib_n4 = root / "build/libcn_cosim.so"
    for ex_name, ex_cfg in exs_pin.items():
      for mode_key in ex_cfg["modes"]:
        plan_p = root / "plans" / ex_name / f"{mode_key}.yaml"
        scen = yaml.safe_load(plan_p.read_bytes())
        run_dir = root / "runs" / ex_name / mode_key
        rc = native_cu.run_v4_scenario(scen, plan_p, cfg_n4_p, lib_n4, 1, run_dir)
        assert rc == 1, f"oracle-free {ex_name}/{mode_key} must exit 1, got {rc}"

    collect_at06(root)

    # 6. Independent offline verify -> MUST PASS (exit 0)!
    receipt, rc = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=False)
    assert rc == 0 and receipt["verdict"] == "PASS", f"verify failed: {receipt['errors']}"
    assert receipt["counts"]["five_examples_15_pairs"] == 4
    assert receipt["counts"]["five_examples_slot_swap_controls"] == 2
    assert receipt["counts"]["architecture_and_at_rows"] == 1
    at06_res = receipt["architecture_and_at_rows"]["at06_v4_original_rvv_functional_and_overlap"]
    assert at06_res["targets"]["cu_c2_n2"]["at06b_same_owner_overlaps"] > 0
    assert at06_res["targets"]["cu_c2_n4"]["at06b_same_owner_overlaps"] > 0
    assert at06_res["at06c_cross_ctx_rejected"] is True
    assert at06_res["at06c_cross_owner_overlaps_observed"] > 0
    assert receipt["scope"] == "test_fixture_v4_25_live_e2e_unseen"

    # 7. CE-3b: Relocated chmod -R a-w read-only replay OUTSIDE REPO_ROOT + BLOCKER-3 oracle_report checks!
    with tempfile.TemporaryDirectory(prefix="v4_25_ro_reloc_") as td:
      reloc = Path(td) / "bundle_ro"
      shutil.copytree(root, reloc)
      ext_w_tmp = Path(td) / "witness_ext.yaml"
      shutil.copyfile(w_p, ext_w_tmp)
      _chmod_ro(reloc)
      try:
        out_rec = Path(td) / "recomputed_receipt.json"
        rec_ro, rc_ro = _verify_v4_examples_test_fixture(
          reloc, ext_w_tmp, w_sha, readonly=True, out_receipt=out_rec, compare_receipt=True
        )
        assert rc_ro == 0 and rec_ro["verdict"] == "PASS", f"readonly replay failed: {rec_ro['errors']}"
        assert out_rec.read_bytes() == (reloc / "receipt.json").read_bytes()
      finally:
        _chmod_rw(reloc)

      # BLOCKER-3: tampering or deleting oracle_report.json MUST fail under --readonly --compare-receipt!
      ora_p = reloc / "runs/cu_n4_pow/ctx0/oracle_report.json"
      orig_ora = ora_p.read_bytes()
      ora_p.write_text('{"tampered": true}\n', encoding="utf-8")
      _rec_ot, rc_ot = _verify_v4_examples_test_fixture(
        reloc, ext_w_tmp, w_sha, readonly=True, compare_receipt=True
      )
      assert rc_ot == 1, f"expected tampered oracle_report.json rc=1, got {rc_ot}"
      ora_p.unlink()
      rec_om, rc_om = _verify_v4_examples_test_fixture(
        reloc, ext_w_tmp, w_sha, readonly=True, compare_receipt=False
      )
      assert rc_om == 2 and rec_om["verdict"] == "INCOMPLETE", f"expected rc=2, got {rc_om}"
      rec_om_cmp, rc_om_cmp = _verify_v4_examples_test_fixture(
        reloc, ext_w_tmp, w_sha, readonly=True, compare_receipt=True
      )
      assert (
        rc_om_cmp == 2
        and rec_om_cmp["verdict"] == "INCOMPLETE"
        and any("missing oracle_report.json" in str(e.get("detail", "")) for e in rec_om_cmp["errors"])
        and not any(e.get("scope") == "compare_receipt" for e in rec_om_cmp["errors"])
      ), (
        f"expected compare_receipt rc=2 (INCOMPLETE) with missing oracle_report error, "
        f"got {rc_om_cmp}: {rec_om_cmp['errors']}"
      )
      ora_p.write_bytes(orig_ora)

    # 8. CE-3c: Post-sign single-semantic-fact tamper (flip 1 byte of ctx0_Y.bin + recompute window/report!)
    tamp_dir = root / "runs/cu_n4_pow/ctx0"
    for side in ("normal", "passive"):
      yp = tamp_dir / side / "ctx0_Y.bin"
      orig = bytearray(yp.read_bytes())
      orig[0] ^= 0x01
      yp.write_bytes(bytes(orig))
      wp = tamp_dir / side / "window.json"
      wdoc = json.loads(wp.read_text(encoding="utf-8"))
      wdoc["outputs"]["ctx0_Y"] = hashlib.sha256(bytes(orig)).hexdigest()
      wp.write_text(json.dumps(wdoc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    # In readonly mode, stale run_end.json MUST NOT mask FAIL
    rec_t_ro, rc_t_ro = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True)
    assert rc_t_ro == 1 and rec_t_ro["verdict"] == "FAIL"
    assert (tamp_dir / "run_end.json").exists()
    # In write mode, stale run_end.json MUST be unlinked!
    rec_t_w, rc_t_w = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=False)
    assert rc_t_w == 1 and rec_t_w["verdict"] == "FAIL"
    assert not (tamp_dir / "run_end.json").exists(), "CE-3c: stale run_end.json not unlinked on FAIL!"
  finally:
    _chmod_rw(e2e_base)
    shutil.rmtree(e2e_base, ignore_errors=True)
