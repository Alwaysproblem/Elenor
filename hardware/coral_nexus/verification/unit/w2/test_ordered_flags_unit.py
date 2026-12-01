"""Only a real stale read with the pending older instruction is the 0402 unit defect."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.unit.w2.ordered_flags_unit import _check_observation


def _observed(stage):
  red = stage == "red"
  return {
    "schema": "ordered_flags_unit_obs/v1",
    "spec": "W2_04_CsrConfigSpec",
    "older": {"op_seq": 100, "inst": 0x003100D3},
    "peer": {"op_seq": 200, "inst": 0x00100313, "accepted": True},
    "pending_beat": {"accepted": red, "csr_request": red, "result_valid": red, "read": 0},
    "merged_read": None if red else 8,
  }


@pytest.mark.parametrize(
  "field,wrong", [("accepted", False), ("csr_request", False), ("result_valid", False), ("read", 8)]
)
def test_red_cannot_borrow_a_result_without_the_request_and_stale_value(field, wrong):
  obs = _observed("red")
  _check_observation(obs, "red")
  obs["pending_beat"][field] = wrong
  with pytest.raises(ValueError):
    _check_observation(obs, "red")


def test_a_held_read_without_retired_older_flags_is_not_a_green_control():
  obs = _observed("green")
  _check_observation(obs, "green")
  obs["merged_read"] = 0
  with pytest.raises(ValueError):
    _check_observation(obs, "green")
