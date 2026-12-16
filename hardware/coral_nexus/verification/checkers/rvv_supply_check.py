"""T037: strict C2 supply stream and owner-exact DBus, bank and scalar accounting."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.rvv_trial import FAST_READ, LSU_MODES, check_trial

Record = dict[str, Any]
STREAM_SCHEMA = "cn_probe_rvv_supply/v1"
G_SCHEMA = "cn_probe_rvv_supply/v2"
_J_SCHEMA = "cn_probe_rvv_supply/v3"
_LINE_LIMIT = 16 * 1024
_RUN = re.compile(r"[0-9a-f]{32}")

# Width zero denotes a nested or non-numeric field checked separately, never an optional key.
_HEADER = {"schema": 0, "run": 0, "tile": 32, "contexts": 32, "banks": 32, "dp_lanes": 32}
_END = {"event": 0, "complete": 0, "records": 64, "first_edge": 64, "last_edge": 64}
_ROW = {
  "edge": 64,
  "lsu_valid": 4,
  "lsu_ready": 4,
  "dp": 0,
  "bus": 0,
  "bank": 0,
  "scalar": 0,
  "response": 0,
  "outstanding": 2,
}
# T043-G v2 rows add the packed early read publish and the Core data cycle of every P1 row.
_ROW_G = dict(_ROW, read_publish=2, read_data=0)
_LABELLED_HEADER = dict(_HEADER, trial=0)
_DP = {
  "lane": 2,
  "ctx": 1,
  "tag": 64,
  "pc": 32,
  "idx": 5,
  "last": 1,
  "falu": 1,
  "raw_rob": 1,
  "raw_lane": 1,
  "vr_limit": 1,
  "offer": 1,
  "rob_ready": 1,
  "rs_ready": 1,
  "fire": 1,
}
_OWNER = {"ctx": 1, "gen": 16, "seq": 32, "sub": 8}
_CMD = dict(_OWNER, pc=32, addr=32, write=1)
_VEC = dict(_CMD, mask=32)
_BUS = dict(_VEC, state=2, ready=1, launch=0, reply=0)
_LAUNCH = dict(_VEC, ready=1)
_STATUS = dict(_OWNER, status=2, error=4, ready=1)
_REPLY = dict(_STATUS, mask=32, injected=1, data=0)
_SCALAR = dict(_CMD, bytes=3, ready=1)
_RESPONSE = dict(_STATUS, pc=32, write=1)
_BANK = dict(
  _OWNER,
  eligible=1,
  selected=1,
  ready=1,
  accepted=1,
  held=1,
  txn=64,
  epoch=64,
  parts=0,
  conflicts=16,
  data_fire=1,
  done=1,
  finish=1,
  base=32,
  spm=32,
  stripe=32,
)


def _invalid(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _unique(pairs: list[tuple[str, Any]]) -> Record:
  obj = dict(pairs)
  if len(obj) != len(pairs):
    _invalid("duplicate JSON key in supply stream")
  return obj


def _uint(value: Any, bits: int) -> bool:
  return type(value) is int and 0 <= value < 1 << bits


def _eight(data: Any) -> bool:
  return type(data) is list and len(data) == 8 and all(_uint(word, 32) for word in data)


def _fast_read(trial: str) -> bool:
  """Only the selected read-publication gate changes the W4 release/data timing."""
  check_trial(trial, "supply trial")
  return trial in FAST_READ


def _fields(obj: Any, widths: dict[str, int], name: str) -> None:
  if type(obj) is not dict or obj.keys() != widths.keys():
    _invalid(f"wrong supply {name} fields")
  for key, bits in widths.items():
    if bits and not _uint(obj[key], bits):
      _invalid(f"supply {name}.{key} is not uint{bits}")


def _line(stream: BinaryIO, widths: dict[str, int], name: str) -> Record:
  raw = stream.readline(_LINE_LIMIT + 2)
  if not raw.endswith(b"\n") or raw.endswith(b"\r\n") or len(raw) > _LINE_LIMIT + 1:
    _invalid(f"missing, truncated, CRLF or oversized supply {name}")
  try:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
  except CaptureError:
    raise
  except (ValueError, RecursionError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed UTF-8 JSON supply {name}") from exc
  _fields(obj, widths, name)
  return obj


def _row(row: Record, edge: int, fast_read: bool) -> None:
  if row["edge"] != edge:
    _invalid(f"non-dense supply stream: expected edge {edge}")
  for name, widths, key, limit in (
    ("dp", _DP, "lane", 3),
    ("bank", _BANK, "ctx", 2),
    ("scalar", _SCALAR, "ctx", 2),
    ("response", _RESPONSE, "ctx", 2),
  ):
    items = row[name]
    if type(items) is not list or len(items) > limit:
      _invalid(f"invalid supply {name} array")
    previous = -1
    for item in items:
      _fields(item, widths, name)
      if not previous < item[key] < limit:
        _invalid(f"duplicate, unordered or out-of-range supply {name}.{key}")
      previous = item[key]
  for bank in row["bank"]:
    parts = bank["parts"]
    if type(parts) is not list or len(parts) > 4:
      _invalid("invalid supply bank.parts array")
    for part in parts:
      if (
        type(part) is not list
        or len(part) != 3
        or not _uint(part[0], 4)
        or not _uint(part[1], 16)
        or not _uint(part[2], 32)
      ):
        _invalid("invalid supply bank segment")
  bus = row["bus"]
  if bus is not None:
    _fields(bus, _BUS, "bus")
    if bus["launch"] is not None:
      _fields(bus["launch"], _LAUNCH, "launch")
    reply = bus["reply"]
    if reply is not None:
      _fields(reply, _REPLY, "reply")
      data = reply["data"]
      if not _eight(data):
        _invalid("supply reply.data must contain eight uint32 words")
  if fast_read and row["read_data"] is not None and not _eight(row["read_data"]):
    _invalid("supply read_data must be null or contain eight uint32 words")


def iter_supply(path: Path, *, run: str, last_edge: int, trial: str = "R") -> Iterator[Record]:
  """Check the trailer before yielding the last row, even for a bounded lockstep consumer."""
  fast_read = _fast_read(trial)
  labelled = fast_read or trial in LSU_MODES
  if type(run) is not str or not _RUN.fullmatch(run) or not _uint(last_edge, 64) or not last_edge:
    raise CaptureError("input_error", "invalid supply run or expected DUT edge window")
  try:
    with path.open("rb") as stream:
      header = _line(stream, _LABELLED_HEADER if labelled else _HEADER, "header")
      if type(header["run"]) is not str or not _RUN.fullmatch(header["run"]):
        _invalid("malformed supply run ID")
      if header["run"] != run:
        raise CaptureError("input_error", "supply run ID mismatch")
      # J keeps the reference data path, JG requires the fast read fields; both bind the trial.
      if header != {
        "schema": _J_SCHEMA if trial in LSU_MODES else G_SCHEMA if fast_read else STREAM_SCHEMA,
        "run": run,
        "tile": 0,
        "contexts": 2,
        "banks": 16,
        "dp_lanes": 3,
      } | ({"trial": trial} if labelled else {}):
        _invalid("wrong supply schema or C2 geometry")
      for edge in range(1, last_edge + 1):
        row = _line(stream, _ROW_G if fast_read else _ROW, "row")
        _row(row, edge, fast_read)
        if edge == last_edge:
          end = _line(stream, _END, "trailer")
          if (
            end["event"] != "end"
            or end["complete"] is not True
            or end["first_edge"] != 1
            or end["last_edge"] != last_edge
            or end["records"] != last_edge
          ):
            _invalid("incomplete or inconsistent supply trailer")
          if stream.read(1):
            _invalid("extra bytes after supply trailer")
        yield row
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read supply stream: {exc}") from exc


def _fail(edge: int, reason: str) -> NoReturn:
  raise CaptureError("FAIL", f"supply edge {edge}: {reason}")


def _match(edge: int, name: str, actual: Record, expected: Record, fields: dict[str, int]) -> None:
  for key in fields:
    if actual[key] != expected[key]:
      _fail(edge, f"{name} {key} mismatch: {actual[key]} != {expected[key]}")


def _pieces(edge: int, vector: Record, window: tuple[int, int, int]) -> list[list[int]]:
  """Maximal requested runs in DBus lane order, before the four-piece compound cut."""
  base, spm, stripe = window
  if not stripe:
    _fail(edge, "zero window stripe")
  parts: list[list[int]] = []
  mask = vector["mask"]
  while mask:
    lane = (mask & -mask).bit_length() - 1
    offset = vector["addr"] + lane - base
    if offset < 0:
      _fail(edge, "requested byte precedes window base")
    index, within = divmod(offset, stripe)
    address = spm + (index // 16) * stripe + within
    run = mask >> lane
    length = min((run ^ (run + 1)).bit_length() - 1, stripe - within)
    if address + length > 1 << 16:
      _fail(edge, "window maps outside physical bank")
    parts.append([index % 16, address, length])
    mask &= ~(((1 << length) - 1) << lane)
  return parts


def _stall(vector: Record, reason: str, edge: int) -> None:
  """Keep inclusive intervals, not per-cycle copies of a held transaction."""
  spans = vector["blocked"].setdefault(reason, [])
  if spans and spans[-1][1] + 1 == edge:
    spans[-1][1] = edge
  else:
    spans.append([edge, edge])


class _Beat:
  """One latched DBus row. Multiple such rows can have the same super-slot identity."""

  def __init__(self, edge: int, bus: Record, fast_read: bool) -> None:
    if bus["addr"] % 32 or not bus["mask"]:
      _fail(edge, "unaligned or empty DBus row")
    self.record: Record = {key: bus[key] for key in _VEC}
    self.record.update(
      offer_edge=edge,
      bank_edges=[],
      compounds=[],
      hold_edges=[],
      bank_conflict_edges=[],
      conflict_masks=[],
      blocked={},
    )
    self.state = 1  # next pre-edge bridge state
    self.fast_read = fast_read
    self.pieces: list[list[int]] = []
    self.holder: Record | None = None
    self.remaining = 0
    self.published: int | None = None

  def bank(
    self, edge: int, bank: Record, epochs: list[int], windows: dict[int, tuple[int, int, int]]
  ) -> None:
    v = self.record
    _match(edge, "bank owner", bank, v, _OWNER)
    ctx = v["ctx"]
    window = bank["base"], bank["spm"], bank["stripe"]
    if windows.setdefault(ctx, window) != window:
      _fail(edge, "installed bank window base/spm/stripe changed")
    if not self.pieces:
      v["base"], v["spm"], v["stripe"] = window
      self.pieces = _pieces(edge, v, window)
    if bank["selected"] and not bank["eligible"]:
      _fail(edge, "bank selected without eligibility")
    if bank["accepted"] != (bank["selected"] & bank["ready"]):
      _fail(edge, "bank acceptance differs from selected && ready")
    if not bank["selected"] and (bank["parts"] or bank["conflicts"]):
      _fail(edge, "unselected bank carries pieces or conflict")
    if bank["held"] != (self.holder is not None):
      _fail(edge, "bank holder does not match accepted compound")
    if self.holder is not None:
      self._held(edge, bank)
      return
    if not bank["eligible"] or bank["data_fire"] or bank["done"] or bank["finish"]:
      _fail(edge, "bank activity without an eligible request or holder")
    if not bank["selected"]:
      if bank["txn"] or bank["epoch"]:
        _fail(edge, "unselected bank carries transaction identity")
      _stall(v, "bank_not_selected", edge)
      return
    index = len(v["compounds"])
    txn = v["gen"] << 48 | v["seq"] << 16 | ctx << 8 | index
    if bank["txn"] != txn:
      _fail(edge, "bank transaction owner or compound index mismatch")
    if bank["epoch"] <= epochs[ctx]:
      _fail(edge, "stale bank holder epoch")
    parts = bank["parts"]
    if not parts or parts != self.pieces[index * 4 : index * 4 + 4]:
      _fail(edge, "bank pieces disagree with stripe mapping or DBus byte mask")
    if bank["conflicts"]:
      mask = 0
      for number, _, _ in parts:
        mask |= 1 << number
      if bank["conflicts"] & ~mask or bank["ready"]:
        _fail(edge, "bank conflict outside request or on ready port")
      v["bank_conflict_edges"].append(edge)
      v["conflict_masks"].append(bank["conflicts"])
    elif not bank["accepted"]:
      _stall(v, "bank_other_gate", edge)
    else:
      epochs[ctx] = bank["epoch"]
      self.remaining = sum((addr % 32 + size + 31) // 32 for _, addr, size in parts)
      self.holder = {
        "txn": txn,
        "epoch": bank["epoch"],
        "parts": parts,
        "accept_edge": edge,
        "data_edges": [],
      }
      v["bank_edges"].append(edge)
      v["compounds"].append(self.holder)

  def _held(self, edge: int, bank: Record) -> None:
    holder = self.holder
    assert holder is not None
    if bank["eligible"] or bank["txn"] != holder["txn"] or bank["epoch"] != holder["epoch"]:
      _fail(edge, "bank holder eligibility, transaction or epoch changed")
    if bank["data_fire"]:
      if not self.remaining:
        _fail(edge, "extra bank data transfer")
      self.remaining -= 1
      holder["data_edges"].append(edge)
    if bank["done"]:
      if self.remaining:
        _fail(edge, "bank done before all data transfers")
      # C029 done is a level until the release request, not another completion.
      holder.setdefault("done_edge", edge)
    if bank["finish"]:
      if "done_edge" not in holder or holder["done_edge"] >= edge:
        _fail(edge, "bank finish without earlier terminal")
      holder["finish_edge"] = edge
      self.holder = None
      if 4 * len(self.record["compounds"]) >= len(self.pieces):
        # V_FIN -> V_ACQ (empty cursor) -> registered vec_rsp_valid. A G or HG read is published
        # at its last owned finish instead; the ledger requires that row's read publish bitmap.
        self.published = edge + (1 if self.fast_read and not self.record["write"] else 2)

  def wait(self, edge: int, bank: list[Record], reply: Record | None, ledger: SupplyLedger) -> None:
    v = self.record
    if self.published is None:
      if reply is not None:
        _fail(edge, "W4 reply before bank coverage and release")
      if bank:
        self.bank(edge, bank[0], ledger.epochs, ledger.windows)
      elif self.holder is not None:
        _fail(edge, "bank holder disappeared before finish")
      else:
        _stall(v, "bank_not_eligible", edge)
      return
    if bank:
      _fail(edge, "extra bank activity after complete byte coverage")
    if edge < self.published:
      if reply is not None:
        _fail(edge, "premature W4 reply before registered publication")
      return
    if reply is None:
      _fail(edge, "missing or withdrawn W4 reply")
    _match(edge, "W4 reply owner", reply, v, _OWNER)
    if reply["status"] or reply["error"]:
      _fail(edge, "unsuccessful W4 reply")
    if v["write"]:
      if reply["mask"] or any(reply["data"]):
        _fail(edge, "store reply carries read bytes")
    elif reply["mask"] & v["mask"] != v["mask"]:
      _fail(edge, "W4 read reply misses requested bytes")
    if edge == self.published:
      v.update(reply_offer_edge=edge, reply_mask=reply["mask"], reply_data=reply["data"])
    elif reply["mask"] != v["reply_mask"] or reply["data"] != v["reply_data"]:
      _fail(edge, "held W4 reply mask or data changed")
    if reply["injected"]:
      if reply["ready"] or v["write"]:
        _fail(edge, "injected hold on transferring or non-read W4 reply")
      v["hold_edges"].append(edge)
    elif not reply["ready"]:
      _stall(v, "reply_not_ready", edge)
    else:
      v["reply_edge"] = edge
      self.state = 3


class SupplyLedger:
  """Reconcile validated supply rows independently of the dispatch/retirement grader."""

  def __init__(self, owners: dict[int, int], *, trial: str = "R") -> None:
    if not owners or not all(_uint(c, 1) and _uint(g, 16) for c, g in owners.items()):
      raise CaptureError("input_error", "invalid supply owner generations")
    self.owners = owners
    self.edge = 0
    self.epochs = [0, 0]
    self.windows: dict[int, tuple[int, int, int]] = {}
    self.beat: _Beat | None = None
    self.vectors: list[Record] = []
    self.scalars: list[Record] = []
    self.pending: dict[int, Record] = {}
    self.seen: set[tuple[int, int, int, int]] = set()
    self.busy = [0, 0]
    self.fast_read = _fast_read(trial)
    self.read_data: Record | None = None

  def _owner(self, command: Record) -> None:
    if self.owners.get(command["ctx"]) != command["gen"]:
      _fail(self.edge, "unadmitted Context or wrong owner generation")

  def step(self, row: Record) -> None:
    self.edge += 1
    if row["edge"] != self.edge:
      _invalid(f"nonconsecutive supply ledger edge {self.edge}")
    if self.fast_read:
      self._core_data(row["read_data"])
    if self.pending or row["scalar"] or row["response"]:
      self._scalar(row["scalar"], row["response"])
    if self.beat is not None or row["bus"] is not None or row["bank"] or row["outstanding"]:
      self._bridge(row["bus"], row["bank"], row["outstanding"])
    if self.fast_read:
      self._publish(row)

  def _bridge(self, bus: Record | None, bank: list[Record], outstanding: int) -> None:
    edge = self.edge
    beat = self.beat
    state = beat.state if beat else 0
    if len(bank) > 1 or (bank and state != 2):
      _fail(edge, "concurrent vector bank grants or bank activity outside W4 wait")
    if bus is None:
      _fail(edge, "missing DBus presentation while outstanding")
    if bus["state"] != state or bus["ready"] != (state == 3):
      _fail(edge, "DBus bridge state or completion ready mismatch")
    if bus["launch"] is not None and state != 1:
      _fail(edge, "extra W4 launch outside bridge launch state")
    if bus["reply"] is not None and state != 2:
      _fail(edge, "W4 reply without outstanding launch")
    expected = 1 << bus["ctx"] if state in (1, 2) else 0
    if outstanding != expected:
      _fail(edge, "outstanding bridge bitmap disagrees with single physical slot")
    if beat is None:
      self._owner(bus)
      self.beat = _Beat(edge, bus, self.fast_read)
      return
    v = beat.record
    _match(edge, "held DBus", bus, v, _VEC)
    if outstanding:
      self.busy[v["ctx"]] += 1
    if state == 1:
      launch = bus["launch"]
      if launch is None:
        _fail(edge, "missing W4 launch")
      _match(edge, "W4 launch", launch, v, _VEC)
      if launch["ready"]:
        v["launch_edge"] = edge
        beat.state = 2
      else:
        _stall(v, "launch_not_ready", edge)
    elif state == 2:
      beat.wait(edge, bank, bus["reply"], self)
    else:
      v["ready_edge"] = edge
      # Event boundaries [start, end): elapsed cycles, not additional blocked samples.
      v["handoff_intervals"] = {
        "offer_to_launch": [v["offer_edge"], v["launch_edge"]],
        "launch_to_first_bank": [v["launch_edge"], v["bank_edges"][0]],
        "release_to_reply_offer": [v["compounds"][-1]["finish_edge"], v["reply_offer_edge"]],
        "reply_to_core_ready": [v["reply_edge"], edge],
      }
      v["banks"] = sorted({number for number, _, _ in beat.pieces})
      if self.fast_read and not v["write"]:
        # The Core samples this reply in the next P1, even when the next DBus row is offered.
        self.read_data = v
      self.vectors.append(v)
      self.beat = None

  def _core_data(self, data: Any) -> None:
    """G and HG: the Core reads vdbus_rdata in the P1 right after a successful read transfer."""
    v, self.read_data = self.read_data, None
    if v is None:
      if data is not None:
        _fail(self.edge, "Core read data without an earlier read transfer")
    elif data is None:
      _fail(self.edge, "missing Core read data cycle after the read transfer")
    elif data != v["reply_data"]:
      _fail(self.edge, "Core read data differs from the transferred W4 reply")
    else:
      v["read_data_edge"] = self.edge

  def _publish(self, row: Record) -> None:
    """G and HG: vec_read_publish is high on exactly the row releasing a held read's last compound."""
    beat, bank = self.beat, row["bank"]
    # _bridge rejects any bank row after full byte coverage, so this row's real finish on a
    # published beat is that release. The expected bitmap never comes from timing.
    if (
      beat is not None
      and beat.published is not None
      and bank
      and bank[0]["finish"]
      and not beat.record["write"]
    ):
      if row["read_publish"] != 1 << beat.record["ctx"]:
        _fail(self.edge, "read publish bitmap differs from the final read release owner")
    elif row["read_publish"]:
      _fail(self.edge, "read publish outside the final release of a held read")

  def _scalar(self, commands: list[Record], responses: list[Record]) -> None:
    edge = self.edge
    for cmd in commands:
      ctx = cmd["ctx"]
      request = self.pending.get(ctx)
      if request is None:
        self._owner(cmd)
        if cmd["bytes"] not in (1, 2, 4):
          _fail(edge, "invalid scalar byte count")
        identity = ctx, cmd["gen"], cmd["seq"], cmd["sub"]
        if identity in self.seen:
          _fail(edge, "repeated scalar command identity")
        self.seen.add(identity)
        request = {key: cmd[key] for key in _CMD}
        request.update(bytes=cmd["bytes"], offer_edge=edge)
        self.pending[ctx] = request
      else:
        if "launch_edge" in request:
          _fail(edge, "second scalar command before response")
        _match(edge, "held scalar command", cmd, request, _CMD)
        if cmd["bytes"] != request["bytes"]:
          _fail(edge, "held scalar byte count changed")
      if cmd["ready"]:
        request["launch_edge"] = edge
        self.scalars.append(request)
    for rsp in responses:
      ctx = rsp["ctx"]
      request = self.pending.get(ctx)
      if request is None or request.get("launch_edge", edge) >= edge:
        _fail(edge, "scalar response without earlier accepted command")
      _match(edge, "scalar response owner", rsp, request, _OWNER)
      if rsp["pc"] != request["pc"] or rsp["write"] != request["write"]:
        _fail(edge, "scalar response PC or direction mismatch")
      if rsp["status"] or rsp["error"]:
        _fail(edge, "unsuccessful scalar response")
      request.setdefault("reply_offer_edge", edge)
      if rsp["ready"]:
        request["reply_edge"] = edge
        del self.pending[ctx]
    for ctx, request in self.pending.items():
      if "launch_edge" not in request and not any(c["ctx"] == ctx for c in commands):
        _fail(edge, "withdrawn scalar command")
      if "reply_offer_edge" in request and not any(r["ctx"] == ctx for r in responses):
        _fail(edge, "withdrawn scalar response")

  def finish(self) -> Record:
    if not self.edge:
      _invalid("empty supply ledger")
    # A G or HG capture ending on Core ready lacks the next P1 data sample whatever else is open.
    if self.read_data is not None:
      _invalid("supply stream ends before the Core read data cycle")
    if self.beat is not None or self.pending:
      _fail(self.edge, "unclosed vector or scalar transaction at end of supply stream")
    blocked = dict.fromkeys(
      ("launch_not_ready", "bank_not_eligible", "bank_not_selected", "bank_other_gate", "reply_not_ready"),
      0,
    )
    for v in self.vectors:
      for name, spans in v["blocked"].items():
        blocked[name] += sum(end - start + 1 for start, end in spans)
    summary = {
      "observed_edges": self.edge,
      "peak_outstanding": int(any(self.busy)),
      "outstanding_edges": sum(self.busy),
      "outstanding_by_ctx": {str(c): self.busy[c] for c in sorted(self.owners)},
      "vector_beats": len(self.vectors),
      "bank_compounds": sum(len(v["compounds"]) for v in self.vectors),
      "bank_conflict_edges": sum(len(v["bank_conflict_edges"]) for v in self.vectors),
      "injected_hold_edges": sum(len(v["hold_edges"]) for v in self.vectors),
      "blocked_edges": blocked,
      "scalar_commands": len(self.scalars),
      "scalar_request_wait_edges": sum(s["launch_edge"] - s["offer_edge"] for s in self.scalars),
      "scalar_response_wait_edges": sum(s["reply_edge"] - s["reply_offer_edge"] for s in self.scalars),
    }
    return {"vectors": self.vectors, "scalars": self.scalars, "summary": summary}
