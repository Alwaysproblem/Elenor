"""W7 v2 measurement rules for independently reconstructed observations, never a grant.

The checker, not the runner, supplies the comparison rows and the measured work.
A subject digest binds review artifacts; it does not authenticate either reviewer.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError

CONTRACT = Path(__file__).with_name("cu_perf_observation_contract_v2.yaml")
# Separate from the legacy G1 set. An input file must not choose its own authority.
CONTRACT_SHA256 = "18275dd7db2d99f73d88cef0524fdff20892fbe2de0feee503e0b3f70ed1d8b7"
_H = CONTRACT.parents[2]
_DIGEST = re.compile(r"[0-9a-f]{64}")
_NONCE = re.compile(r"[0-9a-f]{32}")


def _identity(value: str, name: str, pattern: re.Pattern[str] = _DIGEST) -> None:
  if not isinstance(value, str) or not pattern.fullmatch(value) or not value.strip("0"):
    raise ObservationError("input_error", f"invalid {name}")


def _read_pin(path: Path, expected: str) -> bytes:
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise ObservationError("INCOMPLETE", f"missing contract input {path.name}") from exc
  if hashlib.sha256(raw).hexdigest() != expected:
    raise ObservationError("input_error", f"contract drift: {path.name}")
  return raw


def load() -> dict[str, Any]:
  """The observation rules and legacy prohibitions are not fields of the submitted registration."""
  contract: dict[str, Any] = yaml.safe_load(_read_pin(CONTRACT, CONTRACT_SHA256))
  for rel, pin in contract["authority"]["legacy_inputs"].items():
    _read_pin(_H / rel, pin)
  return contract


def subject_sha256(artifacts: Mapping[str, str]) -> str:
  """Bind the exact set of independently hashed blobs, before reviews and before the batch nonce."""
  rules = load()["registration"]
  if set(artifacts) != set(rules["artifacts"]):
    raise ObservationError("input_error", "registration artifact set differs from the contract")
  for name, pin in artifacts.items():
    _identity(pin, name)
  doc = {
    "schema": rules["subject_schema"],
    "contract_sha256": CONTRACT_SHA256,
    "artifacts": dict(artifacts),
  }
  return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def threshold(name: str, value: object) -> Fraction:
  """Decode a positive reduced bound, not a percentage, float, suggestion or default."""
  if name not in load()["registration"]["threshold_fields"]:
    raise ObservationError("input_error", "unknown threshold")
  if (
    not isinstance(value, list)
    or len(value) != 2
    or any(type(n) is not int or n <= 0 for n in value)
    or math.gcd(*value) != 1
  ):
    raise ObservationError("input_error", f"{name} requires a positive reduced rational [p,q]")
  bound = Fraction(*value)
  if name == "minimum_effective_mac_utilization" and bound > 1:
    raise ObservationError("input_error", "minimum utilization exceeds theoretical peak")
  return bound


@dataclass(frozen=True, slots=True)
class ComparisonRow:
  """The invariant controls digest excludes only the predeclared axis of this comparison."""

  controls_sha256: str
  work: int


@dataclass(frozen=True, slots=True)
class Sample:
  """One reconstructed pair. Keep the original, including a failure, in the full batch ledger."""

  batch: str
  registration_sha256: str
  row: str
  temperature: str
  repetition: int
  normal_run: str
  passive_run: str
  observed: ComparisonRow
  edges: int
  enqueue_through_ack: int
  functional: str


@dataclass(frozen=True, slots=True)
class Series:
  samples: tuple[Sample, ...]

  @property
  def edges(self) -> int:
    return sorted(s.edges for s in self.samples)[1]

  @property
  def enqueue_through_ack(self) -> int:
    return sorted(s.enqueue_through_ack for s in self.samples)[1]

  @property
  def throughput(self) -> Fraction:
    return Fraction(self.samples[0].observed.work, self.edges)


def summarize(
  batch: str, registration_sha256: str, rows: Mapping[str, ComparisonRow], samples: Iterable[Sample]
) -> dict[tuple[str, str], Series]:
  """Require the exact population, not the subset of rows that finished or met a target."""
  _identity(batch, "batch", _NONCE)
  _identity(registration_sha256, "registration")
  if not rows:
    raise ObservationError("input_error", "empty measurement matrix")
  rules = load()["sampling"]
  ids = rules["repetition_ids"]
  cells: dict[tuple[str, str], dict[int, Sample]] = {}
  for row, expected in rows.items():
    if not isinstance(row, str) or not row.strip() or type(expected.work) is not int or expected.work <= 0:
      raise ObservationError("input_error", "invalid registered row or work")
    _identity(expected.controls_sha256, "comparison controls")
    for temperature in rules["repetitions"]:
      cells[row, temperature] = {}
  runs: set[str] = set()
  ineligible: tuple[int, str, str] | None = None
  priority = {code: i for i, code in enumerate(("input_error", "FAIL", "INCOMPLETE"))}
  for sample in samples:
    if sample.batch != batch or sample.registration_sha256 != registration_sha256:
      raise ObservationError("input_error", "mixed batch or registration")
    if not isinstance(sample.row, str) or not isinstance(sample.temperature, str):
      raise ObservationError("input_error", "invalid sample identity")
    cell = cells.get((sample.row, sample.temperature))
    i = sample.repetition
    if cell is None or type(i) is not int or i not in ids or i in cell:
      raise ObservationError("input_error", "unexpected or duplicate sample key")
    if sample.functional != "PASS":
      code = sample.functional if sample.functional in ("FAIL", "INCOMPLETE") else "input_error"
      reason = (priority[code], code, sample.row)
      if ineligible is None or reason < ineligible:
        ineligible = reason
      cell[i] = sample
      continue
    for run in (sample.normal_run, sample.passive_run):
      _identity(run, "run", _NONCE)
      if run in runs:
        raise ObservationError("input_error", "reused run across modes, repetitions or rows")
      runs.add(run)
    if type(sample.observed.work) is not int or sample.observed != rows[sample.row]:
      raise ObservationError("input_error", "changed work or comparison controls")
    if (
      type(sample.edges) is not int
      or type(sample.enqueue_through_ack) is not int
      or not 0 < sample.edges <= sample.enqueue_through_ack
    ):
      raise ObservationError("input_error", "invalid inclusive duration or excluded queue time")
    cell[i] = sample
  if ineligible is not None:
    _, code, failed = ineligible
    raise ObservationError(code, f"ineligible functional result in {failed}")
  result = {}
  for key, group in cells.items():
    if len(group) != len(ids):
      missing = sorted(set(ids) - group.keys())
      raise ObservationError("INCOMPLETE", f"missing repetitions for {key}: {missing}")
    result[key] = Series(tuple(group[i] for i in ids))
  return result


@dataclass(frozen=True, slots=True)
class Change:
  throughput_gain: Fraction
  latency_regression: Fraction
  queued_latency_regression: Fraction


def compare(baseline: Series, candidate: Series) -> Change:
  """Compare complete equal-work cells. Preserve both primary and enqueue-inclusive regressions."""
  left, right = baseline.samples[0], candidate.samples[0]
  if (
    left.row == right.row
    or left.batch != right.batch
    or left.registration_sha256 != right.registration_sha256
    or left.temperature != right.temperature
    or left.observed != right.observed
  ):
    raise ObservationError("input_error", "unmatched comparison rows")
  return Change(
    candidate.throughput / baseline.throughput - 1,
    Fraction(candidate.edges, baseline.edges) - 1,
    Fraction(candidate.enqueue_through_ack, baseline.enqueue_through_ack) - 1,
  )
