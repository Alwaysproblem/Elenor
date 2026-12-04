"""Numeric grading at the host boundary, not an RTL execution fixture."""

from __future__ import annotations

import pytest

from pipeline_validator.cosim.native_vme import grade_output


@pytest.mark.parametrize(
  ("output", "flags", "field"),
  [
    (b"\x81\x3f", (0x10, 1), "byte 0"),
    (b"\x80\x3f", (0, 1), "VME OF/NV"),
    (b"\x80\x3f", (0x10, 0), "RVV IEEE"),
    (b"\x80\x3f", (1, 0x10), "VME OF/NV"),  # Same combined flags; different owners.
    (b"\x80\x3f", None, "missing task-owned"),
    (None, (0x10, 1), "never materialized"),
  ],
)
def test_corrupt_or_missing_native_observations_cannot_pass(
  output: bytes | None, flags: tuple[int, int] | None, field: str
) -> None:
  assert any(field in error for error in grade_output(b"\x80\x3f", output, (0x10, 1), flags))


def test_verified_zero_flags_are_not_a_missing_snapshot() -> None:
  assert grade_output(b"\x00\x00", b"\x00\x00", (0, 0), (0, 0)) == []
  assert grade_output(b"\x00\x00", b"\x00\x00", (0, 0), None) != []
