"""A stuck owner is an observed routing failure, not a generic red ScalaTest result."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.unit.w2.banked_owner_unit import classify_owner_observation


def _observed(*, stuck: bool) -> dict:
  ops = []
  for lane, (a, b, owner) in enumerate(((6, 7, (0, 0, 0, 0)), (0x1234, 0x5678, (1, 677, 499, 2)))):
    tag = dict(zip(("ctx_slot", "ctx_generation", "owner_op_seq", "subop_id"), owner, strict=True))
    ops.append(
      {
        "label": ("ctx0_control", "ctx1_owner")[lane],
        "lane": lane,
        "op": "MUL",
        "rd": 5,
        "rs1": a,
        "rs2": b,
        "expected_data": a * b,
        "request_owner": tag.copy(),
        "accepted_beat": lane * 8,
        "accepted_owner": tag.copy(),
        "wb_beat": lane * 8 + 2,
        "wb_rd": 5,
        "wb_data": a * b,
        "wb_owner": dict.fromkeys(tag, 0) if stuck else tag.copy(),
        "extra_writebacks": 0,
      }
    )
  return {"schema": "banked_owner_unit_obs/v1", "spec": "W2_02_RfBankSpec", "ops": ops}


def test_two_correct_mul_results_distinguish_a_stuck_owner_from_a_working_return() -> None:
  assert classify_owner_observation(_observed(stuck=False))["verdict"] == "MATCH"
  red = classify_owner_observation(_observed(stuck=True))
  assert red["verdict"] == "STUCK_ZERO"
  mismatch = red["mismatch"]
  assert mismatch["data"] == 0x1234 * 0x5678 and mismatch["rd"] == 5
  assert mismatch["expected_owner"] == {
    "ctx_slot": 1,
    "ctx_generation": 677,
    "owner_op_seq": 499,
    "subop_id": 2,
  }
  assert set(mismatch["observed_owner"].values()) == {0}


@pytest.mark.parametrize(
  "defect",
  [
    "wrong_mul",
    "wrong_rd",
    "bad_generation",
    "partial_tag",
    "input_already_zero",
    "no_accept",
    "duplicate",
    "control_changed",
  ],
)
def test_wrong_owner_without_a_matching_accepted_mul_is_not_original_0203(defect: str) -> None:
  obs = _observed(stuck=True)
  control, candidate = obs["ops"]
  if defect == "wrong_mul":
    # Matching bogus 'expected' and 'actual' data cannot substitute for the product of the request operands.
    candidate["expected_data"] = candidate["wb_data"] = 5
  elif defect == "wrong_rd":
    candidate["wb_rd"] = 6
  elif defect == "bad_generation":
    candidate["accepted_owner"]["ctx_generation"] += 1
  elif defect == "partial_tag":
    candidate["wb_owner"]["owner_op_seq"] = 499
  elif defect == "input_already_zero":
    candidate["request_owner"] = candidate["accepted_owner"] = candidate["wb_owner"].copy()
  elif defect == "no_accept":
    candidate["accepted_beat"] = None
  elif defect == "duplicate":
    candidate["extra_writebacks"] = 1
  else:
    control["wb_owner"]["ctx_slot"] = 1
  with pytest.raises(ValueError):
    classify_owner_observation(obs)
