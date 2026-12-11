"""Fail-closed reference model of the cn_cu_observation/v1 capture boundary.

Implements exactly what the W7 contract fixes and nothing more: a bounded host capture that
must be negotiated before the run, fail-closed overflow (INCOMPLETE, never silent
truncation, never functional backpressure), 32-bit unsigned counters where 2^32-1 is a legal
count and the 2^32-th fire is OVERFLOW without wraparound, and the design-vs-measured
attribution rule. Counter width, verdicts and tap names are read from the contract YAML —
this module adds no policy of its own.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

CONTRACT = Path(__file__).with_name("cu_perf_observation_contract_v1.yaml")
REQUIRED_REQUEST_FIELDS = ("run", "max_edges", "max_edge_records", "max_row_bytes", "max_total_bytes")
STREAM_SCHEMA = "cn_cu_edges/v1"
MEASURED_TAPS = ("dispatch_accept", "falu_issue_block", "result_return_block", "valid_lane_row")


class ObservationError(Exception):
  """Capture/attribution violation; coded so tests can tell classes apart."""

  def __init__(self, code: str, detail: str) -> None:
    super().__init__(f"{code}: {detail}")
    self.code = code
    self.detail = detail


def load() -> dict[str, Any]:
  return yaml.safe_load(CONTRACT.read_bytes())


def counter_width(contract: dict[str, Any] | None = None) -> int:
  return int((contract or load())["stream"]["counters"]["width_bits"])


class Counter:
  """Unsigned width-W counter: 2^W-1 accepted, the 2^W-th fire is OVERFLOW, never wraps."""

  def __init__(self, width: int) -> None:
    self.at_max = (1 << width) - 1
    self.value = 0
    self.overflow = False

  def fire(self, times: int = 1) -> None:
    if times < 0:
      raise ObservationError("CU_COUNTER_NEGATIVE", "counters only count up")
    total = self.value + times
    if total <= self.at_max:
      self.value = total  # at-max (2^W-1) is a legal observed count
      return
    self.value = self.at_max
    self.overflow = True  # the 2^W-th fire is OVERFLOW; the counter never wraps


class CaptureSession:
  """One run's bounded observation capture (per contract ``capture``)."""

  def __init__(self, run: str, contract: dict[str, Any] | None = None) -> None:
    self.contract = contract or load()
    self.run = run
    self.width = counter_width(self.contract)
    self.request: dict[str, Any] | None = None
    self.rows: list[dict[str, Any]] = []
    self.row_bytes = 0
    self.overflown = False
    self.sealed: dict[str, Any] | None = None
    self.released = False
    self.counters: dict[str, Counter] = {}

  def negotiate(self, request: dict[str, Any]) -> dict[str, Any]:
    if self.sealed is not None or self.released:
      raise ObservationError("CU_CAPTURE_REQUEST_LATE", "capture already sealed or released")
    if self.request is not None or self.rows:
      raise ObservationError("CU_CAPTURE_REQUEST_LATE", "a request already exists or rows were captured")
    for field in REQUIRED_REQUEST_FIELDS:
      if field not in request:
        raise ObservationError("CU_CAPTURE_REQUEST_UNBOUNDED", f"missing {field}")
    if request["run"] != self.run:
      raise ObservationError("CU_CAPTURE_RUN_MISMATCH", f"{request['run']!r} != {self.run!r}")
    for field in REQUIRED_REQUEST_FIELDS[1:]:
      value = request[field]
      if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ObservationError("CU_CAPTURE_REQUEST_UNBOUNDED", f"{field}={value!r} is not a positive bound")
    self.request = {field: request[field] for field in REQUIRED_REQUEST_FIELDS}
    self.request["request_sha256"] = hashlib.sha256(
      json.dumps(self.request, sort_keys=True).encode()
    ).hexdigest()
    return dict(self.request)

  def add_row(self, row: dict[str, Any]) -> None:
    if self.sealed is not None or self.released:
      raise ObservationError("CU_CAPTURE_SEALED", "capture is sealed; appending is a contract fault")
    if self.request is None:
      raise ObservationError("CU_CAPTURE_NO_REQUEST", "no negotiated bounded capture request")
    if row.get("run") != self.run:
      raise ObservationError("CU_CAPTURE_RUN_MISMATCH", "cross-run row stitching")
    edge = row.get("edge")
    if not isinstance(edge, int) or isinstance(edge, bool) or edge < 0:
      raise ObservationError("CU_CAPTURE_BAD_EDGE", f"edge={edge!r} is not a DUT edge ordinal")
    if edge >= self.request["max_edges"]:
      # the per-run edge cap is the negotiated request, never a cycle budget
      self.overflown = True
      raise ObservationError("CU_CAPTURE_OVERFLOW", f"edge {edge} reached the negotiated max_edges")
    blob = json.dumps(row, sort_keys=True).encode()
    if len(blob) > self.request["max_row_bytes"]:
      # a row that can never fit the negotiated bound is an overflow condition, not truncation
      self.overflown = True
      raise ObservationError("CU_CAPTURE_OVERFLOW", f"row needs {len(blob)}B > max_row_bytes")
    if len(self.rows) >= self.request["max_edge_records"] or (
      self.row_bytes + len(blob) > self.request["max_total_bytes"]
    ):
      self.overflown = True  # fail closed: refuse the row, keep the retained ones
      raise ObservationError("CU_CAPTURE_OVERFLOW", "negotiated bound reached")
    self.rows.append(row)
    self.row_bytes += len(blob)
    for key in (row["kind"], f"|{row['kind']}|"):
      self.counters.setdefault(key, Counter(self.width)).fire()

  def seal(self) -> dict[str, Any]:
    if self.sealed is not None:
      raise ObservationError("CU_CAPTURE_SEALED", "already sealed")
    body = json.dumps(self.rows, sort_keys=True).encode()
    self.sealed = {
      "schema": STREAM_SCHEMA,
      "run": self.run,
      "complete": not self.overflown,
      "records": len(self.rows),
      "overflow": self.overflown,
      "capture_request_sha256": self.request["request_sha256"] if self.request else None,
      "records_sha256": hashlib.sha256(body).hexdigest(),
      "counters": {name: c.value for name, c in sorted(self.counters.items())},
      "counter_overflow": {name: c.overflow for name, c in sorted(self.counters.items()) if c.overflow},
    }
    return dict(self.sealed)

  def release(self) -> str:
    """Host frees capture memory only after the sealed digests are persisted."""
    if self.sealed is None:
      raise ObservationError("CU_CAPTURE_NOT_SEALED", "seal before release")
    if self.released:
      raise ObservationError("CU_CAPTURE_SEALED", "already released")
    self.released = True
    return self.sealed["records_sha256"]


