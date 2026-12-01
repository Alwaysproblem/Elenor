"""Invalid C041 negative controls must be refused before they can produce case evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.unit.w2 import c041_negative

W2 = Path(__file__).resolve().parent
H = W2.parents[2]
CONFIG = H / "configs/cs1_c2.yaml"
SCENARIO = W2 / "scenarios/nativescalar_c2.yaml"
STORE = "0202-pc-key-store"
HEAD = "0501-retire-coupled-to-stalled-peer"
DEFORM = "0302b-held-suffix-deformation"
NONPREFIX = "0302-nonprefix-dispatch"
CASE = "bb_same_pc_dual_context"
PARTIAL_CASE = "ab_partial_accept_unit_ready_jitter"
BANK_CASE = "ab_banked_register_x5"
BANK_COMPANION = "0203b-shared-read-scoreboard"


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _build(directory: Path, defect: str = "", *, case_patch: str = STORE) -> Path:
  library = directory / "libcn_cosim.so"
  library.write_bytes(b"test build: admission must not load this library")
  patch = HEAD if defect == "wrong_case" else case_patch
  config = yaml.safe_load(CONFIG.read_bytes())
  meta: dict[str, Any] = {
    "schema": "cn_cosim_build/v1",
    "target": "cs1_c1" if defect == "other_target" else "cs1_c2",
    "context_count": 2,
    "bazel_target": "//sim/cabi:libcn_cosim_c2.so",
    "constraints_sha256": config["fingerprints"]["constraints_sha256"],
    "library_sha256": _sha(library.read_bytes()),
  }
  if defect == "other_c2_constraints":
    meta["constraints_sha256"] = _sha(b"same context count, different constraints")
  if defect != "production":
    meta["mutation"] = {
      "name": [patch] if defect == "malformed_name" else patch,
      "sha256": _sha((H / "patches/w2/mutants" / f"{patch}.patch").read_bytes()),
    }
    if defect == "patch_drift":
      meta["mutation"]["sha256"] = _sha(b"other patch")
  library.with_name("build_meta.json").write_text(json.dumps(meta))
  if defect == "library_drift":
    library.write_bytes(b"different library from the pinned build")
  return library


def _run(stage: str, library: Path, out: Path) -> int:
  return c041_negative.main([stage, "--case", CASE, "--library", str(library), "--out", str(out)])


@pytest.mark.parametrize(
  "defect",
  [
    "production",
    "other_target",
    "other_c2_constraints",
    "wrong_case",
    "malformed_name",
    "patch_drift",
    "library_drift",
  ],
)
def test_invalid_control_cannot_start_a_capture(tmp_path: Path, defect: str) -> None:
  library = _build(tmp_path, defect)
  out = tmp_path / "attempt"
  assert _run("capture", library, out) == 3
  assert not (out / CASE).exists(), "a refused control reached the capture stage"


@pytest.mark.parametrize(
  "defect",
  [
    "replaced_library",
    "broken_report_seal",
    "prior_grade",
    "other_seal_schema",
    "string_completion",
    "other_report_scope",
    "unfinished_verdict",
  ],
)
def test_rejected_grade_preserves_the_entire_capture(tmp_path: Path, defect: str) -> None:
  library = _build(tmp_path)
  out = tmp_path / "attempt"
  case = out / CASE
  case.mkdir(parents=True)
  captured = library.read_bytes() if defect != "replaced_library" else b"another build of the same patch"
  manifest = {
    "schema": "cn_cosim_manifest/v1",
    "library": {"sha256": _sha(captured)},
    "scenario": {"name": "nativescalar_c2", "case": CASE, "sha256": _sha(SCENARIO.read_bytes())},
    "config": {"target": "cs1_c2", "sha256": _sha(CONFIG.read_bytes())},
  }
  (case / "manifest.json").write_text(json.dumps(manifest))
  scope = "oracle_and_trace" if defect == "other_report_scope" else "native_execution_capture"
  verdict = "BLOCKED" if defect == "unfinished_verdict" else "FAIL"
  report = json.dumps({"scope": scope, "verdict": verdict}).encode()
  (case / "report.json").write_bytes(report + (b"\n" if defect == "broken_report_seal" else b""))
  seal = {
    "schema": "cn_native_run_end/v1" if defect == "other_seal_schema" else "cn_cosim_run_end/v1",
    "controlled_completion": "false" if defect == "string_completion" else True,
    "verdict": verdict,
    "manifest_sha256": _sha((case / "manifest.json").read_bytes()),
    "report_sha256": _sha(report),
  }
  (case / "run_end.json").write_text(json.dumps(seal))
  if defect == "prior_grade":
    (case / "graded-checker.json").write_bytes(b"pre-existing grade output")

  def snapshot() -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

  before = snapshot()
  assert _run("grade", library, out) == 3
  assert snapshot() == before


@pytest.mark.parametrize(
  "case_name, patch, accepted",
  [
    (PARTIAL_CASE, DEFORM, True),
    (PARTIAL_CASE, NONPREFIX, True),
    (PARTIAL_CASE, STORE, False),
    (CASE, DEFORM, False),
    (BANK_CASE, BANK_COMPANION, True),
    (BANK_CASE, "0203-tie-owner-const", True),
    (BANK_CASE, HEAD, False),
    ("ab_held_head_ctx0", BANK_COMPANION, False),
    ("ab_flags_clear_dual_context", "0402-disable-csr-interlock", True),
    ("ab_flags_clear_dual_context", "0402b-stale-flags-read", True),
    ("ab_flags_clear_dual_context", BANK_COMPANION, False),
    (BANK_CASE, "0402b-stale-flags-read", False),
    ("ab_oldfetch_redirect", "0303-pc-only-fetch", True),
    ("ab_oldfetch_redirect", "0303b-drop-fetch-epoch", True),
    ("ab_oldfetch_redirect", BANK_COMPANION, False),
    (BANK_CASE, "0303b-drop-fetch-epoch", False),
  ],
)
def test_mutant_admission_matches_the_selected_case(
  tmp_path: Path, case_name: str, patch: str, accepted: bool
) -> None:
  library = _build(tmp_path, case_patch=patch)
  _, case, target = c041_negative.parse_case(case_name)
  if accepted:
    assert c041_negative.negative_build(case, target, library)["name"] == patch
    return
  out = tmp_path / "attempt"
  rc = c041_negative.main(["capture", "--case", case_name, "--library", str(library), "--out", str(out)])
  assert rc == 3
  assert not (out / case_name).exists()
