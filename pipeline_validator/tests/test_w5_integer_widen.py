"""Adversarial linked ELF tests for the narrow T038 integer expansion permission."""

from __future__ import annotations

import copy
import hashlib
import json
import struct
import subprocess
from pathlib import Path

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.test_rvv_widen import write_bindings
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package import PackageError, coverage_table_projection, verify_rvv_coverage
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_progress import audit_cu_progress
from pipeline_validator.package.instruction_coverage import (
  WIDEN_CLASS,
  InstructionCoverageError,
  audit_controlled_loops,
  coverage_report,
  decode_form,
  verify_widen_counts,
)
from pipeline_validator.package.seal import c049_coverage_table

TABLE = H / "verification/oracle/oracle_capability.json"


@pytest.fixture(scope="module")
def releases(tmp_path_factory: pytest.TempPathFactory) -> dict:
  root = tmp_path_factory.mktemp("widen")
  write_bindings(root / "bindings")
  loaded = {}
  for name, target in (("rvv_fadd_4096", "cs1_c2"), ("rvv_add_tail", "cs1_c2"), ("cu_wide_n3", "cu_c2_n3")):
    config = H / f"configs/{target}.yaml"
    path = root / name
    build = subprocess.run(
      [
        H / "scripts/cn.sh",
        "package",
        "--binding",
        root / f"bindings/{name}.yaml",
        "--config",
        config,
        "--out",
        path,
      ],
      capture_output=True,
      text=True,
    )
    assert not build.returncode, build.stdout + build.stderr
    release = load_program_release(path / "release.yaml", path, config_path=config)
    a, b = (release.packages[slot] for slot in "AB")
    assert a.text == b.text and a.package_hash != b.package_hash
    loaded[name] = (
      a.to_dict(),
      bytes(a.text),
      (path / "A/image.elf").read_bytes(),
      yaml.safe_load(config.read_bytes()),
    )
  return loaded


def _changed(text: bytes, form: str, bit: int, occurrence: int = 0) -> bytes:
  words = [word for (word,) in struct.iter_unpack("<I", text)]
  index = [i for i, word in enumerate(words) if decode_form(word) == form][occurrence]
  words[index] ^= 1 << bit
  return struct.pack(f"<{len(words)}I", *words)


def test_integer_widening_has_own_class_and_exact_work(releases: dict) -> None:
  table = json.loads(TABLE.read_bytes())
  for name, n, reps in (("rvv_fadd_4096", 4096, 512), ("rvv_add_tail", 5, 1)):
    pkg, text, _, _ = releases[name]
    kernel = pkg["binding_manifest"]["kernels"][0]
    report = audit_controlled_loops(text, table, require_terminal=True)
    verify_widen_counts(report, kernel)
    assert report["widen_bytes"] == n * 2
    counts = report["effective_forms"]
    assert counts["vzext.vf2"] == counts["vsll.vi"] == counts["vle16.v"] == 2 * reps
    assert counts["vfadd.vv"] == counts["vfncvtbf16.f.f.w"] == counts["vse16.v"] == reps
    assert not {"lhu", "slli", "vle32.v"}.intersection(counts)
    assert coverage_report(text, table)["classes"][WIDEN_CLASS] == (8 if reps > 1 else 4)


def test_legacy_table_cannot_borrow_the_new_class(releases: dict) -> None:
  pkg, text, elf, _ = releases["rvv_fadd_4096"]
  table = json.loads(TABLE.read_bytes())
  table["classes"] = [c for c in table["classes"] if c["class_id"] != WIDEN_CLASS]
  pin = hashlib.sha256(coverage_table_projection(table)).hexdigest()
  changed = copy.deepcopy(pkg)
  changed["binding_manifest"]["kernels"][0]["instruction_coverage"]["table_sha256"] = pin
  with pytest.raises(PackageError, match="INSTRUCTION_NOT_COVERED"):
    verify_rvv_coverage(changed, elf)
  with pytest.raises(InstructionCoverageError, match="INSTRUCTION_NOT_COVERED"):
    coverage_report(text, table)


def test_previous_authority_requires_every_original_class_unchanged() -> None:
  table = json.loads(TABLE.read_bytes())
  original = c049_coverage_table(table)
  assert not any(c["class_id"] == WIDEN_CLASS for c in original["classes"])
  row = next(c for c in table["classes"] if c["class_id"] == "rvv.unit_stride_memory")
  row["evidence_bits"][0] = "0xffffffff"
  with pytest.raises(PackageError, match="COVERAGE_TABLE_MISMATCH"):
    c049_coverage_table(table)


