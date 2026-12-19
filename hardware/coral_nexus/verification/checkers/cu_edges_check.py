"""T012-A: independently bound windows and structural, not numerical, evidence."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as contract


class CaptureError(ValueError):
  def __init__(self, verdict: str, reason: str) -> None:
    super().__init__(f"{verdict}: {reason}")
    self.verdict = verdict


def _invalid(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  record = dict(pairs)
  if len(record) != len(pairs):
    _invalid("duplicate JSON key")
  return record


def _line(stream: BinaryIO, limit: int) -> tuple[dict[str, Any], int]:
  # read only one byte beyond the permitted JSON plus its LF; never read an unbounded line
  raw = stream.readline(limit + 2)
  if not raw or not raw.endswith(b"\n") or raw.endswith(b"\r\n") or len(raw) - 1 > limit:
    _invalid("missing, truncated or oversized JSONL record")
  try:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
  except CaptureError:
    raise
  except (ValueError, RecursionError) as exc:
    raise CaptureError("INCOMPLETE", "malformed UTF-8 JSONL record") from exc
  if not isinstance(obj, dict):
    _invalid("JSONL record is not an object")
  return obj, len(raw) - 1


def _framed_stream(
  path: Path,
  *,
  schema: str,
  request: dict[str, Any],
  run: str,
  identity_digest: str,
  first_edge: int,
  last_edge: int,
  instances: int,
) -> Iterator[dict[str, Any]]:
  """Shared strict framing: v1 request, negotiated bounds, dense per-edge rows, trailer and EOF.

  Every public reader fixes its own ``schema``; the v1 readers only ever pass the v1 stream schema.
  """
  if (
    not isinstance(run, str)
    or not run
    or not isinstance(identity_digest, str)
    or not re.fullmatch(r"[0-9a-f]{64}", identity_digest)
    or type(instances) is not int
    or not 1 <= instances <= 4  # T002 quota boundary; not a physical N>1 capability claim
    or type(first_edge) is not int
    or type(last_edge) is not int
    or not 0 <= first_edge <= last_edge
  ):
    raise CaptureError("input_error", "invalid independent identity or edge window")
  if not isinstance(request, dict):
    _invalid("missing capture request")
  if (
    set(request) - {*contract.REQUIRED_REQUEST_FIELDS, "schema"}
    or request.get("schema", "cn_cu_capture_request/v1") != "cn_cu_capture_request/v1"
  ):
    raise CaptureError("input_error", "unknown capture request schema or fields")
  session = contract.CaptureSession(run)
  try:
    bounds = session.negotiate(request)
  except contract.ObservationError as exc:
    verdict = "input_error" if exc.code == "CU_CAPTURE_RUN_MISMATCH" else "INCOMPLETE"
    raise CaptureError(verdict, str(exc)) from exc
  count = (last_edge - first_edge + 1) * instances
  if last_edge >= min(bounds["max_edges"], 1 << session.width) or count > bounds["max_edge_records"]:
    _invalid("independent window exceeds negotiated edge or record bound")
  header = {
    "schema": schema,
    "run_identity_digest": identity_digest,
    "capture_request_digest": bounds["request_sha256"],
  }
  remaining = bounds["max_total_bytes"]
  # Header and trailer are metadata, not data rows charged against the T002 payload budget.
  control_limit = 4096
  try:
    with path.open("rb") as stream:
      observed, _ = _line(stream, control_limit)
      if observed != header:
        raise CaptureError(
          "input_error", "stream header does not match independent schema/identity/request"
        )
      for edge in range(first_edge, last_edge + 1):
        seen = 0
        for _index in range(instances):
          # min also bounds readline's platform-sized argument for very large negotiated values.
          row, size = _line(stream, min(bounds["max_row_bytes"], remaining, sys.maxsize - 2))
          if "complete" in row or "overflow" in row:
            _invalid("early trailer or overflow")
          if not isinstance(row.get("run"), str) or not row["run"]:
            _invalid("missing run attribution")
          if row["run"] != run:
            raise CaptureError("FAIL", "cross-run stitching")
          if type(row.get("edge")) is not int or row["edge"] != edge:
            _invalid(f"non-dense window at edge {edge}")
          instance = row.get("instance")
          if type(row.get("tile")) is not int or row["tile"] != 0 or type(instance) is not int:
            _invalid("missing or invalid oneTile attribution")
          if not 0 <= instance < instances or seen & (1 << instance):
            _invalid(f"unexpected or repeated instance at edge {edge}")
          if "phase_generation" not in row or "owner" not in row:
            _invalid("missing common attribution fields")
          seen |= 1 << instance
          yield row
          remaining -= size
      trailer, _ = _line(stream, control_limit)
      if (
        trailer.keys() != {"complete", "records"}
        or trailer["complete"] is not True
        or type(trailer["records"]) is not int
        or trailer["records"] != count
        or stream.read(1)
      ):
        _invalid("incomplete, overflowing or inconsistent trailer or data after trailer")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read capture: {exc}") from exc


def iter_framed_rows(
  path: Path,
  *,
  request: dict[str, Any],
  run: str,
  identity_digest: str,
  first_edge: int,
  last_edge: int,
  instances: int,
) -> Iterator[dict[str, Any]]:
  """Stream a bounded capture. Consume through EOF before using any observation as evidence."""
  yield from _framed_stream(
    path,
    schema=contract.STREAM_SCHEMA,
    request=request,
    run=run,
    identity_digest=identity_digest,
    first_edge=first_edge,
    last_edge=last_edge,
    instances=instances,
  )


def read_framed_rows(
  path: Path,
  *,
  request: dict[str, Any],
  run: str,
  identity_digest: str,
  first_edge: int,
  last_edge: int,
  instances: int,
) -> list[dict[str, Any]]:
  """Materialize validated rows for multi-pass structural graders."""
  return list(
    iter_framed_rows(
      path,
      request=request,
      run=run,
      identity_digest=identity_digest,
      first_edge=first_edge,
      last_edge=last_edge,
      instances=instances,
    )
  )


_ENTRY_WIDTHS = {
  **dict.fromkeys(
    (
      "start pending live legacy accepted placed ready active complete slot cam setup identity "
      "owner sp size desc"
    ).split(),
    2,
  ),
  **dict.fromkeys("perturb mfe_fire mover_valid submit word_fire word_slot".split(), 1),
  "helper_pc": 32,
  "word": 64,
  "word_index": 11,
  "word_count": 11,
}
_V4_ENTRY_WIDTHS = {
  **_ENTRY_WIDTHS,
  "struct_ok": 2,
  "unwired": 2,
  "supported": 2,
}
_STORE_WIDTHS = {
  "ctx_slot": 1,
  "ctx_generation": 64,
  "op_seq": 32,
  "subop_id": 32,
  "pc": 32,
  "addr": 32,
  "enables": 32,
  "bank": 4,
}


def read_r5_entry(path: Path, *, instances: int, last_edge: int) -> tuple[list[dict], list[dict]]:
  """Read the dedicated P1 diagnostic, not a W7 edge stream or a C041 issue stream.

  Each eligibility sample precedes zero or one Frame write per Context on
  that same edge. A file's own trailer cannot establish the expected run end.
  """
  if type(instances) is not int or not 1 <= instances <= 4 or type(last_edge) is not int or last_edge < 1:
    raise CaptureError("input_error", "expected N=1..4 and a nonempty DUT window")
  entries: list[dict] = []
  stores: list[dict] = []
  seen = 0
  try:
    with path.open("rb") as stream:
      header, _ = _line(stream, 4096)
      if header != {
        "schema": "cn_probe_r5_entry/v1",
        "table_version": 3,
        "tile": 0,
        "contexts": 2,
        "instances": instances,
      } or any(type(v) is not int for k, v in header.items() if k != "schema"):
        _invalid("wrong R5 entry header")
      while True:
        row, _ = _line(stream, 4096)
        event = row.get("event")
        if event == "end":
          if (
            set(row) != {"event", "complete", "records"}
            or row["complete"] is not True
            or uint(row, "records") != 2 + len(entries) + len(stores)
            or len(entries) != last_edge
            or stream.read(1)
          ):
            _invalid("incomplete or inconsistent R5 entry trailer")
          return entries, stores
        edge = uint(row, "edge", 32)
        if event == "r5_eligibility":
          if edge != len(entries) + 1 or edge > last_edge:
            _invalid("missing or duplicated R5 entry edge")
          seen = 0
          entries.append(row)
          widths = _ENTRY_WIDTHS
        elif event == "rvv_frame_store":
          bit = 1 << uint(row, "ctx_slot", 1)
          if not edge or edge != len(entries) or seen & bit:
            _invalid("unpaired or duplicate R5 Frame store")
          seen |= bit
          stores.append(row)
          widths = _STORE_WIDTHS
        else:
          _invalid("unknown R5 entry event")
        if row.keys() != {"edge", "event", *widths}:
          _invalid("unknown or missing R5 entry field")
        for field, bits in widths.items():
          uint(row, field, bits)
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read R5 entry capture: {exc}") from exc


def read_v4_entry(path: Path, *, instances: int, last_edge: int) -> tuple[list[dict], list[dict]]:
  """Read the dedicated V4 P1 diagnostic sidecar (cn_probe_v4_entry/v1).

  Each v4_eligibility sample precedes zero or one Frame write per Context on
  that same edge. A file's own trailer cannot establish the expected run end.
  """
  if type(instances) is not int or not 1 <= instances <= 4 or type(last_edge) is not int or last_edge < 1:
    raise CaptureError("input_error", "expected N=1..4 and a nonempty DUT window")
  entries: list[dict] = []
  stores: list[dict] = []
  seen = 0
  try:
    with path.open("rb") as stream:
      header, _ = _line(stream, 4096)
      if header != {
        "schema": "cn_probe_v4_entry/v1",
        "table_version": 4,
        "tile": 0,
        "contexts": 2,
        "instances": instances,
      } or any(type(v) is not int for k, v in header.items() if k != "schema"):
        _invalid("wrong V4 entry header")
      while True:
        row, _ = _line(stream, 4096)
        event = row.get("event")
        if event == "end":
          if (
            set(row) != {"event", "complete", "records"}
            or row["complete"] is not True
            or uint(row, "records") != 2 + len(entries) + len(stores)
            or len(entries) != last_edge
            or stream.read(1)
          ):
            _invalid("incomplete or inconsistent V4 entry trailer")
          return entries, stores
        edge = uint(row, "edge", 32)
        if event == "v4_eligibility":
          if edge != len(entries) + 1 or edge > last_edge:
            _invalid("missing or duplicated V4 entry edge")
          seen = 0
          entries.append(row)
          widths = _V4_ENTRY_WIDTHS
        elif event == "rvv_frame_store":
          bit = 1 << uint(row, "ctx_slot", 1)
          if not edge or edge != len(entries) or seen & bit:
            _invalid("unpaired or duplicate V4 Frame store")
          seen |= bit
          stores.append(row)
          widths = _STORE_WIDTHS
        else:
          _invalid("unknown V4 entry event")
        if row.keys() != {"edge", "event", *widths}:
          _invalid("unknown or missing V4 entry field")
        for field, bits in widths.items():
          uint(row, field, bits)
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read V4 entry capture: {exc}") from exc


def fail(reason: str) -> NoReturn:
  raise CaptureError("FAIL", reason)


def uint(record: dict, key: str, bits: int = 64) -> int:
  value = record.get(key)
  if type(value) is not int or not 0 <= value < 1 << bits:
    _invalid(f"missing or malformed {key}")
  return value


def owner_key(owner: object) -> tuple[int, ...]:
  if not isinstance(owner, dict) or not isinstance(task := owner.get("task_key"), dict):
    _invalid("missing Task owner")
  fields = ("launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle")
  if set(owner) != {"tile_id", "ctx_slot", "ctx_generation", "task_key"} or set(task) != set(fields):
    _invalid("unknown owner fields")
  return (
    uint(owner, "tile_id"),
    uint(owner, "ctx_slot"),
    uint(owner, "ctx_generation"),
    *(uint(task, name) for name in fields),
  )


class Counts:
  def __init__(self) -> None:
    self.width = contract.counter_width()
    self._counts: dict[str, contract.Counter] = {}

  @property
  def values(self) -> dict[str, int]:
    return {k: counter.value for k, counter in self._counts.items()}

  def add(self, key: str, increment: int = 1) -> None:
    if key not in self._counts:
      self._counts[key] = contract.Counter(self.width)
    counter = self._counts[key]
    counter.fire(increment)
    if counter.overflow:
      _invalid(f"OVERFLOW: {key}")


def events(row: dict, field: str) -> list[dict]:
  items = row.get(field)
  if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
    _invalid(f"missing or malformed {field} records")
  return items


def pipeline_intersections(
  rows: list[dict], *, block: int, compute: tuple[int, int], drain: tuple[int, int]
) -> list[dict]:
  """Group dense L/M/D rows for a specified block and (logical chain, physical bank) pair.

  This structural witness cannot certify numerical results or bank recycling. In particular,
  N1 `compute` (raw PE) and MFE records are not L/M/D rows and cannot satisfy this gate.
  """
  if compute[1] == drain[1]:
    raise CaptureError("input_error", "the active and draining AM banks must differ")
  counts = Counts()
  groups: dict[tuple, dict[str, dict[int, dict]]] = {}
  work: set[tuple] = set()
  for row in rows:
    if row["run"] != rows[0]["run"]:
      fail("cross-run stitching")
    edge = uint(row, "edge", counts.width)
    for kind in ("L", "M", "D"):
      for item in events(row, kind):
        key = (
          row["run"],
          row["tile"],
          row["instance"],
          owner_key(row["owner"]),
          uint(row, "phase_generation"),
        )
        if key[3][0] != row["tile"]:
          fail("owner belongs to another Tile")
        group = groups.setdefault(key, {"L": {}, "M": {}, "D": {}})
        counts.add(kind.lower() + "_fires")
        if kind == "L":
          uint(item, "operand_group")
          if not uint(item, "valid_bytes"):
            fail("empty operand beat")
          match = uint(item, "block") == block
        else:
          binding = uint(item, "logical_chain"), uint(item, "am_bank")
          if kind == "M":
            lanes = uint(item, "valid_lanes")
            identity = (*key, binding, uint(item, "k_step"), uint(item, "work_id"))
            if not lanes or identity in work:
              fail("empty or duplicate MAC work")
            work.add(identity)
            counts.add("m_valid_lanes", lanes)
            match = binding == compute
          else:
            uint(item, "row_beat")
            match = binding == drain
        if match:
          group[kind].setdefault(edge, item)
  reports = []
  for key, group in groups.items():
    load, mac, drain_rows = (group[k].keys() for k in ("L", "M", "D"))
    lm, md = load & mac, mac & drain_rows
    common = sorted(lm & md)
    sizes = {"|L∩M|": len(lm), "|M∩D|": len(md), "|L∩M∩D|": len(common)}
    for name, n in sizes.items():
      counts.add(name, n)
    reports.append(
      {
        "group": key,
        **sizes,
        "common_edges": common,
        "witness": {k: group[k][common[0]] for k in group} if common else None,
      }
    )
  if not groups:
    _invalid("no pipeline records")
  if not any(report["common_edges"] for report in reports):
    fail("no triple-common DUT edge for a single instance, owner and phase")
  return reports


def _sha(path: Path) -> str:
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def read_pair_window(normal: Path, passive: Path) -> dict:
  """Authenticate the shared observation envelope, including paths without a CU edge provider."""
  try:
    manifests, windows = [], []
    for path, mode in ((normal, "normal"), (passive, "passive")):
      manifest = json.loads((path / "manifest.json").read_bytes(), object_pairs_hook=_unique)
      window = json.loads((path / "window.json").read_bytes(), object_pairs_hook=_unique)
      if manifest.pop("mode") != mode or manifest["schema"] != "cn_cu_run_identity/v1":
        raise CaptureError("input_error", "wrong capture identity")
      if window["closed"] is not True or window["incomplete"] is not None:
        _invalid(f"{mode} has no closed execution window")
      if not window["admissions"]:
        _invalid("missing independent admission")
      if window["admissions"] != manifest["admissions"]:
        fail("admitted Task or Frame generation differs from commitment")
      for name, sha in window["outputs"].items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or _sha(path / f"{name}.bin") != sha:
          fail(f"{mode} output {name} differs from actual bytes")
      manifests.append(manifest)
      windows.append(window)
    if manifests[0].pop("nonce") == manifests[1].pop("nonce") or manifests[0] != manifests[1]:
      raise CaptureError("input_error", "not distinct runs with the same build, workload and owners")
    if windows[0] != windows[1] or _sha(normal / "retirements.jsonl") != _sha(
      passive / "retirements.jsonl"
    ):
      fail("passive observation changed the execution window, outputs, flags or retirements")
    return windows[1]
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or invalid paired evidence: {exc}") from exc


def _pair_stream(
  passive: Path, window: dict, *, instances: int, filename: str, schema: str
) -> Iterator[dict]:
  """Use the passive manifest and original bounded request, never a file-declared window."""
  try:
    digest = _sha(passive / "manifest.json")
    request = json.loads((passive / "request.json").read_bytes(), object_pairs_hook=_unique)
    status = window["status"]["0"]
    yield from _framed_stream(
      passive / filename,
      schema=schema,
      request=request,
      run=digest,
      identity_digest=digest,
      first_edge=window["first_edge"],
      last_edge=status["posedge_count"],
      instances=instances,
    )
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or invalid paired evidence: {exc}") from exc


def iter_pair_rows(passive: Path, window: dict, *, instances: int) -> Iterator[dict]:
  """Validate every CU edge against the previously authenticated paired window."""
  yield from _pair_stream(
    passive, window, instances=instances, filename="edges.jsonl", schema=contract.STREAM_SCHEMA
  )


def read_pair(normal: Path, passive: Path, *, instances: int = 1) -> tuple[list[dict], dict]:
  """Return only a complete capture, after verifying every frame and its trailer."""
  window = read_pair_window(normal, passive)
  return list(iter_pair_rows(passive, window, instances=instances)), window