def observation_verdict(sealed: dict[str, Any]) -> tuple[str, str | None]:
  """Verdict rules of the contract: overflow/missing material is INCOMPLETE, never a rescue."""
  if not sealed.get("capture_request_sha256"):
    return "INCOMPLETE", "missing capture request"
  if sealed.get("overflow") or sealed.get("counter_overflow"):
    return "INCOMPLETE", "capture overflow (fail closed; retained rows are diagnostic only)"
  if not sealed.get("complete", False):
    return "INCOMPLETE", "incomplete capture"
  return "facts_only", None


def perf_verdict(
  sealed: dict[str, Any], threshold_registration: dict[str, Any] | None
) -> tuple[str, str | None]:
  """No registered threshold -> facts only; this contract approves no perf PASS/FAIL."""
  verdict, reason = observation_verdict(sealed)
  if verdict != "facts_only":
    return verdict, reason
  if threshold_registration is None:
    return "facts_only", "CU_NO_REGISTERED_THRESHOLD"
  threshold = threshold_registration.get("pre_registered_threshold")
  if not isinstance(threshold, (int, float)) or isinstance(threshold, bool):
    raise ObservationError("CU_ZERO_PLACEHOLDER", "threshold placeholder is not a number")
  if threshold == 0:
    raise ObservationError("CU_ZERO_PLACEHOLDER", "zero is a forbidden placeholder (cn_perf_gates/v1)")
  if not str(threshold_registration.get("threshold_source") or "").strip():
    raise ObservationError("CU_THRESHOLD_NO_REASON", "a registered threshold needs a stated reason")
  return "measured", None


def claim_service(basis: dict[str, Any]) -> None:
  """Design-vs-measured attribution rule (contract ``attribution``)."""
  measured_rows = basis.get("measured_rows")
  if not isinstance(measured_rows, list) or not measured_rows:
    raise ObservationError("CU_DESIGN_AS_MEASURED", "no measured cn_cu_edges/v1 rows cited")
  for row in measured_rows:
    if row.get("schema") != STREAM_SCHEMA:
      raise ObservationError("CU_DESIGN_AS_MEASURED", "cited rows are not cn_cu_edges/v1 rows")
  if basis.get("tap_source") not in MEASURED_TAPS:
    raise ObservationError(
      "CU_DESIGN_AS_MEASURED", f"tap_source {basis.get('tap_source')!r} is not a measured readback tap"
    )
  if basis.get("design_only") or basis.get("variant_keyed"):
    raise ObservationError("CU_DESIGN_AS_MEASURED", "a design declaration is not evidence of service")


def check_contract_has_no_threshold(contract: dict[str, Any] | None = None) -> None:
  """The contract itself must not invent thresholds: value stays unresolved."""
  contract = contract or load()
  policy = contract["threshold_policy"]
  if policy["value"] != "unresolved":
    raise ObservationError("CU_THRESHOLD_INVENTED", f"threshold_policy.value={policy['value']!r}")
  if policy["perf_approval_by_this_contract"] is not False:
    raise ObservationError("CU_THRESHOLD_INVENTED", "contract must not grant perf approval")

  def forbidden(value: Any) -> bool:
    return value is False or value == "forbidden"

  if not forbidden(policy["zero_placeholder"]) or not forbidden(policy["chosen_after_data"]):
    raise ObservationError("CU_THRESHOLD_INVENTED", "placeholder/after-data rules must stay forbidden")
  for banned in ("pre_registered_threshold", "threshold_value"):
    if banned in policy:
      raise ObservationError("CU_THRESHOLD_INVENTED", banned)
