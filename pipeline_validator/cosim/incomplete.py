"""Run-level INCOMPLETE terminal record for cosim runs (C040e / W1-05).

A run that crashes, times out, or ends with unclosed transport/ledger state is never dressed up
as a drained PASS: the harness writes exactly one ``incomplete.json`` (schema
``cn_cosim_incomplete/v1``) and neither ``report.json`` nor ``run_end.json`` is produced. The
absence of a valid ``run_end.json`` seal is itself an INCOMPLETE condition (W1 plan section 11.1
item 5), so consumers never have to trust a boolean.

The verdict family is always ``INCOMPLETE``; the precise variant names the mechanism:

- ``INCOMPLETE_FATAL``        -- the DUT/ABI reported or raised a fatal the run cannot recover from
- ``INCOMPLETE_TIMEOUT``      -- the cycle budget ran out before natural completion
- ``INCOMPLETE_UNCLOSED``     -- the Group stopped on its own but credit/ledger closure does not hold
- ``INCOMPLETE_PROTOCOL``     -- a Python-side protocol/invariant error broke the run mid-flight
- ``INCOMPLETE_SEAL_MISSING`` -- no ``run_end.json`` seal exists for the run at all

Determinism: the document is pure data (no timestamps, no addresses, no object ids), written with
sorted keys so repeated runs of the same failure produce byte-identical records.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SCHEMA = "cn_cosim_incomplete/v1"

VERDICTS = (
  "INCOMPLETE_FATAL",
  "INCOMPLETE_TIMEOUT",
  "INCOMPLETE_UNCLOSED",
  "INCOMPLETE_PROTOCOL",
  "INCOMPLETE_SEAL_MISSING",
)

# Canonical detail buckets of the residual pending set. Every entry is data only: stable identity
# fields (channel/txn/message type), never Python object references.
PENDING_STATES = (
  "g2t_outbox",  # Group -> Tile frames accepted into the backend but never fully accepted by the DUT
  "admission_ticket",  # a live admission transaction that never reached a terminal state
  "memory_reference",  # an L2 backing reference whose TERMINAL_ACK never arrived
  "program_obligation",  # an install/invalidate the residency ledger still owes
  "retirement_lane",  # native retirement records collected but never drained
  "deferred_mem_req",  # a MEM_REQ still waiting for its authority when the run broke
)


class IncompleteError(ValueError):
  """A malformed INCOMPLETE record: the diagnosis channel itself must never lie."""


def _clean_str_list(values: Iterable[Any], field: str) -> list[str]:
  out: list[str] = []
  for value in values:
    if not isinstance(value, str) or not value:
      raise IncompleteError(f"{field} entries must be non-empty strings, got {value!r}")
    out.append(value)
  return sorted(set(out))


def _clean_pending(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for entry in entries:
    if not isinstance(entry, Mapping):
      raise IncompleteError(f"residual_pending entries must be mappings, got {type(entry).__name__}")
    state = entry.get("state")
    if state not in PENDING_STATES:
      raise IncompleteError(f"residual_pending state must be one of {PENDING_STATES}, got {state!r}")
    clean: dict[str, Any] = {"state": state}
    for key, value in entry.items():
      if key == "state":
        continue
      if isinstance(value, bool) or value is None:
        clean[key] = value
      elif isinstance(value, int):
        if value < 0:
          raise IncompleteError(f"residual_pending.{key} must be non-negative, got {value}")
        clean[key] = value
      elif isinstance(value, str) and value:
        clean[key] = value
      else:
        raise IncompleteError(f"residual_pending.{key} has unsupported value {value!r}")
    out.append(dict(sorted(clean.items())))
  return sorted(out, key=lambda item: json.dumps(item, sort_keys=True))


def build_incomplete_document(
  *,
  verdict: str,
  cause: str,
  cycle: int,
  budget_cycles: int,
  timed_out: bool,
  credit_closed: bool,
  seq_closed: bool,
  bp_status: Mapping[str, Mapping[str, Any]],
  unclosed: Iterable[Any],
  residual_pending: Iterable[Mapping[str, Any]],
  retire_records_collected: int,
  fatal_details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Validate and assemble one deterministic ``cn_cosim_incomplete/v1`` document.

    ``credit_closed``/``seq_closed`` are the transport closure booleans of the whole run (ANDed
    over tiles): credit conservation held and every credit returned, and no message sequence gap
    was ever observed. ``bp_status`` maps ``str(tile_id)`` to the final ``bp_status`` snapshot of
    that tile's link.
    """
  if verdict not in VERDICTS:
    raise IncompleteError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
  if not isinstance(cause, str) or not cause:
    raise IncompleteError("cause must be a non-empty string")
  for name, value in (
    ("cycle", cycle),
    ("budget_cycles", budget_cycles),
    ("retire_records_collected", retire_records_collected),
  ):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
      raise IncompleteError(f"{name} must be a non-negative int, got {value!r}")
  for name, value in (
    ("timed_out", timed_out),
    ("credit_closed", credit_closed),
    ("seq_closed", seq_closed),
  ):
    if type(value) is not bool:
      raise IncompleteError(f"{name} must be a bool, got {value!r}")
  status: dict[str, dict[str, Any]] = {}
  for tile_key, snap in sorted(bp_status.items(), key=lambda item: int(item[0])):
    if not str(int(tile_key)) == str(tile_key):
      raise IncompleteError(f"bp_status keys must be decimal tile ids, got {tile_key!r}")
    if not isinstance(snap, Mapping):
      raise IncompleteError(f"bp_status[{tile_key}] must be a mapping")
    clean_snap: dict[str, Any] = {}
    for key, value in snap.items():
      if isinstance(value, bool) or isinstance(value, int) or (isinstance(value, str) and value):
        clean_snap[key] = value
      elif value is None:
        continue  # optional fields that never materialized are simply absent
      else:
        raise IncompleteError(f"bp_status[{tile_key}].{key} has unsupported value {value!r}")
    status[str(tile_key)] = dict(sorted(clean_snap.items()))
  fatal = None
  if fatal_details is not None:
    fatal = {
      str(tile): dict(sorted((str(k), v) for k, v in detail.items()))
      for tile, detail in sorted(fatal_details.items(), key=lambda item: str(item[0]))
      if isinstance(detail, Mapping)
    }
  document = {
    "schema": SCHEMA,
    "verdict": verdict,
    "verdict_family": "INCOMPLETE",
    "cause": cause,
    "cycle": cycle,
    "budget_cycles": budget_cycles,
    "timed_out": timed_out,
    "exit_state": "no_controlled_completion",
    "run_end_seal": "absent",
    "credit_closed": credit_closed,
    "seq_closed": seq_closed,
    "bp_status": status,
    "unclosed": _clean_str_list(unclosed, "unclosed"),
    "residual_pending": _clean_pending(residual_pending),
    "retire_records_collected": retire_records_collected,
  }
  if fatal:
    document["fatal_details"] = fatal
  return document


