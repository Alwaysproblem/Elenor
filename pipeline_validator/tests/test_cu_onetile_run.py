"""User-facing CU admission and evidence failure modes."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from pipeline_validator.cosim.cu_plan import check_bindings, resolve_plan
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError, run_cosim

H = REPO_ROOT / "hardware/coral_nexus"


def plan():
  return yaml.safe_load((H / "verification/scenarios/cu_affine_onetile.yaml").read_bytes())


@pytest.mark.parametrize(
  ("field", "value"),
  [
    ("max_cycles", True),
    ("modes", ["ctx0", "ctx0"]),
    ("modes", []),
    ("package_root", "../untrusted"),
    ("oracle_scenario", "a/../x"),
    ("target", "cs1_c2"),
    ("expected_y", "00"),
    ("inject", [{"mode": "ctx0", "kind": "delay_read", "binding": "X"}]),
    ("inject", [{"mode": "ctx0", "kind": "missing_policy", "edges": 1}]),
  ],
)
def test_invalid_plan_does_not_start(field, value):
  with pytest.raises(CosimInputError):
    resolve_plan(plan() | {field: value})


@pytest.mark.parametrize(
  ("field", "value"),
  [
    ("byte_length", 0),
    ("frame_offset", 1 << 64),
    ("l2_offset", True),
    ("direction", "store"),
    ("binding", ""),
  ],
)
def test_bad_span_type(field, value):
  doc = plan()
  doc["bindings"][0][field] = value
  with pytest.raises(CosimInputError):
    resolve_plan(doc)


@pytest.mark.parametrize(
  ("field", "value"),
  [
    ("binding", "X"),
    ("frame_view", "l1:0"),
    ("direction", "l2_to_frame"),
    ("byte_length", 16),
    ("frame_offset", 0),
    ("l2_offset", 2),
  ],
)
def test_invalid_output_mapping_does_not_borrow_input_or_shrink(field, value):
  doc = plan()
  kernel = yaml.safe_load((H / "kernels/bindings/cu_affine_frame.yaml").read_bytes())["manifest_kernel"]
  kernel["setup_policy"]["bindings"] = [{"name": v["external"]} for v in kernel["ins"] + kernel["outs"]]
  check_bindings(doc, kernel)
  doc["bindings"][-1][field] = value
  with pytest.raises(CosimInputError, match="sealed"):
    check_bindings(doc, kernel)


def test_wrong_tile_mask_leaves_no_receipt(tmp_path: Path):
  out = tmp_path / "run"
  assert (
    run_cosim(
      H / "verification/scenarios/cu_affine_onetile.yaml", "rtl", 3, H / "configs/cu_c2_n1.yaml", out, None
    )
    == 3
  )
  assert not out.exists()


def test_repeated_injection_key_cannot_hide_a_bad_binding(tmp_path: Path):
  from pipeline_validator.cosim.run import _run_cosim_impl

  source = tmp_path / "plan.yaml"
  source.write_text("schema: cn_cu_onetile/v1\ninject: [{binding: X, binding: Y}]\n")
  with pytest.raises(CosimInputError, match="duplicate YAML key"):
    _run_cosim_impl(source, "rtl", 1, H / "configs/cu_c2_n1.yaml", tmp_path / "output", None)
