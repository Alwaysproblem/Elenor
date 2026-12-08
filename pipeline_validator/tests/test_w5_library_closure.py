"""C052 library-wide resource re-freeze, T-32 source-node mapping & collection closure (W5-02/03).

Card pass-condition mapping:
  family closure (15 compute x [full, tail] + G2 scalar) ......... test_cs1_reference_closes_all_families_and_defers_only_mfe_indexed
  full-collection round-trip, resource re-check & T-32 mapping ... test_full_collection_roundtrip_remeasurement_and_t32_source_node_mapping
  negative: deleted family / variant / scalar / false gather ..... test_negative_missing_family_or_variant_or_scalar_foundation_fails
  negative: manifest-injected capacity overflow & >4 KiB ELF ..... test_negative_capacity_exceeded_uses_manifest_injected_thresholds
  negative: T-32 source_node_map drift (hash/binding/symbol) ..... test_negative_source_node_mapping_drift_is_refused
  negative: same (program_id, version) different package_hash .... test_negative_same_program_id_version_different_manifest_hash_refused
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
BINDINGS = H / "kernels/bindings"
REF_YAML = BINDINGS / "cs1_reference.yaml"
CONFIG = H / "configs/cs1_c2.yaml"
LIB_DIR = H / "scripts/lib"

if str(LIB_DIR) not in sys.path:
  sys.path.insert(0, str(LIB_DIR))

import library_closure as lc  # noqa: E402
import rvv_kernel_build as rvv  # noqa: E402

from pipeline_validator.config import HardwareConfig  # noqa: E402
from pipeline_validator.cosim.program_prepare import load_program_release  # noqa: E402
from pipeline_validator.cosim.program_service import (  # noqa: E402
  ProgramImage,
  ProgramService,
  ProgramServiceError,
)
from pipeline_validator.package import binding_ir  # noqa: E402
from pipeline_validator.runtime.program_table import (  # noqa: E402
  ProgramResidencyManager,
  ResidencyError,
  ResidencyStorage,
)


def _cn_package(binding: Path, config: Path, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "bash",
      str(H / "scripts/cn.sh"),
      "package",
      "--binding",
      str(binding),
      "--config",
      str(config),
      "--out",
      str(out),
    ],
    capture_output=True,
    text=True,
    check=False,
  )


def _stage_mutated_collection(tmp_path: Path, mutated_doc: dict[str, Any], name: str = "mut") -> Path:
  """Place a mutated cs1_reference.yaml beside symlinks to the real binding YAMLs."""
  stage = tmp_path / name
  stage.mkdir(parents=True, exist_ok=True)
  for yml in BINDINGS.glob("*.yaml"):
    if yml.name == "cs1_reference.yaml":
      continue
    (stage / yml.name).symlink_to(yml)
  target = stage / "cs1_reference.yaml"
  target.write_text(yaml.safe_dump(mutated_doc, sort_keys=False), encoding="utf-8")
  return target


@pytest.fixture(scope="module")
def built_collection(tmp_path_factory: pytest.TempPathFactory) -> Path:
  """Build the full closed cs1_reference.yaml collection once via the real `cn package` CLI."""
  out = tmp_path_factory.mktemp("c052_collection") / "package"
  proc = _cn_package(REF_YAML, CONFIG, out)
  assert proc.returncode == 0, proc.stderr
  return out


# ----------------------------------------------------------------- positive closure checks
def test_cs1_reference_closes_all_families_and_defers_only_mfe_indexed() -> None:
  """All 15 G3 compute families x [full, tail] + G2 scalar foundation are closed in cs1_reference,
  while MFE indexed gather/scatter are explicitly deferred to C055/C056."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
  info = lc.validate_collection_manifest(REF_YAML, doc, cfg)

  assert len(info["frame_rows"]) == 30
  assert len(info["scalar_rows"]) == 1
  assert len(info["all_rows"]) == 31
  assert set(doc["required_families"]) == set(lc.G3_COMPUTE_FAMILIES)
  assert doc["variants"] == ["full", "tail"]
  assert [d["family"] for d in doc["deferred_families"]] == ["gather", "scatter"]
  assert all(d["owner_cards"] == ["C055", "C056"] for d in doc["deferred_families"])

  # Verify complete partition of W5 contract required_kernel_families
  contract_fams = set(binding_ir.contract()["binding_manifest"]["required_kernel_families"])
  active = set(lc.G3_RVV_FAMILIES) | {"matmul"}
  deferred = {d["family"] for d in doc["deferred_families"]}
  assert contract_fams == active | deferred
  assert not (active & deferred)


