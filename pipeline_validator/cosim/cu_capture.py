"""Passive CU capture. Commit to an independent cold run's admission records before P0."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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

V4_PROBE_STREAMS: tuple[str, ...] = ("w4_payload", "w1_budget", "stall_and_am", "uce_issue", "mfe_w6")
V4_PRESERVED_RVV_FILES: tuple[str, ...] = ("rvv_service.jsonl", "rvv_falu_uop.jsonl", "rvv_supply.jsonl")
V4_DEFAULT_STREAM_LIMITS: dict[str, dict[str, int]] = {name: dict(N1_LIMITS) for name in V4_PROBE_STREAMS}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def evidence_digests(dest: Path) -> dict[str, str]:
  """Digest every raw member of one observed pair. The runner publishes exactly this list and an
  offline regrade recomputes it, so neither side keeps a private idea of what the evidence is."""
  digests = {
    f"{run}/{name}": file_sha256(dest / run / name) for run in ("normal", "passive") for name in EVIDENCE
  }
  digests.update({f"passive/{name}": file_sha256(dest / "passive" / name) for name in PASSIVE_ONLY})
  return digests


def evidence_digests_v4(
  dest: Path, *, include_rvv: bool = False, include_boundary: bool = False, output_names: Sequence[str] = ()
) -> dict[str, str]:
  """Digest all baseline pair files plus §6 V4 probe side-streams (and optional RVV/boundary/outputs)."""
  digests = evidence_digests(dest)
  if include_boundary:
    for run in ("normal", "passive"):
      digests[f"{run}/boundary.json"] = file_sha256(dest / run / "boundary.json")
  for name in output_names:
    for run in ("normal", "passive"):
      digests[f"{run}/{name}.bin"] = file_sha256(dest / run / f"{name}.bin")
  probe_dir = dest / "passive" / "probe"
  digests["passive/probe/request.json"] = file_sha256(probe_dir / "request.json")
  for stream in V4_PROBE_STREAMS:
    digests[f"passive/probe/{stream}.jsonl"] = file_sha256(probe_dir / f"{stream}.jsonl")
  if include_rvv:
    for rvv_name in V4_PRESERVED_RVV_FILES:
      digests[f"passive/probe/{rvv_name}"] = file_sha256(probe_dir / rvv_name)
  return digests


@contextmanager
def scoped_v4_probe_env(probe_dir: Path | None, supply_run_hex32: str | None = None) -> Iterator[None]:
  """Scope CN041_PROBE_DIR and CN_RVV_SUPPLY_RUN strictly to the passive bind call.

  When ``probe_dir`` is None (normal run), both variables are cleared so normal runs stay
  completely uninstrumented even if the caller's shell exported them.
  """
  prev_dir = os.environ.get("CN041_PROBE_DIR")
  prev_run = os.environ.get("CN_RVV_SUPPLY_RUN")
  try:
    if probe_dir is None:
      os.environ.pop("CN041_PROBE_DIR", None)
      os.environ.pop("CN_RVV_SUPPLY_RUN", None)
    else:
      probe_dir.mkdir(parents=True, exist_ok=True)
      os.environ["CN041_PROBE_DIR"] = str(probe_dir)
      if supply_run_hex32 is not None:
        os.environ["CN_RVV_SUPPLY_RUN"] = _validated_nonce(supply_run_hex32)
      else:
        os.environ.pop("CN_RVV_SUPPLY_RUN", None)
    yield
  finally:
    if prev_dir is None:
      os.environ.pop("CN041_PROBE_DIR", None)
    else:
      os.environ["CN041_PROBE_DIR"] = prev_dir
    if prev_run is None:
      os.environ.pop("CN_RVV_SUPPLY_RUN", None)
    else:
      os.environ["CN_RVV_SUPPLY_RUN"] = prev_run


def v4_stream_request_digest(run: str, stream: str, bounds: dict[str, int]) -> str:
  """Canonical SHA-256 matching cn_v4_probe.inc's per-stream capture_request_digest."""
  payload = {
    "max_edge_records": int(bounds["max_edge_records"]),
    "max_edges": int(bounds["max_edges"]),
    "max_row_bytes": int(bounds["max_row_bytes"]),
    "max_total_bytes": int(bounds["max_total_bytes"]),
    "run": run,
    "stream": stream,
  }
  encoded = json.dumps(payload, sort_keys=True).encode("ascii")
  return hashlib.sha256(encoded).hexdigest()


