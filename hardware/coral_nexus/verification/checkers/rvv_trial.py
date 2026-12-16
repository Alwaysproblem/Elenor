"""Only the authenticated session selects the grammar; labelled streams must echo that selection."""

from __future__ import annotations

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

# v1 selects the retiring-vset gate (bit 0); v2 selects LSU credits (bit 2)
# instead. Both experiments can independently select final-read publication.
CODES: dict[str, int] = {"H": 1, "G": 2, "HG": 3, "J": 4, "JG": 6}
TRIALS = ("R", "H", "G", "HG")
LSU_TRIALS = ("R", "J", "G", "JG")
ALL_TRIALS = ("R", *CODES)
WAIT_V2 = frozenset(t for t, code in CODES.items() if code & 1)
FAST_READ = frozenset(t for t, code in CODES.items() if code & 2)
LSU_MODES = frozenset(t for t, code in CODES.items() if code & 4)


def check_trial(trial: object, name: str) -> None:
  if type(trial) is not str or trial not in ALL_TRIALS:
    raise CaptureError("input_error", f"invalid {name}")
