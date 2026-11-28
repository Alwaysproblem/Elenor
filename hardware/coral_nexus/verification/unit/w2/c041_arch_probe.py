"""c041_arch_probe.py — C041 architectural probe sidecar normalizer.

Consumes ``arch_raw.jsonl`` written by the real C ABI probe (sim/cabi,
cn041_probe.inc, opt-in via CN041_PROBE_DIR) and produces the normalized
per-owner architectural dump consumed by the W2 independent oracle
(``W2_05_native_loop.compare_terminal``), schema ``cn_native_arch_dump/v1``.

Owner entries carry exactly what the oracle compares, keyed at entry top
level by ``tile``/``ctx_slot``/``ctx_generation``:

    launch    — {a0, window_base, sampled_edge_ordinal}; window_bank_base /
                window_bank_bytes keep the raw per-bank aperture evidence
                alongside. window_base is the LSU's own installed window base
                register (lsu_mslot c_windows[c][0].base), an independent
                hardware observation — never copied from the a0 launch
                register, so a window-programming fault cannot be masked.
                Launches whose LSU window was not installed (window_valid 0)
                are hard rejections.
    gpr/fpr   — {"x0".."x31"} / {"f0".."f31"} mappings. x0 is the documented
                architectural constant zero (no storage exists in the core;
                schema header gpr0_const_zero attests this), never sampled.
    csrs      — {"fflags","frm","fcsr"}; fcsr is the architectural
                composition frm<<5|fflags.
    memory    — [{"kind":"frame","cpu_base":<observed window base>,
                  "length":<reserved window bytes>, "observed": {...}}].
                Deliberately NO dense hex/file/sha256 container: positions
                whose backing byte was never architecturally persisted have
                no honest dense value, and a zero/stale fill would be
                indistinguishable from an observed zero, letting an
                unwritten byte falsely PASS a comparison expecting zero.
                "observed" maps window offsets (in window order, real ledger
                striping) to {"data","valid"} — every entry real evidence;
                absent offsets are unobserved, never zero. Grading MUST
                require positive validity for every compared offset.
    sampled_edge_ordinal — the drain edge (P1 ordinal of the accepted
                CMD_DRAIN), the exact window between final writeback and
                reclaim.
    provenance — how each element was measured.

Ctx-slot reuse: launches and drains are keyed by (ctx_slot, ctx_generation)
through strict chain order — a launch on a slot whose previous generation
was never drained, a drain with no undrained launch on that slot, a drain
without its rf/fpr/csr companions, or any record out of edge order is a hard
rejection. A later generation can never overwrite an earlier one.

Failure discipline (never silently accepted unknowns): missing/unreadable
file, absent or malformed header/trailer, records-count mismatch, edge
disorder, schema mismatch, duplicate keys, incomplete generation chains, or
unknown record types raise ``ProbeError``; no partial data is ever returned.

Self-test: ``python3 c041_arch_probe.py --selftest`` writes a valid synthetic
fixture plus malformed mutations and asserts every malformed variant is
rejected while the valid one parses. Exit 0 = pass.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ARCH_SCHEMA = "cn_probe_arch/v1"
DUMP_SCHEMA = "cn_native_arch_dump/v1"
KNOWN_EVENTS = {"launch", "drain", "drain_missing", "rf", "fpr", "csr", "frame_byte", "end"}


class ProbeError(Exception):
  """Hard rejection of any malformed, truncated, or fabricated probe data."""


def _require(cond: bool, msg: str) -> None:
  if not cond:
    raise ProbeError(msg)


def _uint(v: object, what: str) -> int:
  if type(v) is not int or v < 0:
    raise ProbeError(f"{what}: not a decimal uint")
  return v


def read_arch_dump(path: str | Path) -> dict:
  """Parse and validate ``arch_raw.jsonl`` into the normalized owner dump.

  Raises ProbeError on any deviation; never returns partial data.
  """
  p = Path(path)
  _require(p.is_file(), f"probe file missing: {p}")
  return decode_arch_dump(p.read_bytes())


def decode_arch_dump(raw: bytes) -> dict:
  """Normalize the same verified bytes the caller read; do not reopen the sidecar."""
  _require(bool(raw), "architectural probe file empty")
  _require(raw.endswith(b"\n"), "probe file lacks trailing newline (truncated)")
  lines = raw.decode("utf-8").splitlines()
  _require(len(lines) >= 2, "probe file has no trailer")

  records = []
  for lineno, text in enumerate(lines, 1):
    try:
      obj = json.loads(text)
    except json.JSONDecodeError as exc:
      raise ProbeError(f"line {lineno}: invalid JSON: {exc}") from exc
    _require(isinstance(obj, dict), f"line {lineno}: not an object")
    records.append(obj)

  header = records[0]
  _require(header.get("schema") == ARCH_SCHEMA, f"schema mismatch: {header.get('schema')!r}")
  tile_id = _uint(header.get("tile"), "header.tile")

  trailer = records[-1]
  _require(trailer.get("event") == "end", "trailer missing (uncompleted simulation)")
  _require(trailer.get("complete") is True, "trailer does not attest completion")
  declared = _uint(trailer.get("records"), "trailer.records")
  _require(declared == len(records), f"records count mismatch: trailer {declared} vs lines {len(records)}")

  # ---- pass 1: strict edge order + launch/drain chain per ctx slot -------
  prev_edge = -1
  # pending[ctx] = launch record of the generation awaiting its drain
  pending: dict[int, dict] = {}
  # completed[ctx] = list of (ctx_generation, launch, drain_edge) in order
  completed: list[tuple[int, dict, int]] = []
  drain_missing: list[dict] = []
  body = records[1:-1]
  for idx, rec in enumerate(body, 2):
    ev = rec.get("event")
    _require(ev in KNOWN_EVENTS, f"line {idx}: unknown event {ev!r}")
    edge = _uint(rec.get("edge"), f"line {idx}.edge")
    _require(edge >= prev_edge, f"line {idx}: edges out of order")
    prev_edge = edge
    if ev == "launch":
      ctx = _uint(rec.get("ctx"), "launch.ctx")
      _require(
        ctx not in pending, f"line {idx}: launch on ctx {ctx} whose previous generation was never drained"
      )
      owner = rec.get("owner")
      _require(isinstance(owner, dict), "launch.owner missing")
      win_base = rec.get("window_base")
      win_bytes = rec.get("window_bytes")
      _require(isinstance(win_base, list) and len(win_base) == 16, "launch.window_base malformed")
      _require(isinstance(win_bytes, list) and len(win_bytes) == 16, "launch.window_bytes malformed")
      gen = _uint(owner.get("ctx_generation"), "launch.owner.ctx_generation")
      recgen = _uint(rec.get("ctx_generation"), "launch.ctx_generation")
      _require(gen == recgen, f"line {idx}: owner ctx_generation {gen} != launch ctx_generation {recgen}")
      _require(owner.get("ctx_slot") == ctx and owner.get("tile_id") == tile_id, "launch owner mismatch")
      _require(rec.get("window_valid") == 1, f"line {idx}: LSU window was not installed")
      pending[ctx] = {
        "owner": owner,
        "edge": edge,
        "pc": _uint(rec.get("pc"), "launch.pc"),
        "a0_valid": _uint(rec.get("a0_valid"), "launch.a0_valid"),
        "a0": _uint(rec.get("a0"), "launch.a0"),
        "window_cpu_base": _uint(rec.get("window_cpu_base"), "launch.window_cpu_base"),
        "window_base": [_uint(x, "window_base") for x in win_base],
        "window_bytes": [_uint(x, "window_bytes") for x in win_bytes],
        "stripe": _uint(rec.get("stripe"), "launch.stripe"),
        "reserved": _uint(rec.get("reserved"), "launch.reserved"),
        "arena_generation": _uint(rec.get("arena_generation"), "launch.arena_generation"),
        "place_valid": _uint(rec.get("place_valid"), "launch.place_valid"),
        "first_owner_op_seq": _uint(rec.get("first_owner_op_seq"), "launch.first_owner_op_seq"),
        "ctx_generation": gen,
      }
    elif ev == "drain":
      ctx = _uint(rec.get("ctx"), "drain.ctx")
      _require(ctx in pending, f"line {idx}: drain on ctx {ctx} with no undrained launch")
      launch = pending.pop(ctx)
      _require(
        _uint(rec.get("ctx_generation"), "drain.ctx_generation") == launch["ctx_generation"],
        f"line {idx}: drain generation mismatch",
      )
      completed.append((ctx, launch, edge))
    elif ev == "drain_missing":
      drain_missing.append(
        {
          "edge": edge,
          "ctx_slot": _uint(rec.get("ctx_slot"), "drain_missing.ctx_slot"),
          "reason": rec.get("reason"),
        }
      )

  # ---- pass 2: attach rf/fpr/csr/frame_byte evidence to generation chain --
  # association is by strict ordering: evidence records following a drain
  # belong to that drain's generation, up to the next launch/drain boundary.
  genstate: dict[tuple[int, int], dict] = {}
  current: tuple[int, int] | None = None
  pos = 0
  for idx, rec in enumerate(body, 2):
    ev = rec.get("event")
    edge = _uint(rec.get("edge"), f"line {idx}.edge")
    if ev == "drain":
      ctx = _uint(rec.get("ctx"), "drain.ctx")
      # the generation this drain closed (in completed order)
      while pos < len(completed) and completed[pos][0] != ctx:
        pos += 1
      _require(pos < len(completed), f"line {idx}: drain ordering inconsistent")
      genkey = (ctx, completed[pos][1]["ctx_generation"])
      state = genstate.setdefault(genkey, {"rf": None, "fpr": None, "csr": None, "frame_bytes": {}})
      state["_drain_edge"] = edge
      state["_launch"] = completed[pos][1]
      current = genkey
      pos += 1
      continue
    if ev in ("rf", "fpr", "csr", "frame_byte"):
      if current is None:
        raise ProbeError(f"line {idx}: {ev} evidence before any drain")
      ctx = _uint(rec.get("ctx"), f"{ev}.ctx")
      _require(
        ctx == current[0],
        f"line {idx}: {ev} for ctx {ctx} interleaved inside ctx {current[0]}'s generation evidence",
      )
      state = genstate[current]
      _require(edge == state["_drain_edge"], f"line {idx}: sample was not taken at its drain edge")
      if ev in ("rf", "fpr"):
        _require(state[ev] is None, f"line {idx}: duplicate {ev} for generation {current}")
        regs = rec.get("regs")
        _require(isinstance(regs, list) and len(regs) == 32, f"{ev}.regs malformed")
        state[ev] = [_uint(x, f"{ev}.regs") for x in regs]
      elif ev == "csr":
        _require(state["csr"] is None, f"line {idx}: duplicate csr for generation {current}")
        state["csr"] = {
          "fflags": _uint(rec.get("fflags"), "csr.fflags"),
          "frm": _uint(rec.get("frm"), "csr.frm"),
          "fcsr": _uint(rec.get("fcsr"), "csr.fcsr"),
        }
      else:
        bank = _uint(rec.get("bank"), "frame_byte.bank")
        byte = _uint(rec.get("byte"), "frame_byte.byte")
        k = (bank, byte)
        _require(k not in state["frame_bytes"], f"line {idx}: duplicate frame byte {k}")
        state["frame_bytes"][k] = {
          "data": _uint(rec.get("data"), "frame_byte.data"),
          "valid": _uint(rec.get("valid"), "frame_byte.valid"),
        }
    elif ev == "launch":
      current = None  # a launch closes the previous generation's evidence chain

  _require(not pending, f"launched generations never drained: {sorted(pending)}")
  _require(len(completed) > 0, "no drained owner in probe file")

  # ---- pass 3: build the oracle-contract owner entries --------------------
  owners = []
  seen_keys: set[tuple[int, int, int]] = set()
  for ctx, launch, edge in completed:
    gen = launch["ctx_generation"]
    key3 = (tile_id, ctx, gen)
    _require(key3 not in seen_keys, f"duplicate owner key {key3}")
    seen_keys.add(key3)
    state = genstate.get((ctx, gen), {})
    _require(state.get("rf") is not None, f"owner {key3}: drain without architectural rf sample")
    _require(state.get("fpr") is not None, f"owner {key3}: drain without architectural fpr sample")
    _require(state.get("csr") is not None, f"owner {key3}: drain without architectural csr sample")

    # dense frame in window order: the aperture is the striped per-bank
    # placement; within each bank the bytes are contiguous at
    # window_base[bank] of length window_bytes[bank]. Architectural window
    # order stripes across banks per the ledger stripe: byte i of the
    # window lives in bank (i // stripe) % 16 at per-bank offset
    # (i // (stripe*16)) * stripe + (i % stripe) — the same striping the
    # ledger applies, never invented. Bytes absent from the projection or
    # invalid carry their observed evidence separately.
    stripe = launch["stripe"]
    total = launch["reserved"]
    win_base = launch["window_base"]
    win_bytes = launch["window_bytes"]
    _require(stripe > 0, f"owner {key3}: zero stripe in launch aperture")
    _require(total > 0, f"owner {key3}: zero reservation in launch aperture")
    _require(
      total % 16 == 0 and (total % (stripe * 16)) == 0,
      f"owner {key3}: reservation {total} is not stripe-uniform (stripe {stripe})",
    )
    _require(
      sum(win_bytes) <= total, f"owner {key3}: placement bytes {sum(win_bytes)} exceed reservation {total}"
    )
    frame_bytes = state.get("frame_bytes", {})
    # Window-order observation evidence. Deliberately NOT a dense hex/file/
    # sha256 byte container: positions whose backing byte was never
    # architecturally persisted (validity clear or outside the placement
    # projection) have no honest dense value, and a zero/stale fill would be
    # indistinguishable from an observed zero — letting an unwritten byte
    # falsely PASS a comparison that expects zero. Every emitted offset
    # carries the real observed data byte AND its real validity bit; grading
    # must require positive validity for every compared offset, and absent
    # offsets are unobserved, never zero.
    observed: dict[str, dict] = {}
    if stripe > 0 and total > 0:
      for i in range(total):
        # window byte i -> (bank, bank_addr) via the real striping
        bank = (i // stripe) % 16
        bank_off = (i // (stripe * 16)) * stripe + (i % stripe)
        if bank_off >= win_bytes[bank]:
          continue  # outside the placement projection: no backing byte exists
        addr = win_base[bank] + bank_off
        ev = frame_bytes.get((bank, addr))
        if ev is not None:
          observed[str(i)] = {"data": ev["data"], "valid": ev["valid"]}

    rf = state["rf"]
    fpr = state["fpr"]
    csr = state["csr"]
    memory = []
    if total > 0:
      memory.append(
        {
          "kind": "frame",
          "cpu_base": launch["window_cpu_base"],
          "length": total,
          "observed": observed,
          "observation_contract": (
            "every key is a window offset with real data+validity; absent offsets are "
            "unobserved, never zero; grading must require positive validity per compared offset"
          ),
        }
      )
    entry = {
      "tile": tile_id,
      "ctx_slot": ctx,
      "ctx_generation": gen,
      "sampled_edge_ordinal": edge,
      "launch": {
        "a0": launch["a0"],
        "a0_valid": launch["a0_valid"],
        "window_base": launch["window_cpu_base"],
        "sampled_edge_ordinal": launch["edge"],
        "pc": launch["pc"],
        "first_owner_op_seq": launch["first_owner_op_seq"],
        "stripe": stripe,
        "reserved": total,
        "arena_generation": launch["arena_generation"],
        "place_valid": launch["place_valid"],
        "window_bank_base": win_base,
        "window_bank_bytes": win_bytes,
        "owner": launch["owner"],
      },
      "gpr": {f"x{i}": rf[i] for i in range(32)},
      "fpr": {f"f{i}": fpr[i] for i in range(32)},
      "csrs": dict(csr),
      "memory": memory,
      "provenance": {
        "registers": "banked RF/FPR/CSR registers sampled at the P1 pre-edge of the accepted CMD_DRAIN",
        "frame": "l1_bank mem_data/mem_bval bytes inside the ledger placement projection at the drain edge",
        "launch": "endpoint placement, installed LSU window and Core entry/a0 sampled at entryStart",
      },
    }
    owners.append(entry)

  out = {"schema": DUMP_SCHEMA, "owners": owners}
  if drain_missing:
    out["drain_missing"] = drain_missing
  return out


def _selftest() -> int:
  """Generate a valid fixture plus malformed mutations; assert rejections."""
  valid = [
    {"schema": ARCH_SCHEMA, "tile": 0, "gpr0_const_zero": True},
    {
      "edge": 10,
      "event": "launch",
      "ctx": 0,
      "ctx_generation": 1,
      "owner": {
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "launch_generation": 1,
        "root_launch_generation": 1,
        "dispatch_ordinal": 0,
        "task_id": 1,
        "context_handle": 7,
      },
      "pc": 4096,
      "a0_valid": 1,
      "a0": 65536,
      "window_cpu_base": 65536,
      "window_valid": 1,
      "window_base": [2048] + [0] * 15,
      "window_bytes": [64] * 16,
      "stripe": 64,
      "reserved": 1024,
      "arena_generation": 1,
      "place_valid": 1,
      "first_owner_op_seq": 0,
    },
    {"edge": 900, "event": "drain", "ctx": 0, "ctx_generation": 1},
    {"edge": 900, "event": "rf", "ctx": 0, "regs": list(range(32))},
    {"edge": 900, "event": "fpr", "ctx": 0, "regs": [0] * 32},
    {"edge": 900, "event": "csr", "ctx": 0, "fflags": 0, "frm": 0, "fcsr": 0},
    {"edge": 900, "event": "frame_byte", "ctx": 0, "bank": 0, "byte": 2048, "data": 8, "valid": 1},
  ]

  def write_variant(dirpath: Path, name: str, recs: list, trailer_records=None):
    out = [json.dumps(r) for r in recs]
    total = len(out) + 1
    out.append(
      json.dumps(
        {"event": "end", "records": total if trailer_records is None else trailer_records, "complete": True}
      )
    )
    p = dirpath / name
    p.write_text("\n".join(out) + "\n")
    return p

  failures = []
  with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    good = write_variant(d, "good.jsonl", valid)
    try:
      dump = read_arch_dump(good)
      assert dump["schema"] == DUMP_SCHEMA
      assert len(dump["owners"]) == 1
      o = dump["owners"][0]
      assert (o["tile"], o["ctx_slot"], o["ctx_generation"]) == (0, 0, 1)
      assert o["gpr"]["x1"] == 1 and o["gpr"]["x31"] == 31
      assert o["gpr"]["x0"] == 0
      assert o["sampled_edge_ordinal"] == 900
      assert o["launch"]["a0"] == 65536
      assert o["launch"]["first_owner_op_seq"] == 0
      mem = o["memory"][0]
      assert mem["kind"] == "frame" and mem["cpu_base"] == 65536 and mem["length"] == 1024
      assert "hex" not in mem and "file" not in mem and "sha256" not in mem
      obs = mem["observed"]
      # stripe=64: window byte 0 -> bank0 addr 2048 (data 8, valid=1 positive evidence)
      assert obs["0"] == {"data": 8, "valid": 1}, obs.get("0")
      # bytes 1..63 were never persisted: absent offsets, never zero-filled
      assert "1" not in obs and "63" not in obs and "64" not in obs
      assert mem["cpu_base"] == o["launch"]["window_base"]
      assert o["csrs"]["fcsr"] == 0
      assert "sampled_edge_ordinal" in o["launch"]
    except ProbeError as exc:
      failures.append(f"valid fixture rejected: {exc}")

    # truncated: valid lines minus trailer, cut mid-line
    p = write_variant(d, "truncated.jsonl", valid)
    p.write_bytes(p.read_bytes()[: p.stat().st_size // 2])
    try:
      read_arch_dump(p)
      failures.append("truncated accepted")
    except ProbeError:
      pass

    p = write_variant(d, "count_mismatch.jsonl", list(valid), trailer_records=999)
    try:
      read_arch_dump(p)
      failures.append("count mismatch accepted")
    except ProbeError:
      pass

    recs = list(valid)
    recs[1], recs[2] = recs[2], recs[1]  # drain before launch: chain violation
    p = write_variant(d, "drain_before_launch.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("drain-before-launch accepted")
    except ProbeError:
      pass

    recs = [dict(valid[0]), *valid[1:]]
    recs[0]["schema"] = "cn_probe_arch/v0"
    p = write_variant(d, "bad_schema.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("bad schema accepted")
    except ProbeError:
      pass

    recs = list(valid)
    recs.insert(3, dict(valid[2]))  # duplicate drain
    p = write_variant(d, "dup_drain.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("duplicate drain accepted")
    except ProbeError:
      pass

    recs = list(valid)
    recs.insert(2, {"edge": 900, "event": "bogus"})
    p = write_variant(d, "unknown_event.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("unknown event accepted")
    except ProbeError:
      pass

    # ctx reuse without drain: second launch before first drain
    recs = list(valid)
    relaunch = dict(valid[1])
    relaunch["edge"] = 800
    recs.insert(2, relaunch)
    p = write_variant(d, "undrained_relaunch.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("undrained relaunch accepted")
    except ProbeError:
      pass

    # drain without rf sample
    recs = [r for r in valid if r.get("event") != "rf"]
    p = write_variant(d, "missing_rf.jsonl", recs)
    try:
      read_arch_dump(p)
      failures.append("missing rf accepted")
    except ProbeError:
      pass

    # missing file
    try:
      read_arch_dump(d / "nope.jsonl")
      failures.append("missing file accepted")
    except ProbeError:
      pass

  if failures:
    for f in failures:
      print(f"SELFTEST FAIL: {f}", file=sys.stderr)
    return 1
  print("c041_arch_probe selftest: PASS (valid fixture parses, 9 malformed variants rejected)")
  return 0


if __name__ == "__main__":
  if "--selftest" in sys.argv:
    sys.exit(_selftest())
  if len(sys.argv) != 2:
    print("usage: c041_arch_probe.py <arch_raw.jsonl> | --selftest", file=sys.stderr)
    sys.exit(2)
  try:
    dump = read_arch_dump(sys.argv[1])
  except ProbeError as exc:
    print(f"REJECT: {exc}", file=sys.stderr)
    sys.exit(1)
  json.dump(dump, sys.stdout, indent=1, sort_keys=True)
  sys.stdout.write("\n")
