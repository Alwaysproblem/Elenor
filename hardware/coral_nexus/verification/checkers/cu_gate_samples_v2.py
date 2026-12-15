"""Join the externally witnessed launch roster to the closed raw sample set, before scoring."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from hardware.coral_nexus.verification.checkers import cu_gate_functional_v2 as functional
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, uint
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_gate_metrics_v2 import ROW_IDS
from hardware.coral_nexus.verification.checkers.cu_gate_review_v2 import Approval, _document
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs
from pipeline_validator.cosim.cu_capture import EVIDENCE, PASSIVE_ONLY
from pipeline_validator.cosim.cu_tasks import check_reservation
from pipeline_validator.cosim.native_vme_dual import collect_dispatches

Key = tuple[str, str, int]
_COLUMNS = {"row", "temperature", "repetition", "normal_run", "passive_run"}
_MODES = ("normal", "passive")
_PROBES = (
  "arch_raw.jsonl",
  "issue_raw.jsonl",
  "probes.txt",
  "rvv_falu_uop.jsonl",
  "rvv_service.jsonl",
  "vme_region_raw.jsonl",
)


@dataclass(frozen=True, slots=True)
class Roster:
  enrollment: dict
  planned: dict[Key, dict]
  supplied: dict[Key, dict]
  nonces: set[str]


def required() -> tuple[Key, ...]:
  sampling = obs.load()["sampling"]
  return tuple(
    (name, temp, rep)
    for name in ROW_IDS
    for temp in sampling["repetitions"]
    for rep in sampling["repetition_ids"]
  )


def coordinates(key: Key) -> dict:
  name, temp, rep = key
  return {"row": name, "temperature": temp, "repetition": rep}


def _keyed(rows: object, keys: set[Key], *, closed: bool) -> dict[Key, dict]:
  if not isinstance(rows, list):
    raise CaptureError("input_error", "sample roster must be a list")
  result = {}
  for row in rows:
    fields(row, _COLUMNS | {"status", "members"} if closed else _COLUMNS, "sample")
    name, temp, rep = row["row"], row["temperature"], row["repetition"]
    if not isinstance(name, str) or not isinstance(temp, str) or type(rep) is not int:
      raise CaptureError("input_error", "invalid sample key")
    key = (name, temp, rep)
    if key not in keys or key in result:
      raise CaptureError("input_error", f"unexpected or duplicate measurement {key}")
    if closed:
      if not isinstance(row["members"], dict) or row["status"] not in (
        "captured",
        "incomplete",
        "not_run",
        "failed",
      ):
        raise CaptureError("input_error", f"invalid close record for {key}")
      if row["status"] == "not_run" and row["members"]:
        raise CaptureError("input_error", f"unrun row with captured evidence: {key}")
    result[key] = row
  return result


def enroll(root: Path, index: dict, approval: Approval, keys: tuple[Key, ...]) -> Roster:
  """A trusted close cannot retroactively redefine the separately witnessed pre-sample enrollment."""
  if digest(index) != approval.evidence_sha256:
    raise CaptureError("input_error", "index differs from the witnessed measurement close")
  binding = {
    "batch": approval.batch,
    "launch_nonce": approval.launch_nonce,
    "registration_sha256": approval.registration_sha256,
    "subject_sha256": approval.subject_sha256,
  }
  header = {
    **binding,
    "schema": "cn_cu_enrollment/v2",
    "approved_at": approval.approved_at,
    "launch_at": approval.launch_at,
  }
  launch = fields(
    _document(resolve(root, index["enrollment"]["path"]), approval.enrollment_sha256),
    {*header, "samples", "functional", "inventory", "calibration"},
    "enrollment",
  )
  if not same_json(header, {k: launch[k] for k in header}):
    raise CaptureError("input_error", "launch subject, batch, nonce or time differs from trusted approval")
  planned = _keyed(launch["samples"], set(keys), closed=False)
  supplied = _keyed(index["samples"], set(keys), closed=True)
  seen = {approval.batch, approval.launch_nonce}
  for key, entry in planned.items():
    for mode in _MODES:
      run = hex_id(entry[f"{mode}_run"], mode + " run", 32)
      if run in seen:
        raise CaptureError("input_error", f"reused mode, row or trial nonce: {key}")
      seen.add(run)
    actual = supplied.get(key)
    if actual and not same_json(entry, {field: actual[field] for field in _COLUMNS}):
      raise CaptureError("input_error", f"sample identity differs from pre-launch commitment: {key}")
  if supplied.keys() - planned.keys():
    raise CaptureError("input_error", "observations outside the pre-launch enrollment")
  if planned.keys() != set(keys):
    raise CaptureError("INCOMPLETE", "missing required row, temperature or repetition in enrollment")
  specs = functional.requirements()["rows"]
  registered = functional._roster(launch["functional"], set(specs), "functional enrollment")
  for name, spec in specs.items():
    functional._enroll(spec, registered[name], binding, seen)
  return Roster(launch, planned, supplied, seen)


def _required_files(prepared: PreparedRow) -> set[str]:
  row = prepared.row
  both = {*EVIDENCE, "boundary.json", *(name + ".bin" for name in prepared.outputs)}
  paths = {f"{m}/{name}" for name in both for m in _MODES}
  if row.cu:
    paths.update(f"passive/{name}" for name in PASSIVE_ONLY)
  if not row.cu or row.workload in ("short_tail", "fused"):
    paths.update(f"passive/probe/{name}" for name in _PROBES)
  if row.cu and row.workload == "short_tail":
    paths.add("passive/probe/r5_entry.jsonl")
  return paths


def _members(
  root: Path, rel: str, prepared: PreparedRow, members: dict, seen: set[tuple[int, int]]
) -> None:
  required = _required_files(prepared)
  if members.keys() - required:
    raise CaptureError("input_error", f"unknown raw members, summary or debug instrumentation: {rel}")
  if missing := required - members.keys():
    raise CaptureError("INCOMPLETE", f"missing raw members for {rel}: {sorted(missing)}")
  for name in sorted(required):
    path = resolve(root, f"{rel}/{name}")
    stat = path.stat()
    key = stat.st_dev, stat.st_ino
    if key in seen:
      raise CaptureError("input_error", f"raw member also used by another mode or trial: {rel}/{name}")
    seen.add(key)
    if sha(path) != hex_id(members[name], "closed member digest"):
      raise CaptureError("input_error", f"raw data changed after measurement close: {rel}/{name}")
  base = root / rel
  for path in base.rglob("*"):
    if path.is_symlink() or (not path.is_dir() and path.relative_to(base).as_posix() not in members):
      if path.name == "incomplete.json":
        raise CaptureError("INCOMPLETE", f"incomplete marker in {rel}")
      raise CaptureError("input_error", f"unwitnessed raw file or debug capture in {rel}")


def bind_trial(item: PreparedRow, approval: Approval, enrolled: dict) -> PreparedRow:
  """Derive the exact expected identity, leaving the shared cold/warm Loader objects immutable."""
  if (
    item.identity["scenario"]["batch"] != approval.batch or item.row.temperature != enrolled["temperature"]
  ):
    raise CaptureError("input_error", "mixed acquisition batch or residency class")
  stamp = {
    "schema": "cn_cu_sample/v2",
    **enrolled,
    "batch": approval.batch,
    "subject_sha256": approval.subject_sha256,
    "launch_nonce": approval.launch_nonce,
    "enrollment_sha256": approval.enrollment_sha256,
    "approved_at": approval.approved_at,
    "launch_at": approval.launch_at,
  }
  return replace(
    item,
    identity=item.identity
    | {"threshold_registration_sha256": approval.registration_sha256, "measurement": stamp},
  )


def preflight(root: Path, item: PreparedRow, key: Key, record: dict, seen: set[tuple[int, int]]) -> Path:
  name, temp, rep = key
  rel = f"measurements/{name}/{temp}/{rep}"
  _members(root, rel, item, record["members"], seen)
  pair = root / rel
  previous = None
  for mode in _MODES:
    manifest = json_object(pair / mode / "manifest.json")
    admissions = manifest.get("admissions")
    if not isinstance(admissions, list) or not admissions:
      raise CaptureError("INCOMPLETE", f"missing {mode} admission evidence: {rel}")
    expected = item.identity | {"mode": mode, "nonce": record[mode + "_run"], "admissions": admissions}
    if not same_json(manifest, expected):
      raise CaptureError(
        "input_error", f"{rel}/{mode}: wrong launch, build, program, work or sample identity"
      )
    if previous is not None and not same_json(previous, admissions):
      raise CaptureError("input_error", f"different admission identities for {rel}")
    previous = admissions
  return pair


def _reservation_ledger(journal: dict, owners: dict[int, dict], snapshots: list[dict]) -> None:
  """Match every W1 holder to the already regraded control link, not just the new Task.

  A successful PLAN can acquire credit before COMMIT reaches the link. From COMMIT on,
  the charge is mandatory through rollback ACK (including stale attempts) or TASK_COMPLETION.
  A peer can have issued FINAL without having received its own ACCEPTED yet.
  """
  attempts = {t["txn_id"]: t["task_key"]["dispatch_ordinal"] for t in journal["tickets"]}
  possible: set[int] = set()
  committed: set[int] = set()
  finals: set[int] = set()
  accepted: dict[int, int] = {}
  released = 0
  admissions = iter(snapshots)
  for msg in journal["messages"]:
    kind = msg["type"]
    if kind not in ("ACK", "TASK_COMMIT", "TASK_COMMIT_FINAL", "TASK_COMPLETION"):
      continue
    data = msg["fields"]
    stage = data["ack_for_message_type"] if kind == "ACK" else None
    if kind == "TASK_COMPLETION" or stage == "TICKET_ROLLBACK":
      txn = accepted.pop(data["dispatch_ordinal"]) if kind == "TASK_COMPLETION" else data["txn_id"]
      possible.remove(txn)
      committed.remove(txn)
      finals.discard(txn)
      released += 1
      continue
    txn = data["txn_id"]
    if stage == "TASK_PLAN" and data["outcome"] == "ACCEPTED":
      possible.add(txn)
    elif kind == "TASK_COMMIT":
      committed.add(txn)
    elif kind == "TASK_COMMIT_FINAL":
      finals.add(txn)
    elif stage == "TASK_COMMIT_FINAL":
      accepted[attempts[txn]] = txn
      live = next(admissions)
      seen: set[int] = set()
      for holder in live["holders"]:
        key = uint(holder, "txn_id")
        if key not in possible or key in seen:
          fail("duplicate or non-live W1 reservation")
        seen.add(key)
        ordinal = attempts[key]
        if not same_json(holder["owner"], owners[ordinal]):
          fail("W1 holder changed owner or generation")
        state = holder["state"]
        if (state == "accepted") != (accepted.get(ordinal) == key) or (
          key in finals and state not in ("accepted", "final_commit")
        ):
          fail("W1 holder state differs from FINAL acknowledgement")
      if (
        uint(live, "tile_id")
        or not committed <= seen
        or uint(live, "releases") != released
        or uint(live, "reserves") != released + len(seen)
      ):
        fail("unbalanced W1 reservations including compensated holds")


def check_charges(item: PreparedRow, pair: Path, report: dict) -> None:
  """Assert that the measured Frame geometry and W1 quota are those of the verified dispatch."""
  passive = pair / "passive"
  journal = json_object(passive / "boundary.json")
  commits = {
    msg["fields"]["txn_id"]: msg["fields"] for msg in journal["messages"] if msg["type"] == "TASK_COMMIT"
  }
  tickets = [t for t in journal["tickets"] if "accepted_edge" in t]
  records = json_object(passive / "manifest.json")["admissions"]
  owners = {a["owner"]["task_key"]["dispatch_ordinal"]: a["owner"] for a in records}
  roles = collect_dispatches(item.entry)
  if len(tickets) != len(roles) or owners.keys() != set(range(len(roles))):
    raise CaptureError("INCOMPLETE", "missing W1 FINAL for the compiled program")
  snapshots = json_object(passive / "services.json")["reservations"]
  if not isinstance(snapshots, list) or len(snapshots) != (len(records) if item.row.cu else 0):
    raise CaptureError("INCOMPLETE", "missing or substituted detached W1 quota")
  for adm in records:
    owner = adm["owner"]
    ordinal = owner["task_key"]["dispatch_ordinal"]
    (ticket,) = (t for t in tickets if t["task_key"] == owner["task_key"])
    commit = commits[ticket["txn_id"]]
    layout = roles[ordinal][2].tile_program.layout
    if (
      layout is None
      or uint(commit, "l1_reserved_bytes") != layout.reserved_bytes
      or uint(commit, "l1_stripe_bytes") != layout.stripe_bytes
    ):
      fail("observed W1 Frame differs from the compiled program")
  if item.row.cu:
    _reservation_ledger(journal, owners, snapshots)
    setups = {p.identity.package_hash.hex(): p.identity for p in item.provider_args["exec_projections"]}
    for live in snapshots:
      for holder in live["holders"]:
        ordinal = holder["owner"]["task_key"]["dispatch_ordinal"]
        image = item.images[item.row.waves[ordinal].slot]
        policy = image.view["binding_manifest"]["kernels"][0]["setup_policy"]
        check_reservation(
          live,
          owners[ordinal],
          setups[image.package_hash],
          item.target,
          policy["task_pairs"],
          holder["txn_id"],
        )
  if report["total_tasks"] != len(item.row.measured):
    fail("priming task counted or measured task omitted")
