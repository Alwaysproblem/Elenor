"""Verify cross-artifact byte identities shared by the native grader and G2 gate."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def _sha(path: Path) -> str:
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_trace_link(directory: Path, capture_report: dict[str, Any]) -> None:
  # This pin comes from the case report covered by run_end, not from the selected trace.
  if capture_report.get("trace_evidence_sha256") != _sha(directory / "trace/evidence.json"):
    raise ValueError("native trace evidence does not match the sealed capture report")


def verify_oracle_links(directory: Path, launch_spec: Path, oracle: dict[str, Any]) -> None:
  run = oracle.get("run")
  if not isinstance(run, dict):
    raise ValueError("native oracle lacks a capture attestation")
  for label, ref, path in (
    ("launch spec", oracle.get("launch_spec"), launch_spec),
    ("run_end", run.get("run_end"), directory / "run_end.json"),
    ("retirements", run.get("retirements"), directory / "retirements.jsonl"),
  ):
    if not isinstance(ref, dict) or ref.get("sha256") != _sha(path):
      raise ValueError(f"native oracle {label} does not match the selected capture")