@pytest.mark.parametrize(
  "field,bad",
  [("owner", "C049"), ("oracle_kind", "ISA_REF"), ("status", "BLOCKED"), ("evidence_bits", ["0x00000000"])],
)
def test_wrong_independent_authority(releases: dict, field: str, bad: object) -> None:
  _, text, _, _ = releases["rvv_add_tail"]
  table = json.loads(TABLE.read_bytes())
  row = next(c for c in table["classes"] if c["class_id"] == WIDEN_CLASS)
  row[field] = bad
  with pytest.raises(InstructionCoverageError, match="INSTRUCTION_NOT_COVERED"):
    coverage_report(text, table)


@pytest.mark.parametrize(
  ("form", "bit", "occurrence"),
  [
    ("vzext.vf2", 25, 0),  # masked extension is not covered
    ("vsll.vi", 15, 0),  # 17 instead of 16
    ("vsll.vi", 25, 0),  # masked shift
    ("vzext.vf2", 7, 0),  # unaligned m2 destination
    ("vzext.vf2", 20, 0),  # different BF16 source
    ("vsll.vi", 21, 0),  # consume an unrelated group
    ("vsll.vi", 9, 0),  # change destination, leave vfadd reading old data
    ("vfadd.vv", 16, 0),
    ("vfncvtbf16.f.f.w", 21, 0),
    ("vse16.v", 7, 0),
    ("vsetivli", 15, 1),  # changed VL at extension
    ("vsetivli", 20, 1),  # e32,m1
    ("vsetivli", 15, -1),  # shorter last store
    ("vle16.v", 15, 0),  # X and B address alias
  ],
)
def test_relinked_add_cannot_substitute_another_layout(
  releases: dict, form: str, bit: int, occurrence: int
) -> None:
  _, text, _, _ = releases["rvv_fadd_4096"]
  changed = _changed(text, form, bit, occurrence)
  with pytest.raises(InstructionCoverageError, match="INSTRUCTION_NOT_COVERED|WIDEN_DATAFLOW"):
    coverage_report(changed, json.loads(TABLE.read_bytes()))


def test_shortened_loop_does_not_pay_for_a_full_input(releases: dict) -> None:
  pkg, text, _, _ = releases["rvv_fadd_4096"]
  words = [word for (word,) in struct.iter_unpack("<I", text)]
  i = next(i for i, w in enumerate(words) if decode_form(w) == "addi" and w >> 20 == 511)
  words[i] -= 1 << 20
  report = audit_controlled_loops(struct.pack(f"<{len(words)}I", *words), json.loads(TABLE.read_bytes()))
  with pytest.raises(InstructionCoverageError, match="WIDEN_DATAFLOW"):
    verify_widen_counts(report, pkg["binding_manifest"]["kernels"][0])


@pytest.mark.parametrize(
  ("form", "bit", "reason"),
  [
    ("vzext.vf2", 25, "CU_UNPROVED_INSTRUCTION"),
    ("vsll.vi", 15, "CU_UNPROVED_INSTRUCTION"),
    ("vzext.vf2", 20, "CU_DATA_PROVENANCE"),
    ("vsll.vi", 21, "CU_DATA_PROVENANCE"),
    ("vfmax.vv", 16, "CU_VECTOR_GROUP|CU_VECTOR_SOURCE|CU_DATA_PROVENANCE"),
    ("vsetivli", 20, "CU_VECTOR_MODE"),
    ("vle16.v", 15, "CU_DATA_PROVENANCE|CU_CHAIN_NOT_CLOSED|CU_FRAME"),
  ],
)
def test_cannot_widen_an_unrelated_matrix_value(releases: dict, form: str, bit: int, reason: str) -> None:
  pkg, text, _, target = releases["cu_wide_n3"]
  kernel = pkg["binding_manifest"]["kernels"][0]
  with pytest.raises(PackageError, match=reason):
    audit_cu_progress(
      _changed(text, form, bit, -1),
      entry_offset=0,
      policy=kernel["setup_policy"],
      frame_envelope=kernel["frame_envelope"],
      target=target,
    )