def test_full_collection_roundtrip_remeasurement_and_t32_source_node_mapping(
  built_collection: Path,
) -> None:
  """The real full-collection build re-measures all 62 ELFs, writes raw reports into --out only,
  matches cs1_reference slot_parameters & source_node_map, and passes 62-package round-trip."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  res_path = built_collection / "resource_verification_report.json"
  map_path = built_collection / "source_node_mapping_report.json"
  assert res_path.is_file() and map_path.is_file()

  # Reports stay strictly inside --out ($EVIDENCE), never inside the source tree
  assert not (BINDINGS / "resource_verification_report.json").exists()
  assert not (BINDINGS / "source_node_mapping_report.json").exists()

  res = json.loads(res_path.read_text(encoding="utf-8"))
  mp = json.loads(map_path.read_text(encoding="utf-8"))
  assert res["total_kernels"] == 31 and res["total_slot_packages"] == 62
  assert mp["total_source_nodes"] == 31
  assert res["measured_upper_bounds"] == doc["slot_parameters"]["library_upper_bounds"]
  assert res["cumulative_itcm_worst_pair_bytes"] <= doc["slot_parameters"]["itcm_bytes"]
  assert res["measured_upper_bounds"]["max_worst_case_bytes_on_one_bank"] <= (
    doc["slot_parameters"]["user_spm_per_bank"]
  )

  # Every single kernel's A & B slot package & ELF exist and match cs1_reference source_node_map
  by_sn = {row["source_node"]: row for row in mp["mappings"]}
  assert set(by_sn) == set(doc["source_node_map"])
  for sn, manifest_entry in doc["source_node_map"].items():
    kname = manifest_entry["kernel"]
    for slot in ("A", "B"):
      pkg = json.loads((built_collection / kname / slot / "package.json").read_text(encoding="utf-8"))
      assert pkg["package_hash"] == manifest_entry["slots"][slot]["package_hash"]
      assert pkg["image"]["bytes_sha256"] == manifest_entry["slots"][slot]["image_sha256"]
      assert pkg["binding_manifest"]["kernels"][0]["source_node"] == sn
    assert by_sn[sn]["binding_sha256"] == manifest_entry["binding_sha256"]

  # Every kernel's operand-aware static proof, disassembly audit, and R1 compiled reservation passed
  r1_kernels = {
    "softmax": (2944, 3072, 4096),
    "softmax_tail": (2944, 3072, 4096),
    "softmax_online": (2944, 3072, 4096),
    "softmax_online_tail": (2944, 3072, 4096),
    "scan_prefix": (2592, 3072, 4096),
    "scan_prefix_tail": (2592, 3072, 4096),
  }
  by_k = {row["kernel"]: row for row in res["kernels"]}
  for kname, (want_live, want_min, want_resv) in r1_kernels.items():
    krow = by_k[kname]
    rb = krow["resource_bounds"]
    bp = krow["bank_proof"]
    assert rb["frame_live_bytes_per_context"] == want_live
    assert bp["frame_min_aligned_bytes_per_context"] == want_min
    assert rb["frame_reservation_bytes_per_context"] == want_resv
    assert want_live < want_min < want_resv
    assert bp["worst_case_bytes_on_one_bank"] == 2 * want_resv
    freeze = json.loads((built_collection / kname / "slot_freeze.json").read_text(encoding="utf-8"))
    assert freeze["frame"]["reservation_bytes_per_context"] == want_resv
    assert freeze["frame"]["reserved_bytes_per_context"] == want_resv
    assert freeze["resource_manifest"]["frame_reservation_bytes"] == want_resv
    assert freeze["bank_capacity"]["frame_reservation_bytes_per_context"] == want_resv

  for krow in res["kernels"]:
    for slot in ("A", "B"):
      s = krow["slots"][slot]
      assert s["call_instructions"] == 0 and s["sp_or_ra_accesses"] == 0
      assert s["memory_ops_proven_a0_relative"] > 0
      assert s["static_data_bytes"] == 0 and s["stack_bytes"] == 0 and s["spill_bytes"] == 0
      assert s["disassembly_verified"] is True


# ----------------------------------------------------------------- negative 1: missing family / deferred abuse
@pytest.mark.parametrize(
  ("label", "mutate", "want_code"),
  [
    (
      "delete_softmax_family",
      lambda d: (
        d["required_families"].remove("softmax"),
        d.__setitem__("bindings", [r for r in d["bindings"] if r["family"] != "softmax"]),
        d["source_node_map"].pop("softmax_0"),
        d["source_node_map"].pop("softmax_tail_0"),
      ),
      "MISSING_FAMILY",
    ),
    (
      "delete_scan_tail_variant",
      lambda d: (
        d.__setitem__("bindings", [r for r in d["bindings"] if r["kernel"] != "scan_prefix_tail"]),
        d["source_node_map"].pop("scan_prefix_tail_0"),
      ),
      "MISSING_FAMILY",
    ),
    (
      "delete_scalar_foundation",
      lambda d: d["scalar_foundation"].__setitem__("bindings", []),
      "MISSING_FAMILY",
    ),
    (
      "drop_gather_from_deferred",
      lambda d: d.__setitem__(
        "deferred_families", [r for r in d["deferred_families"] if r["family"] != "gather"]
      ),
      "DEFERRED_BOUNDARY_MISMATCH",
    ),
  ],
)
def test_negative_missing_family_or_variant_or_scalar_foundation_fails(
  label: str, mutate: Any, want_code: str, tmp_path: Path
) -> None:
  """Deleting any compute family, variant, scalar foundation or deferred boundary causes `cn package`
  to fail with exit 1 and leave zero published packages."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  mutate(doc)
  mut_yaml = _stage_mutated_collection(tmp_path, doc, label)
  out = tmp_path / f"out_{label}"
  proc = _cn_package(mut_yaml, CONFIG, out)
  assert proc.returncode == 1 and want_code in proc.stderr, (label, proc.returncode, proc.stderr)
  assert not out.exists() or not list(out.rglob("package.json"))


