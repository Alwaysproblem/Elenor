"""T043-Q cohort reader: the one launch policy, read from W1, P1 and the Group transcript.

The probe is the last dispatched Task. Only a dual-chain peer (``case.programs``) lets
``AFTER_PEER_INPUT`` hold the probe FINAL until Group receives the peer's wire INPUT_RELEASED.
``DISPATCH_ORDER`` and a single-chain peer keep the probe FINAL ahead of that release.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, owner_key, uint
from pipeline_validator.cosim.tile_port import TaskKey

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_peak_plan import Experiment

DISPATCH_ORDER = "all_programs_ready_then_dispatch_order"
AFTER_PEER_INPUT = "dual_chain_peer_input_released"
_FINAL, _READY, _SIGNAL = "TASK_COMMIT_FINAL", "PROGRAM_READY", "PHASE_SIGNAL"
_IN, _OUT = "input_released", "output_ready"  # P1 phase_signal index 0 and 1
_KEY = tuple(TaskKey.__dataclass_fields__)


def check_cohort(
  *,
  policy: str,
  case: Experiment,
  report: dict,
  window: dict,
  messages: list[dict],
  task_events: list[dict],
  phases: list[dict],
) -> dict:
  """Return the FINAL edges in dispatch order, plus the peer release edge where it gates the probe."""
  if policy not in (DISPATCH_ORDER, AFTER_PEER_INPUT):
    raise CaptureError("input_error", "unknown launch policy")

  def key(fields: dict) -> tuple[int, ...]:
    return tuple(uint(fields, name) for name in _KEY)

  # Verified admissions: one generation per Context, one Task per key.
  by_key: dict[tuple[int, ...], tuple[int, ...]] = {}
  for record in window["admissions"]:
    owner = owner_key(record["owner"])
    if owner[3:] in by_key:
      fail("ambiguous admitted TaskKey")
    by_key[owner[3:]] = owner
  if len(by_key) != 1 + int(case.instance > 0):
    raise CaptureError("INCOMPLETE", "wrong number of admitted calibration Tasks")
  owners = set(by_key.values())

  def signal(fields: dict, origin: str) -> tuple[tuple[int, ...], str]:
    """A raw PHASE_SIGNAL is exactly the complete TaskKey and its direction, nothing added."""
    if set(_KEY) - fields.keys():
      raise CaptureError("INCOMPLETE", f"{origin} PHASE_SIGNAL lacks a TaskKey field")
    if fields.keys() != {*_KEY, "direction"}:
      fail(f"{origin} PHASE_SIGNAL is not exactly a TaskKey and its direction")
    owner, direction = by_key.get(key(fields)), fields["direction"]
    if owner is None or direction not in (_IN, _OUT):
      fail(f"{origin} PHASE_SIGNAL names an unadmitted TaskKey or an unknown direction")
    return owner, direction

  finals: dict[tuple[int, ...], int] = {}
  ready: list[int] = []
  wire: dict[tuple[tuple[int, ...], str], int] = {}
  for row in messages:
    kind, fields = row["type"], row["fields"]
    if kind == _FINAL:
      # W1 carries the Context but no Tile; the TaskKey must name that same admitted owner.
      task = key(fields)
      if task not in by_key:
        fail("TASK_COMMIT_FINAL names an unadmitted TaskKey")
      owner = by_key[task]
      if owner[1:3] != (uint(fields, "ctx_slot", 1), uint(fields, "ctx_generation")):
        fail("TASK_COMMIT_FINAL names a different Context")
      if owner in finals:
        fail("duplicate TASK_COMMIT_FINAL")
      finals[owner] = uint(row, "edge", 32)
    elif kind == _READY:
      ready.append(uint(row, "edge", 32))
    elif kind == _SIGNAL:
      # A W1 signal has no Context: only its complete TaskKey names the owner.
      owner, direction = signal(fields, "W1")
      if (owner, direction) in wire:
        fail("duplicate PHASE_SIGNAL")
      wire[owner, direction] = uint(row, "edge", 32)

  transcript = [signal(e["fields"], "Group") for e in task_events if e["type"] == _SIGNAL]
  source: dict[tuple[tuple[int, ...], int], int] = {}
  for phase in phases:
    owner, index = owner_key(phase["owner"]), uint(phase, "index", 1)
    if owner not in owners:
      fail("P1 phase signal for an unadmitted owner")
    if (owner, index) in source:
      fail("duplicate P1 phase signal")
    source[owner, index] = uint(phase, "edge")

  if finals.keys() != owners:
    raise CaptureError("INCOMPLETE", "admitted Task without TASK_COMMIT_FINAL")
  if not ready:
    raise CaptureError("INCOMPLETE", "missing PROGRAM_READY")
  for owner in owners:
    if (owner, _IN) not in wire or (owner, _OUT) not in wire:
      raise CaptureError("INCOMPLETE", "Group did not receive both PHASE_SIGNAL frames of a Task")
    if (owner, 0) not in source or (owner, 1) not in source:
      raise CaptureError("INCOMPLETE", "missing P1 phase source of a Task")
  if list(wire) != transcript:
    fail("Group phase transcript differs from the W1 PHASE_SIGNAL frames")

  waves = report["wave_windows"]
  cohort = list(finals)
  if len(waves) != len(cohort):
    raise CaptureError("INCOMPLETE", "report waves differ from the admitted Tasks")
  dual = len(cohort) > 1 and case.programs[0].chains > 1
  if len(cohort) > 1 and uint(waves[0], "blocks") != case.programs[0].chains:
    raise CaptureError("input_error", "case and report disagree on the peer's chain count")
  if max(uint(w["program"], "ready_edge") for w in waves) != max(ready):
    fail("report PROGRAM_READY differs from W1")
  if not uint(report, "admission_edge") < max(ready) < min(finals.values()):
    fail("cold cohort did not wait for every PROGRAM_READY")
  if [o[5] for o in cohort] != list(range(len(cohort))):
    fail("TASK_COMMIT_FINAL is out of dispatch order")
  for owner, wave in zip(cohort, waves, strict=True):
    if owner[1:3] != (uint(wave, "ctx_slot", 1), uint(wave, "ctx_generation")):
      fail("report wave order differs from the FINAL order on W1")
    # One DUT edge scale: the P1 source precedes its W1 frame, both lie inside the Task's
    # lifetime, and OUTPUT_READY follows the last Y ACK. Cycles are never read as edges.
    if not (
      finals[owner]
      < source[owner, 0]
      <= wire[owner, _IN]
      < uint(wave, "final_l2_ack_edge")
      <= source[owner, 1]
      <= wire[owner, _OUT]
    ):
      fail("a phase signal left its Task's lifetime or preceded its last Y ACK")

  result: dict = {"final_edges": list(finals.values())}
  if len(cohort) == 1:
    return result
  peer, probe = cohort
  released = wire[peer, _IN]
  if policy == AFTER_PEER_INPUT and dual:
    if not finals[peer] < released < finals[probe]:
      fail("probe FINAL did not follow the peer's wire INPUT_RELEASED")
    result["peer_input_edge"] = released
  elif not finals[probe] < released:
    fail("probe FINAL did not precede the peer's wire INPUT_RELEASED")
  return result
