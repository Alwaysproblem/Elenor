"""W7-03 checker runner, C041 G2 subset: load a sealed trace archive, verify it, run C1-C3.

The runner is the only place that reads the archive. It re-hashes every file against
`evidence.json`, re-computes the window seal with the C016 reference consumer, decodes every wire
header with the sealed C017 codec and parses the simulation-side probe file strictly. C1
(format), C2 (partial order) and C3 (conservation) then judge the decoded facts only; they never
call the observer, never see the simulator and cannot be passed by a re-sealed checksum alone.

Verdict order (cn_verdict/1 vocabulary, `checker_verdict_contract_v1.yaml`):
  REJECTED .. archive integrity or attestation failure (file hash/seal mismatch, dangling file,
              observer errors, gap, non-RTL backend): `rejected_reason` names it.
  FAIL     .. any checker FAIL (a window with no wire record fails every checker: EMPTY_WINDOW).
  BLOCKED  .. a required witness class is absent (the probe file or one of its event kinds); a
              missing probe is never inferred from the wire.
  PASS     .. C1, C2 and C3 all PASS on an all-RTL archive. `g2_pass` is true for PASS only.

Usage:
  `python hardware/coral_nexus/verification/checkers/runner.py <archive_dir> [--out r.json]`
  (exit 0 PASS, 1 FAIL, 2 BLOCKED, 3 REJECTED).
  `python hardware/coral_nexus/verification/checkers/runner.py mutate <positive_archive>
  [--out dir] [--receipt r.json]` builds three re-sealed defect copies (seq gap, early read,
  duplicate reclaim) of a PASS archive and writes `mutation_receipt.json` (exit 0 iff every
  mutant is killed by its behavioral code and the source is unchanged).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]  # hardware/coral_nexus
REPO = H.parents[1]
for _path in (REPO, H / "scripts" / "lib"):
  if str(_path) not in sys.path:
    sys.path.insert(0, str(_path))

if __package__ in (None, ""):  # executed as a file: the checker modules import `checkers.runner`
  if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))
  __package__ = "checkers"

import w7_trace as w7  # noqa: E402

from pipeline_validator.cosim import abi as cn_abi, c041_trace as fmt, wire  # noqa: E402

REPORT_SCHEMA = "cn_checker_report/v1"
CHECKER_NAMES = ("C1", "C2", "C3")

SEVERITY_FAIL = "fail"
SEVERITY_BLOCKED = "blocked"
SEVERITY_TRANSPORT = "transport"
SEVERITY_INFO = "info"

EXIT = {"PASS": 0, "FAIL": 1, "BLOCKED": 2, "REJECTED": 3}

HEADER_KINDS = ("g2t_header", "t2g_header")
BODY_KINDS = ("g2t_body", "t2g_body")
RAW_KINDS = ("g2t_stall", "marker", "abi_other")
PROBE_EVENTS = ("exec_drained", "local_reclaim", "completion_stored", "l1_ledger")
PROBE_OWNER_FIELDS = (
  "tile_id",
  "ctx_slot",
  "ctx_generation",
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)
PROBE_HEADER_KEYS = {"schema", "tile", "banks", "bank_bytes", "user_bytes"}
# committed c041_probe_schema.yaml trailer: {"event":"end","records":N,"complete":true};
# records counts every line of the file, header and trailer included.
PROBE_TRAILER_KEYS = {"event", "records", "complete"}
U64 = 1 << 64


# ---- result shapes -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
  """One coded observation. Severity decides: fail > blocked > transport > info."""

  code: str
  severity: str
  source: str  # wire | owner | sample | probe | archive
  ref: str
  detail: str

  def as_dict(self) -> dict[str, str]:
    return {
      "code": self.code,
      "severity": self.severity,
      "source": self.source,
      "ref": self.ref,
      "detail": self.detail,
    }


@dataclass
class CheckerResult:
  name: str
  status: str  # PASS | FAIL | BLOCKED
  reason: str
  findings: list[Finding] = field(default_factory=list)
  notes: list[str] = field(default_factory=list)
  evidence: list[dict[str, str]] = field(default_factory=list)

  def as_dict(self) -> dict[str, Any]:
    return {
      "name": self.name,
      "status": self.status,
      "reason": self.reason,
      "evidence": self.evidence,
      "findings": [f.as_dict() for f in self.findings],
      "notes": list(self.notes),
    }


def result_from_findings(
  name: str, findings: list[Finding], notes: list[str] | None = None
) -> CheckerResult:
  """Checker status from its findings: any fail FAILs, else any blocked BLOCKS, else PASS."""
  status = "PASS"
  if any(f.severity == SEVERITY_FAIL for f in findings):
    status = "FAIL"
  elif any(f.severity == SEVERITY_BLOCKED for f in findings):
    status = "BLOCKED"
  deciding = [f for f in findings if f.severity in (SEVERITY_FAIL, SEVERITY_BLOCKED)]
  reason = "ok" if status == "PASS" else f"{deciding[0].code}: {deciding[0].detail}"
  return CheckerResult(
    name=name, status=status, reason=reason, findings=list(findings), notes=list(notes or [])
  )


@dataclass(frozen=True)
class WireEvent:
  """One decoded wire record. `fields` are the sealed-codec values of a header (enum names,
  integers, digest bytes) or the 16 lane words of a retirement record; empty for body/stall."""

  seq: int
  cycle: int
  edge: int | None
  tile: int
  channel: str
  direction: str  # G2T | T2G
  record_kind: str
  message_type: str | None
  fields: dict[str, Any]
  message_seq: int | None
  beat_index: int | None
  beat_count: int | None
  payload: bytes
  identity: dict[str, Any]


@dataclass(frozen=True)
class ProbeRecord:
  edge: int
  tile: int
  event: str
  owner: dict[str, int] | None
  data: dict[str, Any]
  line: int


@dataclass
class ProbeSet:
  status: str  # ok | missing | invalid
  source: str | None
  header: dict[str, Any] = field(default_factory=dict)
  records: list[ProbeRecord] = field(default_factory=list)
  trailer: dict[str, Any] | None = None
  problems: list[Finding] = field(default_factory=list)

  def of(self, event: str) -> list[ProbeRecord]:
    return [r for r in self.records if r.event == event]


@dataclass
class Archive:
  dir: Path
  evidence: dict[str, Any] = field(default_factory=dict)
  window: dict[str, Any] = field(default_factory=dict)
  wire_meta: dict[int, dict[str, Any]] = field(default_factory=dict)
  owner_events: list[dict[str, Any]] = field(default_factory=list)
  samples: list[dict[str, Any]] = field(default_factory=list)
  blobs: dict[str, bytes] = field(default_factory=dict)
  probes: ProbeSet = field(default_factory=lambda: ProbeSet("missing", None))
  events: list[WireEvent] = field(default_factory=list)
  ticks: list[dict[str, Any]] = field(default_factory=list)
  edge_cycles: dict[int, int] = field(default_factory=dict)
  integrity: list[Finding] = field(default_factory=list)
  evidence_json_sha256: str | None = None

  @property
  def run_terminal(self) -> bool:
    return (self.window.get("end_boundary") or {}).get("type") == fmt.END_RUN_TERMINAL

  @property
  def config_refs(self) -> dict[str, Any]:
    return dict(self.window.get("config_refs") or {})

  def cycle_of_edge(self, edge: int) -> int | None:
    return self.edge_cycles.get(edge)


def inner_group(sample: dict[str, Any]) -> dict[str, Any]:
  """The `_sample_group` payload of one post-step sample.

  `c041_trace` writes the Group samplers as a map (`sample["group"]` = {group, retirement,
  gate_wake, admission, native_services}); the resource/pool state lives in the `group` entry.
  A sampler that raised carries only `sample_error` and yields nothing here (the SAMPLE_ERROR
  archive finding already rejects the window).
  """
  outer = sample.get("group") or {}
  inner = outer.get("group") if isinstance(outer, dict) else None
  return dict(inner) if isinstance(inner, dict) else {}


# ---- owner lease events -------------------------------------------------------------------------

# The wire task key plus the Context it occupies: the canonical lease identity for one
# task-in-context. Production journals these keys verbatim since the C041 cohort captures; a
# legacy capture carries only (tile_id, launch_generation, task_id, ctx_id) and is resolved
# through the wire tickets, or reported BLOCKED when the Context join is ambiguous.
LEASE_TASK_FIELDS = (
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)


def lease_full_key(args: dict[str, Any]) -> tuple[int, tuple[int, ...], tuple[int, int]] | None:
  """The (tile, task, ctx) key of one lease event carrying the authoritative owner fields."""
  names = [*LEASE_TASK_FIELDS, "tile_id", "ctx_slot", "ctx_generation"]
  if not all(isinstance(args.get(name), int) and not isinstance(args.get(name), bool) for name in names):
    return None
  task = tuple(int(args[name]) for name in LEASE_TASK_FIELDS)
  return int(args["tile_id"]), task, (int(args["ctx_slot"]), int(args["ctx_generation"]))


def resolve_lease_events(
  archive: Archive, txn_task: dict[tuple[int, int], tuple[Any, Any, int]]
) -> tuple[
  list[tuple[dict[str, Any], int | None, tuple[Any, ...] | None, tuple[int, int] | None]], list[Finding]
]:
  """Attribute every journaled task_lease_acquire/release to a wire (task, ctx).

  Returns (event, task-or-None, ctx-or-None) per lease event in journal order, plus findings.
  The authoritative key must agree with the wire ticket exactly; a legacy ctx_id-only event is
  linked by the live wire ticket only when exactly one in-window task occupies that Context —
  anything else is BLOCKED evidence, never a fabricated violation.
  """
  rows: list[tuple[dict[str, Any], int | None, tuple[Any, ...] | None, tuple[int, int] | None]] = []
  findings: list[Finding] = []
  for event in archive.owner_events:
    if event.get("thread") != "Lifecycle" or event.get("name") not in (
      "task_lease_acquire",
      "task_lease_release",
    ):
      continue
    args = event.get("args") or {}
    where = f"cycle {event.get('cycle')} {event.get('name')}"
    key = lease_full_key(args)
    if key is not None:
      tile_key, task, ctx = key
      rows.append((event, tile_key, task, ctx))
      continue
    tile = args.get("tile_id")
    ctx_id = args.get("ctx_id")
    if (
      not isinstance(tile, int)
      or isinstance(tile, bool)
      or not isinstance(ctx_id, int)
      or isinstance(ctx_id, bool)
    ):
      findings.append(
        Finding(
          "OWNER_KEY_INCOMPLETE",
          SEVERITY_BLOCKED,
          "owner",
          where,
          "no authoritative lease key and no legacy tile/ctx: the lease cannot be attributed",
        )
      )
      rows.append((event, None, None, None))
      continue
    candidates = {
      (t, c)
      for (tk_tile, _txn), (t, c, _r) in txn_task.items()
      if tk_tile == int(tile) and c[0] == int(ctx_id)
    }
    if len(candidates) == 1:
      task, ctx = next(iter(candidates))
      rows.append((event, int(tile), task, ctx))
      continue
    detail = (
      "no wire task occupies this Context"
      if not candidates
      else f"{len(candidates)} wire tasks share this Context"
    )
    findings.append(
      Finding(
        "OWNER_KEY_INCOMPLETE",
        SEVERITY_BLOCKED,
        "owner",
        where,
        f"legacy ctx_id-only lease: {detail}; attribution is unproven",
      )
    )
    rows.append((event, int(tile), None, None))
  return rows, findings


# ---- loading and integrity ---------------------------------------------------------------------


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _rejected(
  problems: list[Finding], code: str, where: str, detail: str, severity: str = SEVERITY_FAIL
) -> None:
  problems.append(Finding(code, severity, "archive", where, detail))


def _read_jsonl(data: bytes, what: str, problems: list[Finding]) -> list[dict[str, Any]]:
  rows: list[dict[str, Any]] = []
  for number, line in enumerate(data.decode("utf-8").splitlines(), start=1):
    if not line.strip():
      continue
    try:
      row = json.loads(line)
    except json.JSONDecodeError as exc:
      _rejected(problems, "ARCHIVE_MALFORMED", f"{what}:{number}", str(exc))
      continue
    if not isinstance(row, dict):
      _rejected(problems, "ARCHIVE_MALFORMED", f"{what}:{number}", "not an object")
      continue
    rows.append(row)
  return rows


def _load_window(data: bytes, problems: list[Finding]) -> dict[str, Any]:
  window = json.loads(data.decode("utf-8"))
  for rec in window.get("records") or []:
    raw = rec.get("payload_bytes")
    rec["payload_bytes"] = bytes.fromhex(raw) if isinstance(raw, str) else raw
  seal = window.get("seal")
  if not isinstance(seal, dict):
    _rejected(problems, "SEAL_MISSING", "window.seal", "no seal")
    return window
  want = w7.seal_window(window)
  for name in ("first_seq", "last_seq", "record_count", "end_boundary", "gap_status", "records_sha256"):
    if seal.get(name) != want[name]:
      _rejected(problems, "SEAL_MISMATCH", f"window.seal.{name}", f"{seal.get(name)!r} != {want[name]!r}")
    if name in ("first_seq", "last_seq", "record_count") and window.get(name) != want[name]:
      _rejected(problems, "SEAL_MISMATCH", f"window.{name}", f"{window.get(name)!r} != {want[name]!r}")
  if window.get("gap_status") != "none":
    _rejected(problems, "WINDOW_GAP", "window.gap_status", str(window.get("gap_status")))
  return window


def parse_probe_file(data: bytes | None, source: str | None) -> ProbeSet:
  """Strict `cn_probe/v1` parser: any deviation leaves the set invalid; no line is skipped."""
  probe = ProbeSet("ok", source)
  if data is None:
    probe.status = "missing"
    probe.problems.append(
      Finding("PROBE_MISSING", SEVERITY_BLOCKED, "probe", str(source), "no simulation-side probe file")
    )
    return probe
  try:
    lines = data.decode("utf-8").split("\n")
  except UnicodeDecodeError as exc:
    probe.status = "invalid"
    probe.problems.append(Finding("PROBE_INVALID", SEVERITY_BLOCKED, "probe", str(source), str(exc)))
    return probe
  if lines and lines[-1] == "":
    lines.pop()
  if not lines:
    probe.status = "invalid"
    probe.problems.append(Finding("PROBE_INVALID", SEVERITY_BLOCKED, "probe", str(source), "empty file"))
    return probe

  def bad(number: int, detail: str) -> None:
    probe.status = "invalid"
    probe.problems.append(Finding("PROBE_INVALID", SEVERITY_BLOCKED, "probe", f"{source}:{number}", detail))

  def uint(row: dict[str, Any], key: str, number: int) -> int | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value >= U64:
      bad(number, f"{key} must be a u64 integer, got {value!r}")
      return None
    return value

  try:
    header = json.loads(lines[0])
  except json.JSONDecodeError as exc:
    bad(1, f"header: {exc}")
    return probe
  header_ok = isinstance(header, dict) and header.get("schema") == "cn_probe/v1"
  if not header_ok or set(header) != PROBE_HEADER_KEYS:
    bad(1, "first line must be the cn_probe/v1 header {schema,tile,banks,bank_bytes,user_bytes}")
    return probe
  if any(uint(header, key, 1) is None for key in ("tile", "banks", "bank_bytes", "user_bytes")):
    return probe
  probe.header = header
  banks = int(header["banks"])
  previous: int | None = None
  count = 0
  tile: int | None = None
  for number, line in enumerate(lines[1:], start=2):
    try:
      row = json.loads(line)
    except json.JSONDecodeError as exc:
      bad(number, str(exc))
      continue
    if not isinstance(row, dict):
      bad(number, "not an object")
      continue
    event = row.get("event")
    if event == "end":
      if number != len(lines):
        bad(number, "the end-of-stream trailer must be the last line")
      if probe.trailer is not None:
        bad(number, "duplicate end-of-stream trailer")
      probe.trailer = row
      continue
    if event not in PROBE_EVENTS:
      bad(number, f"unknown event {event!r}")
      continue
    if row.get("phase") != "P1":
      bad(number, f"phase must be P1 (pre-edge sample), got {row.get('phase')!r}")
    edge = uint(row, "edge", number)
    tile = uint(row, "tile", number)
    if edge is None or tile is None:
      continue
    keys = {"edge", "tile", "phase", "event"}
    data_fields: dict[str, Any] = {}
    owner: dict[str, int] | None = None
    if event == "l1_ledger":
      keys.update(("pool_version", "held", "bound", "free"))
      data_fields["pool_version"] = uint(row, "pool_version", number)
      for name in ("held", "bound", "free"):
        values = row.get(name)
        if not isinstance(values, list) or len(values) != banks:
          bad(number, f"{name} must list {banks} per-bank values")
          continue
        data_fields[name] = [uint({"v": v}, "v", number) for v in values]
    else:
      raw_owner = row.get("owner")
      if not isinstance(raw_owner, dict) or set(raw_owner) != set(PROBE_OWNER_FIELDS):
        bad(number, f"owner must carry exactly {PROBE_OWNER_FIELDS}")
      else:
        owner = {name: uint(raw_owner, name, number) or 0 for name in PROBE_OWNER_FIELDS}
        if owner["tile_id"] != tile:
          bad(number, f"owner.tile_id {owner['tile_id']} != tile {tile}")
      keys.add("owner")
      extra = {
        "exec_drained": ("arena_alloc_gen", "evidence"),
        "local_reclaim": ("arena_alloc_gen", "pool_version_after"),
        "completion_stored": ("status", "first_fault_ref"),
      }[str(event)]
      keys.update(extra)
      for name in extra:
        data_fields[name] = uint(row, name, number)
    if set(row) != keys:
      bad(number, f"keys {sorted(row)} != {sorted(keys)}")
    if previous is not None and edge < previous:
      bad(number, f"edge order goes backwards after edge {previous}")
    previous = edge
    probe.records.append(
      ProbeRecord(edge=edge, tile=tile, event=str(event), owner=owner, data=data_fields, line=number)
    )
    count += 1
  trailer = probe.trailer
  if trailer is None:
    probe.status = "invalid"
    probe.problems.append(
      Finding(
        "PROBE_INVALID",
        SEVERITY_BLOCKED,
        "probe",
        f"{source}:-",
        "no end-of-stream trailer: the tail is unproven",
      )
    )
    return probe
  if set(trailer) != PROBE_TRAILER_KEYS:
    bad(len(lines), f"trailer keys {sorted(trailer)} != {sorted(PROBE_TRAILER_KEYS)}")
    return probe
  if trailer.get("complete") is not True:
    bad(len(lines), f"trailer complete {trailer.get('complete')!r} is not true: the tail is unproven")
    return probe
  # records counts every line of the file, header and trailer included (c041_probe_schema.yaml)
  if trailer.get("records") != len(lines):
    bad(len(lines), f"trailer records {trailer.get('records')!r} != {len(lines)} lines")
  return probe


def load_archive(directory: Path) -> Archive:
  """Read every file, re-hash it against the manifest, verify the seal, decode, parse probes."""
  directory = Path(directory)
  archive = Archive(dir=directory)
  problems = archive.integrity
  manifest_path = directory / fmt.EVIDENCE_FILE
  if not manifest_path.is_file():
    _rejected(problems, "ARCHIVE_MISSING", fmt.EVIDENCE_FILE, "no archive manifest")
    return archive
  try:
    evidence = json.loads(manifest_path.read_text())
  except (json.JSONDecodeError, UnicodeDecodeError) as exc:
    _rejected(problems, "ARCHIVE_MALFORMED", fmt.EVIDENCE_FILE, str(exc))
    return archive
  schema = evidence.get("schema") if isinstance(evidence, dict) else evidence
  if not isinstance(evidence, dict) or schema != fmt.ARCHIVE_SCHEMA:
    _rejected(problems, "ARCHIVE_MALFORMED", "schema", str(schema))
    return archive
  archive.evidence = evidence
  archive.evidence_json_sha256 = _sha256(manifest_path.read_bytes())
  contents: dict[str, bytes] = {}
  for name, info in sorted((evidence.get("files") or {}).items()):
    path = directory / name
    if not path.is_file():
      _rejected(problems, "DANGLING_REF", name, "listed file is missing")
      continue
    data = path.read_bytes()
    if _sha256(data) != info.get("sha256") or len(data) != info.get("len"):
      _rejected(problems, "HASH_MISMATCH", name, "sha256/len differ from evidence.json")
      continue
    contents[name] = data
  if fmt.WINDOW_FILE not in contents:
    _rejected(problems, "DANGLING_REF", fmt.WINDOW_FILE, "not listed or unreadable")
    return archive
  try:
    archive.window = _load_window(contents[fmt.WINDOW_FILE], problems)
  except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
    _rejected(problems, "ARCHIVE_MALFORMED", fmt.WINDOW_FILE, str(exc))
    return archive
  meta_rows = _read_jsonl(contents.get(fmt.WIRE_META_FILE, b""), fmt.WIRE_META_FILE, problems)
  archive.wire_meta = {int(m["seq"]): m for m in meta_rows if isinstance(m.get("seq"), int)}
  archive.ticks = [
    {**m, "tile_id": int(m.get("tile_id", -1))}
    for m in meta_rows
    if m.get("record_kind") == "tick" and isinstance(m.get("edge_ordinal"), int)
  ]
  for tick in archive.ticks:
    archive.edge_cycles.setdefault(int(tick["edge_ordinal"]), int(tick["cycle"]))
  journaled = {(int(t["tile_id"]), int(t["cycle"]), int(t["edge_ordinal"])) for t in archive.ticks}
  for meta in sorted(archive.wire_meta.values(), key=lambda m: int(m["seq"])):
    edge = meta.get("edge_ordinal")
    if isinstance(edge, int) and (int(meta.get("tile_id", -1)), int(meta["cycle"]), edge) not in journaled:
      _rejected(problems, "TICK_UNRECORDED", f"seq {meta['seq']}", "the record's tick is not journaled")
  archive.owner_events = _read_jsonl(
    contents.get(fmt.OWNER_EVENTS_FILE, b""), fmt.OWNER_EVENTS_FILE, problems
  )
  archive.samples = _read_jsonl(contents.get(fmt.SAMPLES_FILE, b""), fmt.SAMPLES_FILE, problems)
  for entry in archive.window.get("blob_manifest") or []:
    digest = str(entry.get("sha256"))
    path = directory / fmt.BLOB_DIR / digest
    if not path.is_file():
      _rejected(problems, "MISSING_BLOB", digest, "blob not stored")
      continue
    data = path.read_bytes()
    if _sha256(data) != digest or len(data) != entry.get("len"):
      _rejected(problems, "BLOB_HASH_MISMATCH", digest, "blob differs from its manifest entry")
      continue
    archive.blobs[digest] = data
  for rec in archive.window.get("records") or []:
    if rec.get("blob_ref") is not None and rec["blob_ref"] not in archive.blobs:
      _rejected(problems, "UNLISTED_BLOB", f"seq {rec.get('seq')}", "blob_ref not retrievable")
  observer = evidence.get("observer") or {}
  for tile, errors in sorted((observer.get("errors") or {}).items()):
    for error in errors:
      _rejected(problems, "OBSERVER_ERROR", f"tile {tile}", str(error))
  for error in observer.get("sample_errors") or []:
    problems.append(Finding("SAMPLE_ERROR", SEVERITY_FAIL, "sample", "samples", str(error)))
  probe_info = evidence.get("probe") or {}
  if probe_info.get("status") == "present" and fmt.PROBES_FILE in contents:
    archive.probes = parse_probe_file(contents[fmt.PROBES_FILE], probe_info.get("source"))
  else:
    archive.probes = parse_probe_file(None, probe_info.get("source"))
  archive.events, decode_problems = decode_wire(archive)
  problems.extend(decode_problems)
  return archive


def decode_wire(archive: Archive) -> tuple[list[WireEvent], list[Finding]]:
  """Decode every window record with the sealed C017 codec; body beats and stalls stay raw."""
  findings: list[Finding] = []
  events: list[WireEvent] = []
  for rec in archive.window.get("records") or []:
    seq = rec.get("seq")
    meta = archive.wire_meta.get(seq) if isinstance(seq, int) else None
    if meta is None:
      _rejected(findings, "META_MISSING", f"seq {seq}", "no wire_meta line")
      continue
    payload = rec.get("payload_bytes") or b""
    kind = str(meta.get("record_kind"))
    channel = str(rec.get("protocol"))
    direction = "G2T" if rec.get("dir") == "req" else "T2G"
    event = WireEvent(
      seq=int(seq),
      cycle=int(rec["cycle"]),
      edge=meta.get("edge_ordinal") if isinstance(meta.get("edge_ordinal"), int) else None,
      tile=int(meta.get("tile_id", -1)),
      channel=channel,
      direction=direction,
      record_kind=kind,
      message_type=None,
      fields={},
      message_seq=rec.get("message_seq") if isinstance(rec.get("message_seq"), int) else None,
      beat_index=meta.get("beat_index") if isinstance(meta.get("beat_index"), int) else None,
      beat_count=meta.get("beat_count") if isinstance(meta.get("beat_count"), int) else None,
      payload=payload,
      identity=dict(rec.get("identity") or {}),
    )
    if kind in HEADER_KINDS:
      if channel not in wire.CHANNELS or direction not in wire.DIRS:
        _rejected(findings, "HEADER_UNDECODABLE", f"seq {seq}", f"{channel}/{direction}")
        events.append(event)
        continue
      try:
        decoded = wire.unpack(payload, port=(wire.CHANNELS.index(channel), wire.DIRS.index(direction)))
      except (wire.WireError, ValueError, IndexError) as exc:
        _rejected(findings, "HEADER_UNDECODABLE", f"seq {seq}", f"{channel}/{direction}: {exc}")
        events.append(event)
        continue
      if str(meta.get("message_type")) != decoded.message or meta.get("message_seq") != decoded.message_seq:
        _rejected(findings, "META_DISAGREES", f"seq {seq}", "wire_meta disagrees with the decoded header")
      event = replace(event, message_type=decoded.message, fields=dict(decoded.values))
    elif kind == "retire_lane":
      if len(payload) != cn_abi.CN_RETIRE_PAYLOAD_BYTES:
        _rejected(findings, "RETIRE_LANE_LENGTH", f"seq {seq}", f"{len(payload)} bytes")
        continue
      words = struct.unpack("<16I", payload)
      event = replace(event, fields=dict(zip(cn_abi.CN_RETIRE_WORD_NAMES, words, strict=True)))
    elif kind not in BODY_KINDS and kind not in RAW_KINDS:
      _rejected(findings, "META_UNKNOWN_KIND", f"seq {seq}", kind)
    events.append(event)
  return events, findings


# ---- orchestration -----------------------------------------------------------------------------


def _rejected_reason(findings: list[Finding]) -> str:
  codes = {f.code for f in findings}
  for subset, reason in (
    ({"HASH_MISMATCH", "BLOB_HASH_MISMATCH"}, "HASH_MISMATCH"),
    ({"DANGLING_REF", "MISSING_BLOB", "UNLISTED_BLOB", "ARCHIVE_MISSING"}, "DANGLING_REF"),
    ({"SEAL_MISMATCH", "SEAL_MISSING", "WINDOW_GAP"}, "NOT_FULLY_REPLAYABLE"),
  ):
    if codes & subset:
      return reason
  return "INSUFFICIENT_EVIDENCE"


def run_checkers(archive: Archive) -> dict[str, Any]:
  """Judge one loaded archive with C1-C3 and build the gate report."""
  from checkers import c1_format, c2_partial_order, c3_conservation

  c = w7.Contracts()
  evidence = archive.evidence
  window = archive.window
  t_id = str(window.get("t_id") or evidence.get("t_id") or "")
  files = evidence.get("files") or {}
  log_evidence = [
    {"kind": "CS1_LOG", "path": name, "sha256": info["sha256"], "t_id": t_id}
    for name, info in sorted(files.items())
    if isinstance(info, dict) and info.get("kind") == "cs1_log"
  ]
  kinds = sorted(evidence.get("backend_kinds") or [])
  t_scope = "mandatory" if kinds and all(kind == "rtl" for kind in kinds) else "harness_only"
  rejected_reason: str | None = None
  blocked_by: dict[str, str] | None = None
  repro: dict[str, Any] | None = None
  if archive.integrity:
    rejected_reason = _rejected_reason(archive.integrity)
    results = [
      CheckerResult(
        name=name,
        status="BLOCKED",
        reason=f"archive rejected ({rejected_reason}); the checker did not run",
        findings=[Finding("ARCHIVE_REJECTED", SEVERITY_BLOCKED, "archive", name, rejected_reason)],
        evidence=log_evidence,
      )
      for name in CHECKER_NAMES
    ]
    t_verdict = "REJECTED"
  else:
    results = [
      c1_format.check(archive, c),
      c2_partial_order.check(archive, c),
      c3_conservation.check(archive, c),
    ]
    for res in results:
      res.evidence = log_evidence
    all_findings = [f for res in results for f in res.findings]
    if any(f.severity in (SEVERITY_FAIL, SEVERITY_TRANSPORT) for f in all_findings):
      t_verdict = "FAIL"
    elif any(f.severity == SEVERITY_BLOCKED for f in all_findings):
      t_verdict = "BLOCKED"
    else:
      t_verdict = "PASS"
    if t_verdict == "PASS" and t_scope != "mandatory":
      t_verdict = "REJECTED"
      rejected_reason = "KIND_NOT_ALLOWED"
  if t_verdict == "BLOCKED":
    refs = sorted({f"{f.code}: {f.detail}" for f in all_findings if f.severity == SEVERITY_BLOCKED})
    blocked_by = {"kind": "environment_assumption", "ref": "; ".join(refs)[:512]}
  if t_verdict == "FAIL":
    failing = [
      f"{res.name}/{f.code}"
      for res in results
      for f in res.findings
      if f.severity in (SEVERITY_FAIL, SEVERITY_TRANSPORT)
    ]
    config = archive.config_refs
    repro = {
      "window_id": str(window.get("window_id")),
      "seed": config.get("seed_list"),
      "inject_plan_ref": config.get("inject_plan_ref"),
      "findings": sorted(set(failing))[:64],
    }
  report: dict[str, Any] = {
    "schema": REPORT_SCHEMA,
    "verdict_schema": "cn_verdict/1",
    "run_id": str(window.get("run_id") or evidence.get("run_id")),
    "window_id": str(window.get("window_id") or evidence.get("window_id")),
    "scenario_id": str(window.get("scenario_id") or evidence.get("scenario_id")),
    "t_id": t_id,
    "phase": "G2",
    "t_verdict": t_verdict,
    "g2_pass": t_verdict == "PASS",
    "scope": "C1 format, C2 partial order, C3 conservation on one sealed trace archive "
    "(W7-03 G2 subset); C4 numerics, C5-C7 and the G2 aggregation are not this report",
    "t_scope": t_scope,
    "checker": [res.as_dict() for res in results],
    "evidence": log_evidence,
    "archive": {
      "dir": str(archive.dir),
      "evidence_json_sha256": archive.evidence_json_sha256,
      "window_sha256": (files.get(fmt.WINDOW_FILE) or {}).get("sha256"),
      "probe_file_sha256": (files.get(fmt.PROBES_FILE) or {}).get("sha256"),
      "backend_kinds": kinds,
    },
    "archive_findings": [f.as_dict() for f in archive.integrity],
    "mutation": evidence.get("mutation"),
    "rejected_reason": rejected_reason,
    "blocked_by": blocked_by,
    "repro": repro,
    "counts": {
      **{k: v for k, v in (evidence.get("counts") or {}).items() if isinstance(v, int)},
      "probe_records": len(archive.probes.records),
    },
    "probe_status": archive.probes.status,
    "transport_incomplete": any(f.severity == SEVERITY_TRANSPORT for res in results for f in res.findings),
    "notes": "A missing probe is BLOCKED, never inferred. An empty window fails every checker.",
  }
  return report


def check_archive(directory: Path, out: Path | None = None) -> dict[str, Any]:
  """Load, judge and optionally write `checker_report.json`; returns the report."""
  report = run_checkers(load_archive(Path(directory)))
  if out is not None:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
  return report


MUTATION_SCHEMA = "cn_checker_mutations/v1"
MUTATION_RECEIPT = "mutation_receipt.json"
MARKER_KINDS = (fmt.KIND_RUN_END, fmt.KIND_CAPTURE_END, fmt.KIND_STALL)


class MutationError(RuntimeError):
  """The source is not a positive sealed archive, or no fitting defect exists."""


@dataclass(frozen=True)
class Mutant:
  id: str
  checker: str
  codes: tuple[str, ...]  # any of these behavioral codes firing kills the mutant
  description: str


MUTANTS = (
  Mutant(
    "seq_gap",
    "C1",
    ("SEQ_GAP",),
    "one accepted wire record is dropped: the window seq is no longer contiguous",
  ),
  Mutant(
    "early_read",
    "C2",
    ("EARLY_CONSUMER", "EARLY_SIGNAL_BEFORE_LOADS", "RELEASE_BEFORE_TERMINAL"),
    "a consumer or a release is moved before the fact it must follow",
  ),
  Mutant(
    "duplicate_reclaim",
    "C3",
    ("DOUBLE_RELEASE", "TASK_DOUBLE_TERMINAL"),
    "a second release or terminal for one acquisition",
  ),
)


def mutate_archive(source: Path, out_dir: Path, receipt: Path | None = None) -> dict[str, Any]:
  """Negative evidence: re-sealed defective copies of a POSITIVE archive must be killed.

  Every mutant is a copy-on-write copy of `source` with exactly one intentional defect. Its window
  seal and every file hash are recomputed on purpose, so the archive still passes integrity and
  only the behavioral checker code it names can reject it. A mutant whose archive is REJECTED
  (integrity) or whose report is not FAIL is reported as `killed: false`, never as a success.
  The source directory is never written; its evidence.json hash is compared before and after.
  """
  source, out_dir = Path(source), Path(out_dir)
  baseline = check_archive(source)
  if baseline["t_verdict"] != "PASS":
    raise MutationError(
      f"source archive is not a positive PASS ({baseline['t_verdict']}): refusing to mutate"
    )
  source_hash = _sha256((source / fmt.EVIDENCE_FILE).read_bytes())
  out_dir.mkdir(parents=True, exist_ok=True)
  rows: list[dict[str, Any]] = []
  for spec in MUTANTS:
    target = out_dir / spec.id
    if target.exists():
      raise MutationError(f"{target} already exists: mutant directories are single-attempt")
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(fmt.REPORT_FILE, MUTATION_RECEIPT))
    variant = _MUTATIONS[spec.id](target)
    _reseal(target, source_hash)
    report = check_archive(target, out=target / fmt.REPORT_FILE)
    fired = [
      {key: f[key] for key in ("code", "severity", "source", "ref", "detail")}
      for checker in report["checker"]
      if checker["name"] == spec.checker
      for f in checker["findings"]
      if f["code"] in spec.codes
    ]
    killed = bool(fired) and report["t_verdict"] == "FAIL" and not report["archive_findings"]
    rows.append(
      {
        "id": spec.id,
        "target_checker": spec.checker,
        "expected_codes": list(spec.codes),
        "description": spec.description,
        "variant": variant,
        "archive_dir": str(target),
        "archive": report["archive"],
        "report_path": str(target / fmt.REPORT_FILE),
        "report_sha256": _sha256((target / fmt.REPORT_FILE).read_bytes()),
        "t_verdict": report["t_verdict"],
        "g2_pass": report["g2_pass"],
        "checker_status": {checker["name"]: checker["status"] for checker in report["checker"]},
        "archive_findings": report["archive_findings"],
        "observed": fired,
        "killed": killed,
      }
    )
  unchanged = _sha256((source / fmt.EVIDENCE_FILE).read_bytes()) == source_hash
  document: dict[str, Any] = {
    "schema": MUTATION_SCHEMA,
    "source": {
      "archive_dir": str(source),
      **baseline["archive"],
      "t_id": baseline["t_id"],
      "window_id": baseline["window_id"],
      "t_verdict": baseline["t_verdict"],
      "g2_pass": baseline["g2_pass"],
    },
    "checkers": list(CHECKER_NAMES),
    "mutants": rows,
    "all_killed": all(row["killed"] for row in rows),
    "source_unchanged": unchanged,
    "notes": "Each mutant is a copy of the positive archive with one intentional defect whose "
    "seal and file hashes were recomputed, so only a behavioral checker code can reject it.",
  }
  receipt_path = Path(receipt) if receipt is not None else out_dir / MUTATION_RECEIPT
  receipt_path.parent.mkdir(parents=True, exist_ok=True)
  receipt_path.write_text(json.dumps(document, sort_keys=True, indent=2) + "\n")
  return document


def _read_jsonl_file(path: Path) -> list[dict[str, Any]]:
  return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _write_jsonl_file(path: Path, rows: list[dict[str, Any]]) -> None:
  path.write_text("".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows))


def _load_window_file(directory: Path) -> dict[str, Any]:
  return _load_window((directory / fmt.WINDOW_FILE).read_bytes(), [])


def _store_window_file(directory: Path, window: dict[str, Any]) -> None:
  on_disk = {
    **window,
    "records": [
      {**r, "payload_bytes": r["payload_bytes"].hex() if r.get("payload_bytes") is not None else None}
      for r in window["records"]
    ],
  }
  (directory / fmt.WINDOW_FILE).write_text(_dumps_window(on_disk) + "\n")


def _dumps_window(value: Any) -> str:
  return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _renumber(window: dict[str, Any], meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """seq, r1_seq and the wire_meta seq follow the new record order; tick lines stay first."""
  ticks = [m for m in meta if not isinstance(m.get("seq"), int)]
  lines = [m for m in meta if isinstance(m.get("seq"), int)]
  ordered: list[dict[str, Any]] = []
  for index, record in enumerate(window["records"]):
    line = next(m for m in lines if m["seq"] == record["seq"])  # first match: copies share a seq
    lines.remove(line)
    record["seq"] = index
    if "r1_seq" in record:
      record["r1_seq"] = index
    line["seq"] = index
    ordered.append(line)
  window["first_seq"] = 0
  window["last_seq"] = len(window["records"]) - 1
  window["record_count"] = len(window["records"])
  return ticks + ordered


def _predecessor_tick(archive: Archive, seq: int, tile: int) -> tuple[int, int]:
  """(cycle, edge) of the same-Tile record right before `seq`, or of that record itself."""
  before = [e for e in archive.events if e.seq < seq and e.tile == tile and e.edge is not None]
  own = next(e for e in archive.events if e.seq == seq)
  predecessor_edge = before[-1].edge if before else None
  if predecessor_edge is not None and own.edge is not None:
    return (before[-1].cycle, predecessor_edge)
  return (own.cycle, int(own.edge) if own.edge is not None else 0)


def _move_wire_record(directory: Path, seq: int, before_seq: int | None, cycle: int, edge: int) -> None:
  window = _load_window_file(directory)
  moving = next(r for r in window["records"] if r["seq"] == seq)
  ordered = [r for r in window["records"] if r["seq"] != seq]
  position = next((i for i, r in enumerate(ordered) if r["seq"] == before_seq), len(ordered))
  moving["cycle"] = cycle
  ordered.insert(position, moving)
  window["records"] = ordered
  meta = _read_jsonl_file(directory / fmt.WIRE_META_FILE)
  for line in meta:
    if line.get("seq") == seq:
      line["cycle"] = cycle
      line["edge_ordinal"] = edge
  renumbered = _renumber(window, meta)
  _store_window_file(directory, window)
  _write_jsonl_file(directory / fmt.WIRE_META_FILE, renumbered)


def _mutate_seq_gap(directory: Path) -> str:
  window = _load_window_file(directory)
  records = window["records"]
  first = records[0]["seq"] if records else None
  candidates = [i for i, r in enumerate(records) if r["seq"] != first and r.get("kind") not in MARKER_KINDS]
  if not candidates:
    raise MutationError("no wire record can be dropped without touching the first seq")
  index = candidates[len(candidates) // 2]
  dropped = records[index]
  del records[index]
  meta = _read_jsonl_file(directory / fmt.WIRE_META_FILE)
  _write_jsonl_file(directory / fmt.WIRE_META_FILE, [m for m in meta if m.get("seq") != dropped["seq"]])
  _renumber_seqs_untouched(window)
  _store_window_file(directory, window)
  return f"dropped seq {dropped['seq']} ({dropped.get('kind')}) at cycle {dropped['cycle']}"


def _renumber_seqs_untouched(window: dict[str, Any]) -> None:
  """Header counts follow the shortened record list; the surviving seq values are untouched."""
  window["last_seq"] = window["records"][-1]["seq"] if window["records"] else -1
  window["record_count"] = len(window["records"])


def _memory_key(event: WireEvent) -> tuple[int, int, int]:
  return (event.tile, int(event.fields["txn_id"]), int(event.fields["slice_id"]))


def _task_of(event: WireEvent) -> tuple[int, ...]:
  names = ("launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle")
  return tuple(int(event.fields[name]) for name in names)


def _ctx_of(event: WireEvent) -> tuple[int, int]:
  return (int(event.fields["ctx_slot"]), int(event.fields["ctx_generation"]))


def _lease_release_index(events: list[dict[str, Any]]) -> int | None:
  return next(
    (
      i
      for i, e in enumerate(events)
      if e.get("thread") == "Lifecycle" and e.get("name") == "task_lease_release"
    ),
    None,
  )


def _mutate_early_read(directory: Path) -> str:
  """A consumer is moved before the fact it must follow: a MEM_RSP before its MEM_REQ, else a
  load answer after the input_released it must precede, else a lease release before the terminal."""
  from checkers.c2_partial_order import index_requests

  archive = load_archive(directory)
  headers = [e for e in archive.events if e.record_kind in HEADER_KINDS]
  requests: dict[tuple[int, int, int], WireEvent] = {}
  for event in headers:
    if event.message_type == "MEM_REQ" and event.direction == "T2G":
      requests.setdefault(_memory_key(event), event)
  responses = [e for e in headers if e.message_type == "MEM_RSP" and e.direction == "G2T"]
  for response in responses:
    request = requests.get(_memory_key(response))
    if request is not None and request.seq < response.seq:
      cycle, edge = _predecessor_tick(archive, request.seq, request.tile)
      _move_wire_record(directory, response.seq, request.seq, cycle, edge)
      return f"MEM_RSP seq {response.seq} moved before its MEM_REQ seq {request.seq}"
  _, txn_task, _ = index_requests(headers)
  task_ctx = {(tile, info[0]): info[1] for (tile, _txn), info in txn_task.items()}
  signals = [
    e for e in headers if e.message_type == "PHASE_SIGNAL" and e.fields.get("direction") == "input_released"
  ]
  for signal in signals:
    for response in responses:
      request = requests.get(_memory_key(response))
      if response.seq >= signal.seq or request is None:
        continue
      if task_ctx.get((signal.tile, _task_of(signal))) != _ctx_of(request):
        continue
      after = next((e.seq for e in archive.events if e.seq > signal.seq), None)
      _move_wire_record(directory, response.seq, after, signal.cycle, int(signal.edge or 0))
      return f"MEM_RSP seq {response.seq} moved after input_released seq {signal.seq}"
  path = directory / fmt.OWNER_EVENTS_FILE
  events = _read_jsonl_file(path)
  completion = next((e for e in headers if e.message_type == "TASK_COMPLETION"), None)
  index = _lease_release_index(events)
  if completion is None or index is None:
    raise MutationError("no consumer, load or release exists to move before its producer")
  events[index]["cycle"] = completion.cycle
  events[index]["position"] = "pre_p0"
  _write_jsonl_file(path, events)
  return f"task_lease_release ordinal {index} moved to pre-P0 of cycle {completion.cycle}"


def _mutate_duplicate_reclaim(directory: Path) -> str:
  path = directory / fmt.OWNER_EVENTS_FILE
  events = _read_jsonl_file(path)
  index = _lease_release_index(events)
  if index is not None:
    events.insert(index + 1, dict(events[index]))
    for ordinal, event in enumerate(events):
      event["ordinal"] = ordinal
    _write_jsonl_file(path, events)
    return f"task_lease_release ordinal {index} duplicated at cycle {events[index]['cycle']}"
  archive = load_archive(directory)
  completion = next(
    (e for e in archive.events if e.message_type == "TASK_COMPLETION" and e.record_kind == "t2g_header"),
    None,
  )
  if completion is None:
    raise MutationError("no lease release or task terminal exists to duplicate")
  window = _load_window_file(directory)
  meta = _read_jsonl_file(directory / fmt.WIRE_META_FILE)
  record = next(r for r in window["records"] if r["seq"] == completion.seq)
  position = next(i for i, r in enumerate(window["records"]) if r["seq"] == completion.seq)
  window["records"].insert(position + 1, dict(record))
  line = next(m for m in meta if m.get("seq") == completion.seq)
  meta.append(dict(line))
  renumbered = _renumber(window, meta)
  _store_window_file(directory, window)
  _write_jsonl_file(directory / fmt.WIRE_META_FILE, renumbered)
  return f"TASK_COMPLETION seq {completion.seq} duplicated on its own tick"


_MUTATIONS: dict[str, Callable[[Path], str]] = {
  "seq_gap": _mutate_seq_gap,
  "early_read": _mutate_early_read,
  "duplicate_reclaim": _mutate_duplicate_reclaim,
}


def _reseal(directory: Path, source_hash: str) -> None:
  """Recompute the window seal and every file hash on purpose (the defect must stay hidden)."""
  window = _load_window_file(directory)
  window["seal"] = w7.seal_window(window)
  _store_window_file(directory, window)
  path = directory / fmt.EVIDENCE_FILE
  evidence = json.loads(path.read_text())
  for name, info in evidence["files"].items():
    if name == fmt.EVIDENCE_FILE:
      continue
    target = directory / name
    if target.is_file():
      data = target.read_bytes()
      info["sha256"] = _sha256(data)
      info["len"] = len(data)
  evidence["counts"]["records"] = len(window["records"])
  evidence["mutation"] = {
    "defective_copy": True,
    "derived_from_evidence_json_sha256": source_hash,
    "note": "intentional defect window; never evidence of a DUT run",
  }
  path.write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
  argv = list(sys.argv[1:] if argv is None else argv)
  if argv and argv[0] == "mutate":
    return _main_mutate(argv[1:])
  parser = argparse.ArgumentParser(
    description="C041 G2 trace checkers (C1 format, C2 partial order, C3 conservation)"
  )
  parser.add_argument(
    "archive", type=Path, help="directory holding evidence.json of a sealed trace archive"
  )
  parser.add_argument(
    "--out",
    type=Path,
    default=None,
    help="write checker_report.json here (default: <archive>/checker_report.json)",
  )
  args = parser.parse_args(argv)
  report = check_archive(args.archive, args.out or (args.archive / fmt.REPORT_FILE))
  summary = {
    "t_verdict": report["t_verdict"],
    "g2_pass": report["g2_pass"],
    "checkers": [(c["name"], c["status"]) for c in report["checker"]],
  }
  print(json.dumps(summary))
  return EXIT[report["t_verdict"]]


def _main_mutate(argv: list[str]) -> int:
  parser = argparse.ArgumentParser(
    description="build re-sealed defect copies of a positive archive and prove the checkers kill them"
  )
  parser.add_argument("source", type=Path, help="a positive sealed trace archive (PASS)")
  parser.add_argument("--out", type=Path, default=None, help="directory for the mutant copies")
  parser.add_argument(
    "--receipt", type=Path, default=None, help="receipt path (default: <out>/mutation_receipt.json)"
  )
  args = parser.parse_args(argv)
  try:
    document = mutate_archive(
      args.source, args.out or (args.source.parent / f"{args.source.name}_mutants"), args.receipt
    )
  except MutationError as exc:
    print(json.dumps({"error": "MUTATION_REFUSED", "detail": str(exc)}))
    return 1
  print(
    json.dumps(
      {
        "all_killed": document["all_killed"],
        "source_unchanged": document["source_unchanged"],
        "mutants": [(row["id"], row["killed"], row["t_verdict"]) for row in document["mutants"]],
      }
    )
  )
  return 0 if document["all_killed"] and document["source_unchanged"] else 1


if __name__ == "__main__":
  sys.exit(main())