# ----------------------------------------------------------------- negative 2: capacity overflow (injected & real ELF)
def test_negative_capacity_exceeded_uses_manifest_injected_thresholds(
  built_collection: Path, tmp_path: Path
) -> None:
  """Capacity checks consume manifest/config-injected thresholds (never hardcoded) and refuse both
  tightened slot/bank limits and a real >4096 B oversized assembled ELF."""
  base_doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  base_cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
  built_reports: dict[str, Any] = {
    r["kernel"]: {} for r in (*base_doc["bindings"], *base_doc["scalar_foundation"]["bindings"])
  }

  # 1. Tighten ITCM slot limit & cumulative 2-slot cap via injected manifest & config
  res_report = json.loads((built_collection / "resource_verification_report.json").read_text(encoding="utf-8"))
  tight_itcm_sp = copy.deepcopy(base_doc["slot_parameters"])
  tight_itcm_sp["itcm_bytes"] = 2048
  tight_itcm_sp["text_bytes_per_slot"] = 1024
  with pytest.raises(lc.MeasureError) as itcm_exc:
    lc.check_library_capacity(res_report["kernels"], tight_itcm_sp)
  assert itcm_exc.value.code == "TEXT_EXCEEDS_CAPACITY", itcm_exc.value

  tight_cum_sp = copy.deepcopy(base_doc["slot_parameters"])
  tight_cum_sp["itcm_bytes"] = 2560  # per-slot 4096 passes, cumulative 1412+1412=2824 > 2560 fails
  with pytest.raises(lc.MeasureError) as cum_exc:
    lc.check_library_capacity(res_report["kernels"], tight_cum_sp)
  assert cum_exc.value.code == "TEXT_EXCEEDS_CAPACITY", cum_exc.value

  tight_itcm_cfg = copy.deepcopy(base_cfg)
  tight_itcm_cfg["constraints"]["itcm_bytes"] = 2048
  sm_binding = yaml.safe_load((BINDINGS / "softmax_online_tail.yaml").read_text(encoding="utf-8"))
  sm_row = dict(rvv.row_for(sm_binding))
  sm_control = rvv.compile_control(sm_binding, sm_row)
  with pytest.raises(rvv.MeasureError) as sm_exc:
    rvv.measure(sm_binding, tight_itcm_cfg, sm_row, sm_control, tmp_path / "tight_itcm_measure")
  assert sm_exc.value.code == "LINK_SCRIPT_MISMATCH", sm_exc.value

  # 2. Tighten L1 user_spm_per_bank via injected manifest (8192 B < 10240 B qk_transpose)
  tight_bank_sp = copy.deepcopy(base_doc["slot_parameters"])
  tight_bank_sp["user_spm_per_bank"] = 8192
  with pytest.raises(lc.MeasureError) as bank_exc:
    lc.check_library_capacity(res_report["kernels"], tight_bank_sp)
  assert bank_exc.value.code == "BANK_CAPACITY", bank_exc.value

  # Inconsistent config bank geometry (user 8192 + reserved 2048 != 65536 B/bank) is also refused
  tight_bank_cfg = copy.deepcopy(base_cfg)
  tight_bank_cfg["constraints"]["user_spm_per_bank"] = 8192
  tight_bank_doc = copy.deepcopy(base_doc)
  tight_bank_doc["slot_parameters"]["user_spm_per_bank"] = 8192
  tight_bank_col = _stage_mutated_collection(tmp_path, tight_bank_doc, "tight_bank")
  with pytest.raises(lc.MeasureError) as geom_exc:
    lc.validate_collection_manifest(tight_bank_col, tight_bank_doc, tight_bank_cfg)
  assert geom_exc.value.code == "BANK_GEOMETRY_MISMATCH", geom_exc.value

  # 3. Tighten library_upper_bounds in slot_parameters -> UPPER_BOUND_MISMATCH end-to-end
  tight_ub_doc = copy.deepcopy(base_doc)
  tight_ub_doc["slot_parameters"]["library_upper_bounds"]["max_text_bytes"] = 1000
  tight_ub_col = _stage_mutated_collection(tmp_path, tight_ub_doc, "tight_ub")
  with pytest.raises(lc.MeasureError) as ub_exc:
    lc.verify_collection_closure(
      tight_ub_col, tight_ub_doc, base_cfg, CONFIG, built_collection, built_reports
    )
  assert ub_exc.value.code == "UPPER_BOUND_MISMATCH", ub_exc.value

  # 4. Real oversized assembled .S (> 4096 B slot limit on cs1_c2) refused by rvv.measure
  binding = yaml.safe_load((BINDINGS / "rvv_pow.yaml").read_text(encoding="utf-8"))
  row = dict(rvv.row_for(binding))
  oversized_src = tmp_path / "rvv_pow.S"
  oversized_src.write_text(
    '.section .text._start,"ax",@progbits\n'
    ".option norvc\n"
    ".globl rvv_pow\n"
    "rvv_pow:\n"
    "  .rept 1100\n"
    "  addi x0, x0, 0\n"
    "  .endr\n"
    ".globl _start\n"
    ".set _start, rvv_pow\n",
    encoding="utf-8",
  )
  row["source_path"] = oversized_src
  control = rvv.compile_control(binding, row)
  with pytest.raises(rvv.MeasureError) as big_exc:
    rvv.measure(binding, base_cfg, row, control, tmp_path / "oversized_measure")
  assert big_exc.value.code == "TEXT_EXCEEDS_SLOT", big_exc.value


