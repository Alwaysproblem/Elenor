"""T011 Phase A pure RVV stream kernel (rvv_fadd_stream): oracle, binding & store-guard checks.

Pure Python (no RTL, no network). Verifies:
  - w5_rvv_stream.yaml regenerates bitwise from the independent C047 integer/Fraction oracle using
    the unchanged sealed `add` equation (`Y[i] = narrow_rne(X[i] + B[i])`);
  - chunked 8-element `add` replay agrees bitwise with full 384-element `add_stream` replay;
  - standalone `entry_class: rvv_frame` binding validation and control-plane MLIR compilation;
  - negative refusals for unregistered kernel_id, changed kernel_version, authored equation/profile,
    missing/wrong entry_class, and reference-collection identity collisions;
  - store-guard `declared_ranges_for("add", ...)` preserves `n <= 8` shapes and chunks `n > 8`.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
SCRIPTS_LIB = H / "scripts/lib"
STREAM_SCENARIO = H / "verification/scenarios/w5_rvv_stream.yaml"
SMOKE_SCENARIO = H / "verification/scenarios/w5_rvv_smoke.yaml"
STREAM_BINDING = H / "kernels/bindings/rvv_fadd_stream.yaml"
ADD_BINDING = H / "kernels/bindings/rvv_add.yaml"
REFERENCE_COLLECTION = H / "kernels/bindings/cs1_reference.yaml"
CS1_C2_CONFIG = H / "configs/cs1_c2.yaml"

for _path in (str(ORACLE_DIR), str(SCRIPTS_LIB)):
  if _path not in sys.path:
    sys.path.insert(0, _path)

import bitwise_rvv_fp32 as rvv_fp32  # noqa: E402
import rvv_kernel_build as rvv_build  # noqa: E402
import rvv_kernel_scenarios as w5r  # noqa: E402
from bitwise_scalar import FRM_RNE  # noqa: E402

from pipeline_validator.cosim import rvv_store_guard as guard  # noqa: E402
from pipeline_validator.package import binding_ir  # noqa: E402


def _stream_doc() -> dict[str, Any]:
  return yaml.safe_load(STREAM_SCENARIO.read_text(encoding="utf-8"))


def _stream_binding() -> dict[str, Any]:
  return yaml.safe_load(STREAM_BINDING.read_text(encoding="utf-8"))


def _config() -> dict[str, Any]:
  return yaml.safe_load(CS1_C2_CONFIG.read_text(encoding="utf-8"))


def _refuse_scenario(mutate: Any, code: str) -> None:
  broken = copy.deepcopy(_stream_doc())
  mutate(broken)
  with pytest.raises(w5r.ScenarioError) as caught:
    w5r.check_scenario_pins(broken)
  assert caught.value.code == code, (caught.value.code, str(caught.value))


def _refuse_binding(mutate: Any, code: str, *, check_verify: bool = True) -> None:
  broken = copy.deepcopy(_stream_binding())
  mutate(broken)
  with pytest.raises(rvv_build.MeasureError) as caught_row:
    rvv_build.row_for(broken)
  assert caught_row.value.code == code, (caught_row.value.code, str(caught_row.value))
  if check_verify:
    with pytest.raises(rvv_build.MeasureError) as caught_ver:
      rvv_build.verify_manifest(broken, _config())
    assert caught_ver.value.code == code, (caught_ver.value.code, str(caught_ver.value))


# ----------------------------------------------------------------- scenario & oracle identity
def test_stream_scenario_is_oracle_generated_and_matches_add_equation() -> None:
  """Committed w5_rvv_stream.yaml matches oracle regeneration and the sealed `add` equation."""
  doc = _stream_doc()
  assert doc["schema"] == w5r.SCENARIO_SCHEMA
  assert doc["name"] == w5r.STREAM_SCENARIO_NAME
  assert doc == w5r.build_stream_scenario_document()

  report = w5r.check_scenario_pins(doc)
  assert list(report["cases"]) == ["add_stream"]
  assert report["cases"]["add_stream"]["equation_worst_of_bound"].endswith("<= 1")

  (case_doc,) = doc["cases"]
  assert case_doc["family"] == "add"
  assert case_doc["variant"] == "stream"
  assert case_doc["equation"] == w5r.EQUATIONS["add"] == binding_ir.canonical_equations()["add"]

  # Independent 8-element `add` chunk replay must agree bitwise with full N=384 replay.
  plan = w5r.plan_from_case(case_doc)
  replay = w5r.replay_case(plan)
  assert replay.n == 384
  x_vals = plan["inputs"][0].elements()
  b_vals = plan["inputs"][1].elements()
  assert len(x_vals) == len(b_vals) == 384

  chunked_out: list[int] = []
  chunked_flags = 0
  for start in range(0, 384, 8):
    wx = [w5r._widen(v) for v in x_vals[start : start + 8]]
    wb = [w5r._widen(v) for v in b_vals[start : start + 8]]
    added = rvv_fp32.vfadd_vv(wx, wb, frm=FRM_RNE)
    narrowed = rvv_fp32.vfncvtbf16_f_f_w(added.lanes, frm=FRM_RNE)
    chunked_out.extend(narrowed.lanes)
    chunked_flags |= added.fflags_delta | narrowed.fflags_delta

  assert tuple(chunked_out) == replay.output_values
  assert (chunked_flags & w5r.RVV_FFLAGS_MASK) == replay.rvv_flags_delta
  # Distinguishing cells match the `add` family: [0] +1+(-1) -> +0 exact; [1] RNE tie + NX.
  assert replay.output_values[0] == 0x0000
  assert replay.output_values[1] == 0x3F80
  assert replay.rvv_flags_breakdown["nx"] == 1

  (cosim_case,) = w5r.load_cases(STREAM_SCENARIO)
  assert cosim_case.name == "add_stream"
  assert cosim_case.n == 384
  assert cosim_case.package_dir == "rvv_fadd_stream"
  assert cosim_case.witness == {"vfadd.vv": 48, "vfncvtbf16.f.f.w": 48, "vle32.v": 96, "vse16.v": 48}
  assert {b.name: b.size_bytes for b in cosim_case.bindings} == {"X": 768, "B": 768, "Y": 768}
  assert cosim_case.frame == {
    "in0_offset": 0,
    "in1_offset": 1024,
    "out_offset": 2048,
    "scratch_offset": 3072,
    "scratch_bytes": 3072,
  }


def test_stream_scenario_refusals_and_smoke_unchanged() -> None:
  """Tampered stream pins fail closed; package_root override validates; smoke is untouched."""
  _refuse_scenario(lambda d: d["cases"][0].__setitem__("equation", "Y[i] = X[i] + B[i]"), "EQUATION_DRIFT")
  _refuse_scenario(
    lambda d: d["cases"][0]["expect"]["witness"].__setitem__("vfadd.vv", 47), "WITNESS_PIN_MISMATCH"
  )
  _refuse_scenario(
    lambda d: d["cases"][0]["expect"]["rvv_flags_delta"].__setitem__("nx", 0), "RVV_FLAGS_PIN_MISMATCH"
  )
  _refuse_scenario(
    lambda d: d["cases"][0]["bindings"]["X"].__setitem__("window_bytes", 1024), "WINDOW_NOT_LOGICAL"
  )
  _refuse_scenario(lambda d: d["cases"][0]["frame"].__setitem__("scratch_bytes", 64), "BAD_FRAME_LAYOUT")
  _refuse_scenario(
    lambda d: d["cases"][0]["expect"]["output"].__setitem__("sha256", "0" * 64), "OUTPUT_PIN_MISMATCH"
  )
  _refuse_scenario(lambda d: d["cases"].append(copy.deepcopy(d["cases"][0])), "BAD_CASE_COUNT")

  copied = copy.deepcopy(_stream_doc())
  copied["package_root"] = "out/coral_nexus/T011/custom/packages"
  assert w5r.check_scenario_pins(copied) == w5r.check_scenario_pins(_stream_doc())

  for bad_root in ("/abs/packages", ""):
    broken = copy.deepcopy(_stream_doc())
    broken["package_root"] = bad_root
    with pytest.raises(w5r.ScenarioError) as caught:
      w5r.validate_scenario(broken)
    assert caught.value.code == "BAD_PACKAGE_ROOT"

  smoke_doc = yaml.safe_load(SMOKE_SCENARIO.read_text(encoding="utf-8"))
  assert len(w5r.check_scenario_pins(smoke_doc)["cases"]) == 12


# ----------------------------------------------------------------- standalone binding & negatives
def test_stream_binding_validates_against_control_plane_and_registry() -> None:
  """rvv_fadd_stream.yaml resolves standalone, compiles its MLIR, and leaves rvv_add unchanged."""
  binding = _stream_binding()
  config = _config()
  manifest = binding["manifest_kernel"]
  ref_doc = yaml.safe_load(REFERENCE_COLLECTION.read_text(encoding="utf-8"))

  assert manifest["entry_class"] == "rvv_frame"
  assert manifest["kernel_id"] == "K-RVV-ADD"
  assert manifest["kernel_version"] == 1
  assert manifest["source_node"] == "add_stream"
  assert manifest["source_node"] not in ref_doc["source_node_map"]
  assert "equation" not in manifest
  assert "numeric_profile" not in manifest

  row = rvv_build.row_for(binding)
  assert row["standalone"] is True
  assert row["kernel"] == "rvv_fadd_stream"
  assert row["family"] == "add"
  assert row["source_path"] == H / "kernels/library/elementwise/rvv_fadd_stream.S"

  verified = rvv_build.verify_manifest(binding, config)
  assert verified["family"] == "add"
  assert verified["bound"] == {"N": 384}

  control = rvv_build.compile_control(binding, row)
  assert control["reserved_bytes"] == 6144
  assert control["envelope_bytes"] == 6144
  assert control["regions"] == [
    {"offset": 0, "bytes": 768, "name": "l1:0"},
    {"offset": 1024, "bytes": 768, "name": "l1:1"},
    {"offset": 2048, "bytes": 768, "name": "l1:2"},
  ]
  assert control["scratch_buffers"] == [{"id": "l1:3", "offset": 3072, "bytes": 3072}]

  # Reference collection binding keeps its exact non-standalone path.
  add_binding = yaml.safe_load(ADD_BINDING.read_text(encoding="utf-8"))
  add_row = rvv_build.row_for(add_binding)
  assert "standalone" not in add_row
  assert add_row["kernel"] == "rvv_add"
  assert add_row["source_path"] == H / "kernels/library/elementwise/rvv_add.S"


def test_standalone_binding_negatives_are_refused() -> None:
  """Unregistered id, version mismatch, authored equation/profile, and identity collisions fail."""
  # 1. Unregistered kernel_id
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("kernel_id", "K-RVV-ADD-UNREGISTERED"), "UNREGISTERED_KERNEL"
  )
  # 2. Registered kernel_id with a changed version
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("kernel_version", 2), "KERNEL_VERSION_MISMATCH"
  )
  # 3. Binding trying to carry its own equation (both drifted and hand-copied canonical)
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("equation", "Y[i] = X[i] + B[i]"), "EQUATION_MISMATCH"
  )
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("equation", binding_ir.canonical_equations()["add"]),
    "EQUATION_MISMATCH",
  )
  # 4. Binding trying to carry its own numeric_profile or wrong numeric_profile_id
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("numeric_profile", "w3_bf16_fp32_rod_v1"),
    "NUMERIC_PROFILE_MISMATCH",
  )
  _refuse_binding(
    lambda b: b.__setitem__("numeric_profile_id", "custom_profile_v1"), "NUMERIC_PROFILE_MISMATCH"
  )
  # 5. Wrong entry_class or missing entry_class (cannot bypass collection check)
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("entry_class", "cu_frame"), "REGISTRATION_MISMATCH"
  )
  _refuse_binding(
    lambda b: b["manifest_kernel"].pop("entry_class"), "IDENTITY_MISMATCH", check_verify=False
  )
  # 6. Collisions with reference collection kernel name or source_node
  _refuse_binding(lambda b: b.__setitem__("kernel", "rvv_add"), "IDENTITY_MISMATCH", check_verify=False)
  _refuse_binding(
    lambda b: b["manifest_kernel"].__setitem__("source_node", "rvv_add_0"),
    "IDENTITY_MISMATCH",
    check_verify=False,
  )
  # 7. Standalone binding must never resolve against an explicit collection build
  with pytest.raises(rvv_build.MeasureError) as caught_col:
    rvv_build.row_for(_stream_binding(), collection=REFERENCE_COLLECTION)
  assert caught_col.value.code == "IDENTITY_MISMATCH"


# ----------------------------------------------------------------- store guard chunking
def test_store_guard_declared_ranges_add_shapes() -> None:
  """Existing add shapes (n <= 8) stay unchanged; n > 8 chunks into 16 B vector stores."""
  assert guard.declared_ranges_for("add", 8, 2048) == [(2048, 16)]
  assert guard.declared_ranges_for("add", 5, 2048) == [(2048, 10)]

  stream_ranges = guard.declared_ranges_for("add", 384, 2048)
  assert len(stream_ranges) == 48
  assert stream_ranges == [(2048 + 16 * k, 16) for k in range(48)]
  assert sum(extent for _, extent in stream_ranges) == 768

  assert guard.declared_ranges_for("add", 13, 2048) == [(2048, 16), (2064, 10)]

  # Synthetic 48-store pass and missing-store refusal through verify_store_enables.
  frame_base = 0x10000
  writes = tuple(
    guard.StoreWrite(
      ctx_slot=0,
      ctx_generation=1,
      op_seq=100 + k,
      subop_id=0,
      pc=0x100 + 4 * (k % 8),
      addr=frame_base + 2048 + 16 * k,
      enables=frozenset(range(frame_base + 2048 + 16 * k, frame_base + 2048 + 16 * (k + 1))),
      bank=0,
      edge=200 + k,
    )
    for k in range(48)
  )
  errors, derived = guard.verify_store_enables(
    writes,
    owner=(0, 1),
    out_offset=2048,
    out_extent=768,
    declared_ranges=stream_ranges,
    frame_base_expected=frame_base,
  )
  assert errors == []
  assert derived == frame_base

  short_errors, _ = guard.verify_store_enables(
    writes[:-1],
    owner=(0, 1),
    out_offset=2048,
    out_extent=768,
    declared_ranges=stream_ranges,
    frame_base_expected=frame_base,
  )
  assert any("expected 48" in err for err in short_errors), short_errors
