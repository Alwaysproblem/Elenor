"""Passive CU capture. Commit to an independent cold run's admission records before P0."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import (
  CONTRACT,
  REQUIRED_REQUEST_FIELDS,
  CaptureSession,
  ObservationError,
)

from .abi import CN_OK, CnAbi
from .admission import AdmissionTicket

# Independent host storage limits, not the Group watchdog or expected execution length.
N1_LIMITS = {
  "max_edges": 1 << 20,
  "max_edge_records": 1 << 20,
  "max_row_bytes": 16 << 10,
  "max_total_bytes": 256 << 20,
}


def file_sha256(path: Path) -> str:
  with path.open("rb") as f:
    return hashlib.file_digest(f, "sha256").hexdigest()


EVIDENCE = ("manifest.json", "window.json", "services.json", "retirements.jsonl")
PASSIVE_ONLY = ("request.json", "edges.jsonl")


def evidence_digests(dest: Path) -> dict[str, str]:
  """Digest every raw member of one observed pair. The runner publishes exactly this list and an
  offline regrade recomputes it, so neither side keeps a private idea of what the evidence is."""
  digests = {
    f"{run}/{name}": file_sha256(dest / run / name) for run in ("normal", "passive") for name in EVIDENCE
  }
  digests.update({f"passive/{name}": file_sha256(dest / "passive" / name) for name in PASSIVE_ONLY})
  return digests


def admission_record(ticket: AdmissionTicket) -> dict[str, Any]:
  """Use W1's real FINAL and RESOURCE_UPDATE, not guessed cold generation numbers."""
  return {
    "owner": {
      "task_key": dict(ticket.key.to_wire_fields()),
      "tile_id": ticket.tile_id,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation,
    },
    "frame_generation": ticket.arena_alloc_gen,
    "bindings": list(ticket.bind_descs or ()),
  }


def capture_inputs(
  library: Path,
  config: Path,
  root: Path,
  epoch: int,
  inputs: dict[str, bytes],
  scenario: dict[str, Any],
  oracle: Path | None,
) -> dict[str, Any]:
  """The backend already authenticates the library, materialization and hardware readback."""
  build = library.parent / "build_meta.json"
  meta = json.loads(build.read_bytes())
  tree = json.loads((library.parent / "work/materialize_manifest.json").read_bytes())
  return {
    "schema": "cn_cu_run_identity/v1",
    "source": tree["sources"],
    "work_tree_digest": tree["work_tree_digest"],
    "library_sha256": meta["library_sha256"],
    "build_sha256": file_sha256(build),
    "target_sha256": file_sha256(config),
    "observation_contract_sha256": file_sha256(CONTRACT),
    "release_sha256": file_sha256(root / "release.yaml"),
    "elf_sha256": {slot: file_sha256(root / slot / "image.elf") for slot in ("A", "B")},
    "program_epoch": epoch,
    "scenario": scenario,
    "inputs_sha256": {key: hashlib.sha256(data).hexdigest() for key, data in inputs.items()},
    "oracle_sha256": None if oracle is None else file_sha256(oracle),
    "numeric_profile_sha256": file_sha256(CONTRACT.parents[2] / "protocol/w3_numeric_profile_v1.yaml"),
    "residency": "cold",
    "threshold_registration_sha256": None,
  }


def _validated_nonce(nonce: str | None) -> str:
  if nonce is None:
    return uuid4().hex
  if not (
    isinstance(nonce, str)
    and len(nonce) == 32
    and nonce.strip("0")
    and all(c in "0123456789abcdef" for c in nonce)
  ):
    raise CaptureError("input_error", f"invalid session nonce: {nonce!r}")
  return nonce


def _manifest(
  out: Path, mode: str, inputs: dict, admissions: list[dict], *, nonce: str | None = None
) -> str:
  manifest = inputs | {"mode": mode, "nonce": _validated_nonce(nonce), "admissions": admissions}
  data = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
  (out / "manifest.json").write_bytes(data)
  return hashlib.sha256(data).hexdigest()


def open_capture(abi: CnAbi, path: Path, request: dict[str, Any]) -> None:
  """The C provider re-hashes the actual numeric limits. Never truncate ctypes inputs."""
  run = request["run"]
  try:
    bounds = CaptureSession(run).negotiate(request)
  except ObservationError as exc:
    raise CaptureError("INCOMPLETE", str(exc)) from exc
  limits = [bounds[k] for k in REQUIRED_REQUEST_FIELDS[1:]]
  if any(n >= 1 << 64 for n in limits):
    raise CaptureError("input_error", "native capture limits exceed uint64")
  fn = getattr(abi._lib, "bp_cu_capture_open_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no native CU edge provider")
  fn.restype = ctypes.c_int
  fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint8)] + [ctypes.c_uint64] * 4
  identity = (ctypes.c_uint8 * 32).from_buffer_copy(bytes.fromhex(run))
  rc = fn(abi._sim, os.fsencode(path), identity, *limits)
  if rc != CN_OK:
    raise CaptureError("INCOMPLETE", f"capture request refused before P0: rc={rc}")


def commit_passive(out: Path, normal: Path, inputs: dict, *, nonce: str | None = None) -> str:
  """Bind a fresh observation to the reference admissions before the first DUT edge."""
  baseline = json.loads((normal / "manifest.json").read_bytes())
  if baseline.pop("mode") != "normal":
    raise CaptureError("input_error", "the reference is not a normal run")
  admissions = baseline.pop("admissions")
  del baseline["nonce"]
  if inputs != baseline:
    raise CaptureError("input_error", "reference build, scenario or inputs differ")
  return _manifest(out, "passive", inputs, admissions, nonce=nonce)


def start_passive(
  abi: CnAbi, out: Path, normal: Path, inputs: dict, limits: dict[str, int], *, nonce: str | None = None
) -> None:
  if set(limits) != set(REQUIRED_REQUEST_FIELDS[1:]):
    raise CaptureError("input_error", "expected exactly the four capture bounds")
  run = commit_passive(out, normal, inputs, nonce=nonce)
  request = {"run": run, **limits}
  (out / "request.json").write_text(json.dumps(request, sort_keys=True) + "\n")
  open_capture(abi, out / "edges.jsonl", request)


def save_window(
  out: Path,
  *,
  passive: bool,
  inputs: dict,
  admissions: list[dict],
  first_edge: int,
  window: Any,
  flags: list[dict],
  outputs: dict[str, bytes],
  nonce: str | None = None,
) -> None:
  if not passive:
    _manifest(out, "normal", inputs, admissions, nonce=nonce)
  for name, data in outputs.items():
    (out / f"{name}.bin").write_bytes(data)
  (out / "retirements.jsonl").write_bytes(window.retire_bytes())
  metadata = {
    "admissions": admissions,
    "first_edge": first_edge,
    "status": window.status,
    "group_end_cycle": window.end_cycle,
    "flags": flags,
    "outputs": {key: hashlib.sha256(data).hexdigest() for key, data in outputs.items()},
    "closed": window.credit_closed and window.seq_closed and window.staged_clear and not window.unclosed,
    "incomplete": window.incomplete,
  }
  (out / "window.json").write_text(json.dumps(metadata, sort_keys=True, indent=2) + "\n")