# ----------------------------------------------------------------- negative 3: T-32 mapping drift
@pytest.mark.parametrize(
  ("label", "mutate"),
  [
    (
      "tamper_image_sha256",
      lambda d: d["source_node_map"]["matmul_kblock_0"]["slots"]["A"].__setitem__(
        "image_sha256", "0" * 64
      ),
    ),
    (
      "tamper_package_hash",
      lambda d: d["source_node_map"]["scan_prefix_0"]["slots"]["B"].__setitem__(
        "package_hash", "f" * 64
      ),
    ),
    (
      "tamper_binding_sha256",
      lambda d: d["source_node_map"]["scalar_add7_0"].__setitem__("binding_sha256", "a" * 64),
    ),
    (
      "tamper_entry_symbol",
      lambda d: d["source_node_map"]["recurrence_kv_0"].__setitem__("entry_symbol", "wrong_sym"),
    ),
  ],
)
def test_negative_source_node_mapping_drift_is_refused(
  label: str, mutate: Any, built_collection: Path, tmp_path: Path
) -> None:
  """Any drift in source_node_map (image_sha256, package_hash, binding_sha256, entry_symbol) is
  refused with SOURCE_NODE_MAP_MISMATCH."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
  mutate(doc)
  mut_col = _stage_mutated_collection(tmp_path, doc, label)
  built_reports: dict[str, Any] = {
    r["kernel"]: {} for r in (*doc["bindings"], *doc["scalar_foundation"]["bindings"])
  }
  with pytest.raises(lc.MeasureError) as caught:
    lc.verify_collection_closure(mut_col, doc, cfg, CONFIG, built_collection, built_reports)
  assert caught.value.code == "SOURCE_NODE_MAP_MISMATCH", (label, caught.value)


# ----------------------------------------------------------------- negative 4: same (program_id, version) different hash
def test_negative_same_program_id_version_different_manifest_hash_refused(
  built_collection: Path,
) -> None:
  """Registering two real sealed Slot-A packages sharing (program_id=1, version=1) with different
  package_hash values is refused by both ProgramResidencyManager (IDENTITY_CONFLICT) and
  ProgramService (IMAGE_IDENTITY_CONFLICT), while re-registering the identical package succeeds."""
  rel_a = load_program_release(
    built_collection / "matmul_kblock/release.yaml",
    built_collection / "matmul_kblock",
    config_path=CONFIG,
  )
  rel_b = load_program_release(
    built_collection / "recurrence_kv/release.yaml",
    built_collection / "recurrence_kv",
    config_path=CONFIG,
  )
  pkg_a = rel_a.packages["A"]
  pkg_b = rel_b.packages["A"]
  assert pkg_a.package_hash != pkg_b.package_hash

  freeze = json.loads((built_collection / "matmul_kblock/slot_freeze.json").read_text(encoding="utf-8"))
  storage = ResidencyStorage.from_slot_freeze(freeze)
  manager = ProgramResidencyManager(HardwareConfig(), storage=storage)
  service = ProgramService()

  img_a = ProgramImage(1, 1, bytes.fromhex(pkg_a.package_hash), 0, bytes(pkg_a.text))
  img_b = ProgramImage(1, 1, bytes.fromhex(pkg_b.package_hash), 0, bytes(pkg_b.text))

  manager.register_image(img_a, text_base=0, patch_mask=pkg_a.view["patch_mask"])
  manager.register_image(img_a, text_base=0, patch_mask=pkg_a.view["patch_mask"])  # idempotent
  with pytest.raises(ResidencyError) as mgr_exc:
    manager.register_image(img_b, text_base=0, patch_mask=pkg_b.view["patch_mask"])
  assert mgr_exc.value.code == "IDENTITY_CONFLICT"

  service.register_image(img_a)
  service.register_image(img_a)  # idempotent
  with pytest.raises(ProgramServiceError) as svc_exc:
    service.register_image(img_b)
  assert svc_exc.value.code == "IMAGE_IDENTITY_CONFLICT"


# ----------------------------------------------------------------- negative 5 (R1): old 3072 B mapping & freeze drift
def test_negative_r1_underreported_3072_reservation_or_freeze_mismatch_refused(
  built_collection: Path, tmp_path: Path
) -> None:
  """Old 3072 B under-reported reservation in source_node_map and any slot_freeze reservation drift
  are explicitly rejected; compiled reservation (4096 B) is the sole authority."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
  built_reports: dict[str, Any] = {
    r["kernel"]: {} for r in (*doc["bindings"], *doc["scalar_foundation"]["bindings"])
  }

  # 1. Old 3072 B reservation on softmax_0 in source_node_map must be rejected
  stale_doc = copy.deepcopy(doc)
  stale_doc["source_node_map"]["softmax_0"]["resource_bounds"]["frame_reservation_bytes_per_context"] = 3072
  stale_col = _stage_mutated_collection(tmp_path, stale_doc, "stale_3072")
  with pytest.raises(lc.MeasureError) as stale_exc:
    lc.verify_collection_closure(stale_col, stale_doc, cfg, CONFIG, built_collection, built_reports)
  assert stale_exc.value.code == "SOURCE_NODE_MAP_MISMATCH", stale_exc.value

  # 2. Direct _measure_slot_frame check against a tampered slot_freeze (3072 != 4096)
  sm_pkg = json.loads((built_collection / "softmax/A/package.json").read_text(encoding="utf-8"))
  sm_freeze = json.loads((built_collection / "softmax/slot_freeze.json").read_text(encoding="utf-8"))
  sm_freeze["frame"]["reservation_bytes_per_context"] = 3072
  with pytest.raises(lc.MeasureError) as freeze_exc:
    lc._measure_slot_frame(
      built_collection / "softmax/A/compiled_program.json", sm_pkg, sm_freeze, "rvv", cfg
    )
  assert freeze_exc.value.code == "FRAME_RESERVATION_MISMATCH", freeze_exc.value