def write_incomplete(out_dir: Path, document: Mapping[str, Any]) -> Path:
  """Persist ``incomplete.json``; refuses to overwrite a report seal or a previous diagnosis."""
  if document.get("schema") != SCHEMA:
    raise IncompleteError(f"document schema must be {SCHEMA}, got {document.get('schema')!r}")
  out_dir = Path(out_dir)
  # One verdict per evidence directory: a PASS seal beside an INCOMPLETE diagnosis (or two
  # diagnoses) could let a stale seal pass for the evidence of a failed rerun.
  held = [name for name in ("run_end.json", "incomplete.json") if (out_dir / name).exists()]
  if held:
    raise IncompleteError(
      f"refusing to write incomplete.json into {out_dir}: it already holds {', '.join(held)}; "
      "evidence directories are single-attempt, use a fresh directory"
    )
  out_dir.mkdir(parents=True, exist_ok=True)
  path = out_dir / "incomplete.json"
  path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return path


def load_incomplete(path: Path) -> dict[str, Any]:
  """Re-read and validate a persisted record (consumers and tests share one parser)."""
  document = json.loads(Path(path).read_text(encoding="utf-8"))
  if not isinstance(document, dict) or document.get("schema") != SCHEMA:
    raise IncompleteError(f"{path} is not a {SCHEMA} document")
  if document.get("verdict") not in VERDICTS:
    raise IncompleteError(f"{path} carries an unknown verdict {document.get('verdict')!r}")
  return document