def open_v4_probe(
  abi: CnAbi, probe_dir: Path, run: str, stream_limits: dict[str, dict[str, int]] | None = None
) -> dict[str, Any]:
  """Open the 5 independently bounded §6 V4 probe streams before P0 and record probe/request.json.

  Leaves passive/request.json (cn_cu_capture_request/v1) completely untouched.
  """
  if not isinstance(run, str) or not _HEX64_RE.fullmatch(run):
    raise CaptureError("input_error", f"invalid 64-hex run identity: {run!r}")
  limits_in = V4_DEFAULT_STREAM_LIMITS if stream_limits is None else stream_limits
  if not isinstance(limits_in, dict) or set(limits_in) != set(V4_PROBE_STREAMS):
    raise CaptureError("input_error", "stream_limits must specify exactly the 5 V4 probe streams")

  flat_limits: list[int] = []
  streams_meta: dict[str, dict[str, Any]] = {}
  for stream in V4_PROBE_STREAMS:
    raw_bounds = limits_in[stream]
    if not isinstance(raw_bounds, dict) or set(raw_bounds) != set(REQUIRED_REQUEST_FIELDS[1:]):
      raise CaptureError("input_error", f"stream {stream} must provide the four capture bounds")
    try:
      bounds = CaptureSession(run).negotiate({"run": run, **raw_bounds})
    except ObservationError as exc:
      raise CaptureError("INCOMPLETE", f"{stream}: {exc}") from exc
    vals = [bounds[k] for k in REQUIRED_REQUEST_FIELDS[1:]]
    if any(n >= 1 << 64 for n in vals):
      raise CaptureError("input_error", f"{stream}: native capture limits exceed uint64")
    flat_limits.extend(vals)
    streams_meta[stream] = {
      "max_edges": bounds["max_edges"],
      "max_edge_records": bounds["max_edge_records"],
      "max_row_bytes": bounds["max_row_bytes"],
      "max_total_bytes": bounds["max_total_bytes"],
      "request_sha256": v4_stream_request_digest(run, stream, bounds),
    }

  fn = getattr(abi._lib, "bp_cu_v4_probe_open_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no native V4 probe provider")
  fn.restype = ctypes.c_int
  fn.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_uint8),
    ctypes.POINTER(ctypes.c_uint64),
    ctypes.c_uint32,
  ]
  probe_dir.mkdir(parents=True, exist_ok=True)
  identity = (ctypes.c_uint8 * 32).from_buffer_copy(bytes.fromhex(run))
  limits_arr = (ctypes.c_uint64 * len(flat_limits))(*flat_limits)
  rc = fn(abi._sim, os.fsencode(probe_dir), identity, limits_arr, len(V4_PROBE_STREAMS))
  if rc != CN_OK:
    raise CaptureError("INCOMPLETE", f"v4 probe open refused before P0: rc={rc}")

  request_doc = {"schema": "cn_cu_v4_probe_request/v1", "run": run, "streams": streams_meta}
  (probe_dir / "request.json").write_text(json.dumps(request_doc, sort_keys=True, indent=2) + "\n")
  return request_doc


def emit_v4_w1_event(
  abi: CnAbi,
  *,
  link_beat: int | None,
  owner: dict[str, Any],
  event_kind: str,
  program_epoch: int,
  ticket_key: int,
  reserved_pairs: int,
  free_pairs: int,
  reserved_terminals: int,
  free_terminals: int,
  phase_grant_mask: int,
  last_use_locked: int = 0,
  host_cycle: int = -1,
) -> None:
  """Log a read-only Group W1 event into probe/w1_budget.jsonl via bp_cu_v4_probe_w1_event_v1."""
  fn = getattr(abi._lib, "bp_cu_v4_probe_w1_event_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no native V4 W1 probe logger")
  fn.restype = ctypes.c_int
  fn.argtypes = [
    ctypes.c_void_p,
    ctypes.c_int64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_char_p,
    ctypes.c_uint64,
    ctypes.c_uint64,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_uint32,
    ctypes.c_int64,
  ]
  tk = owner.get("task_key", {})
  lb = -1 if link_beat is None else int(link_beat)
  rc = fn(
    abi._sim,
    lb,
    int(owner.get("ctx_slot", 0)),
    int(owner.get("ctx_generation", 0)),
    int(tk.get("launch_generation", 0)),
    int(tk.get("root_launch_generation", 0)),
    int(tk.get("dispatch_ordinal", 0)),
    int(tk.get("task_id", 0)),
    int(tk.get("context_handle", 0)),
    event_kind.encode("ascii"),
    int(program_epoch),
    int(ticket_key),
    int(reserved_pairs),
    int(free_pairs),
    int(reserved_terminals),
    int(free_terminals),
    int(phase_grant_mask),
    1 if last_use_locked else 0,
    int(host_cycle),
  )
  if rc != CN_OK:
    raise CaptureError("INCOMPLETE", f"v4 W1 probe event rejected: rc={rc}")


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


def start_passive_v4(
  abi: CnAbi,
  out: Path,
  normal: Path,
  inputs: dict,
  limits: dict[str, int],
  *,
  stream_limits: dict[str, dict[str, int]] | None = None,
  nonce: str | None = None,
) -> tuple[str, dict[str, Any]]:
  """Start baseline passive capture (preserving cn_cu_edges/v1 + request.json) and open V4 probes."""
  start_passive(abi, out, normal, inputs, limits, nonce=nonce)
  run = str(json.loads((out / "request.json").read_bytes())["run"])
  req_doc = open_v4_probe(abi, out / "probe", run, stream_limits=stream_limits)
  return run, req_doc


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