# ----------------------------------------------------------------- negative 6 (R2): full/tail label swap
def test_negative_r2_swapped_full_tail_variant_labels_refused(tmp_path: Path) -> None:
  """Swapping full/tail labels on scan_prefix and scan_prefix_tail (in both bindings and
  source_node_map, leaving bindings/ELFs untouched) must fail real `cn package` with VARIANT_MISMATCH."""
  doc = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  for row in doc["bindings"]:
    if row["kernel"] == "scan_prefix":
      row["variant"] = "tail"
    elif row["kernel"] == "scan_prefix_tail":
      row["variant"] = "full"
  doc["source_node_map"]["scan_prefix_0"]["variant"] = "tail"
  doc["source_node_map"]["scan_prefix_tail_0"]["variant"] = "full"
  mut_yaml = _stage_mutated_collection(tmp_path, doc, "swap_scan_variant")
  out = tmp_path / "out_swap_scan"
  proc = _cn_package(mut_yaml, CONFIG, out)
  assert proc.returncode == 1 and "VARIANT_MISMATCH" in proc.stderr, (proc.returncode, proc.stderr)
  assert not out.exists() or not list(out.rglob("package.json"))


# ----------------------------------------------------------------- negative 7 (R3): collection source authority
def test_negative_r3_collection_is_sole_source_authority(tmp_path: Path) -> None:
  """Passed collection is the sole source manifest: missing or mismatched `source` in a collection
  copy must fail pre-compile via real `cn package` instead of silently falling back to repo default."""
  # 1. Missing source file in collection copy -> pre-compile NO_SOURCE
  doc_missing = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  for row in doc_missing["bindings"]:
    if row["kernel"] == "scan_prefix":
      row["source"] = "recurrence/nonexistent_scan.S"
  mut_missing = _stage_mutated_collection(tmp_path, doc_missing, "missing_source")
  out_missing = tmp_path / "out_missing_source"
  proc_missing = _cn_package(mut_missing, CONFIG, out_missing)
  assert proc_missing.returncode == 1 and "NO_SOURCE" in proc_missing.stderr, (
    proc_missing.returncode,
    proc_missing.stderr,
  )
  assert not out_missing.exists() or not list(out_missing.rglob("package.json"))

  # 2. Existing wrong kernel source in collection copy -> IDENTITY_MISMATCH
  doc_wrong = yaml.safe_load(REF_YAML.read_text(encoding="utf-8"))
  other_src = next(r["source"] for r in doc_wrong["bindings"] if r["kernel"] == "rvv_add")
  for row in doc_wrong["bindings"]:
    if row["kernel"] == "scan_prefix":
      row["source"] = other_src
  mut_wrong = _stage_mutated_collection(tmp_path, doc_wrong, "wrong_source")
  out_wrong = tmp_path / "out_wrong_source"
  proc_wrong = _cn_package(mut_wrong, CONFIG, out_wrong)
  assert proc_wrong.returncode == 1 and "IDENTITY_MISMATCH" in proc_wrong.stderr, (
    proc_wrong.returncode,
    proc_wrong.stderr,
  )
  assert not out_wrong.exists() or not list(out_wrong.rglob("package.json"))


