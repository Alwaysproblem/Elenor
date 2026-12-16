"""Only the authenticated session selects the grammar; each v2 header must echo that selection."""

from __future__ import annotations

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

# bp_rvv_trial_v1: bit 0 relaxes ordered issue, bit 1 publishes the final read early.
CODES: dict[str, int] = {"H": 1, "G": 2, "HG": 3}
TRIALS: tuple[str, ...] = ("R", *CODES)
WAIT_V2: frozenset[str] = frozenset(t for t, code in CODES.items() if code & 1)
SUPPLY_V2: frozenset[str] = frozenset(t for t, code in CODES.items() if code & 2)


def check_trial(trial: object, name: str) -> None:
  if type(trial) is not str or trial not in TRIALS:
    raise CaptureError("input_error", f"invalid {name}")