# ----------------------------------------------------------------- negative 8 (R4): operand-aware stack/spill proof
@pytest.mark.parametrize(
  ("label", "asm_body"),
  [
    ("sp_read_lw", "  lw t0, 0(sp)\n"),
    ("sp_read_vse16", "  vsetivli x0, 8, e16, m1, ta, ma\n  vse16.v v4, (sp)\n"),
    ("non_a0_store_base", "  lui t0, 0x10\n  sw t1, 0(t0)\n"),
    ("unmodeled_auipc", "  auipc t0, 0\n"),
  ],
)
def test_negative_r4_sp_read_or_non_a0_store_or_unknown_insn_unproven(
  label: str, asm_body: str, tmp_path: Path
) -> None:
  """Reading sp without writing sp, storing via non-a0 base, or emitting an unmodeled instruction
  must all fail closed with STACK_BOUND_UNPROVEN."""
  tool = lc._toolchain()
  work = tmp_path / label
  work.mkdir(parents=True, exist_ok=True)
  src = work / f"{label}.S"
  src.write_text(
    '.section .text._start,"ax",@progbits\n'
    ".option norvc\n"
    f".globl {label}\n"
    f"{label}:\n"
    f"{asm_body}"
    "  csrrwi x0, 0x803, 0\n"
    ".globl _start\n"
    f".set _start, {label}\n",
    encoding="utf-8",
  )
  ld_script = work / "slot.ld"
  ld_script.write_text(
    "MEMORY { ITCM (rx) : ORIGIN = 0x0, LENGTH = 0x1000 }\n"
    "SECTIONS { .text : { *(.text._start) *(.text*) } > ITCM }\n",
    encoding="utf-8",
  )
  obj = work / f"{label}.o"
  elf = work / f"{label}.elf"
  subprocess.run(
    [
      str(tool / "clang"),
      "--target=riscv32-unknown-elf",
      "-march=rv32imf_zve32f_zicsr",
      "-mabi=ilp32",
      "-mcmodel=medany",
      "-ffreestanding",
      "-c",
      str(src),
      "-o",
      str(obj),
    ],
    check=True,
  )
  subprocess.run(
    [
      str(tool / "riscv64-unknown-elf-ld.bfd"),
      "-m",
      "elf32lriscv",
      "-T",
      str(ld_script),
      f"--entry={label}",
      "-o",
      str(elf),
      str(obj),
    ],
    check=True,
  )
  with pytest.raises(lc.MeasureError) as exc:
    lc._audit_elf_static_resources(elf, "A", 0, label, tool)
  assert exc.value.code == "STACK_BOUND_UNPROVEN", (label, exc.value)
