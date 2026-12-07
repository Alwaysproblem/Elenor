"""C049 RVV native driver: presentation and grading contracts at the function boundary.

These are HOST-SIDE unit checks of the driver's pure helpers (byte/ledger grading and the
opcode-form authority the retire witnesses are counted with). They do not run a Tile; the
oneTile evidence is the sealed `cn cosim` run's report/run_end trio.
"""

from __future__ import annotations

import hashlib

import pytest

from pipeline_validator.cosim import native_rvv, rvv_store_guard as guard
from pipeline_validator.cosim.native_rvv import grade_output
from pipeline_validator.package.instruction_coverage import decode_form


@pytest.mark.parametrize(
  ("expected", "actual", "want_ledger", "got_ledger", "field"),
  [
    (b"\x81\x3f", b"\x80\x3f", 0x01, 0x01, "byte 0"),
    (b"\x80\x3f", b"\x80\x3f", 0x01, 0x00, "RVV IEEE ledger"),
    (b"\x80\x3f", None, 0x01, 0x01, "never materialized"),
    (b"\x80\x3f", b"\x80\x3f", 0x01, None, "missing task-owned RVV ledger"),
  ],
)
def test_corrupt_or_missing_observations_cannot_pass(
  expected: bytes, actual: bytes | None, want_ledger: int, got_ledger: int | None, field: str
) -> None:
  assert any(field in error for error in grade_output(expected, actual, want_ledger, got_ledger))


def test_verified_zero_ledger_is_not_a_missing_snapshot() -> None:
  assert grade_output(b"\x00\x00", b"\x00\x00", 0, 0) == []
  assert grade_output(b"\x00\x00", b"\x00\x00", 0, None) != []


@pytest.mark.parametrize(
  ("word", "form"),
  [
    (0x0203E207, "vle32.v"),  # real C049 disassembly
    (0x02035007, "vle16.v"),
    (0x02035C27, "vse16.v"),
    (0x00035C27, "vse16.v.masked"),  # packing row stores carry v0.t
    (0x02431257, "vfadd.vv"),
    (0x0A031257, "vfsub.vv"),
    (0x92431257, "vfmul.vv"),
    (0x82431257, "vfdiv.vv"),
    (0x1A031257, "vfmax.vv"),
    (0x4A0E9057, "vfncvtbf16.f.f.w"),
    (0x480E9057, "vfncvtbf16.f.f.w.masked"),
  ],
)
def test_witness_forms_come_from_the_production_decoder(word: int, form: str) -> None:
  """The retire-witness authority is the audited instruction-form table, mask-aware."""
  assert decode_form(word) == form


def test_vsetivli_is_only_the_admitted_configurations() -> None:
  assert decode_form(0xCC80F057) == "vsetivli"  # e16,m1 shape
  assert decode_form(0xC000F057) is None  # an unaudited configuration is not covered


def test_store_guard_scope_is_declared_unverified() -> None:
  """A PASS must never be read as covering Frame-store width past the exact Y extent."""
  import inspect

  source = inspect.getsource(native_rvv._run_case)
  assert '"frame_store_width_past_exact_y_extent"' in source
  assert "unverified_guards" in source


# ---------------------------------------------------------------- C049 store-enable guard
import json as _json  # noqa: E402

OWNER = (0, 0)
DTCM_ORIGIN = 65536  # launch_ctl FRAME_CPU_BASE: ONE Frame base for both contexts
RESERVATION = 3072
Y_ABS = DTCM_ORIGIN + 1024  # packing_tail: Y at frame_offset 1024
RANGES = guard.declared_ranges_for("packing", 5, 1024)


def _issue(tmp_path, events, *, header=None, trailer="auto"):
  rows = [header if header is not None else {"schema": "cn_probe_issue/v1", "tile": 0}]
  rows.extend(events)
  if trailer == "auto":
    rows.append({"event": "end", "complete": True, "records": len(rows) + 1})
  elif trailer is not None:
    rows.append(trailer)
  probe = tmp_path / "probe"
  probe.mkdir(parents=True, exist_ok=True)
  (probe / "issue_raw.jsonl").write_text("\n".join(_json.dumps(r) for r in rows) + "\n")
  return probe


def _store(*, op_seq, addr, bits, subop=0, pc=0x80, owner=OWNER, edge=1):
  return {
    "event": "rvv_frame_store",
    "edge": edge,
    "ctx_slot": owner[0],
    "ctx_generation": owner[1],
    "op_seq": op_seq,
    "subop_id": subop,
    "pc": pc,
    "addr": addr,
    "enables": sum(1 << b for b in bits),
    "bank": 3,
  }


def _write(op_seq, byte_set, *, addr=Y_ABS, subop=0, pc=0x80, owner=OWNER, edge=1):
  return guard.StoreWrite(
    owner[0], owner[1], op_seq, subop, pc, addr, frozenset(byte_set), 3, edge
  )


def _verify(writes, ranges=None, owner=OWNER, out_offset=1024, out_extent=20, base=DTCM_ORIGIN):
  return guard.verify_store_enables(
    writes,
    owner=owner,
    out_offset=out_offset,
    out_extent=out_extent,
    declared_ranges=RANGES if ranges is None else ranges,
    frame_base_expected=base,
  )


def test_sidecar_parses_the_real_format(tmp_path) -> None:
  probe = _issue(
    tmp_path,
    [
      _store(op_seq=11, addr=Y_ABS, bits=range(0, 10)),
      _store(op_seq=12, addr=Y_ABS, bits=range(10, 20)),
      {"event": "some_other_event", "edge": 3},
    ],
  )
  path = probe / "issue_raw.jsonl"
  raw = path.read_bytes().replace(b"\n", b"\r\n")
  path.write_bytes(raw)
  stream = guard.parse_sidecar(probe)
  assert stream.sha256 == hashlib.sha256(raw).hexdigest()
  assert stream.path.endswith("issue_raw.jsonl")
  (a, b) = stream.writes
  assert a.addr % 32 == 0 and len(a.enables) == 10
  assert b.enables == frozenset(range(Y_ABS + 10, Y_ABS + 20))
  assert (a.ctx_slot, a.ctx_generation, a.op_seq, a.pc, a.bank) == (0, 0, 11, 0x80, 3)


@pytest.mark.parametrize("ignored_first", [False, True])
def test_sidecar_refuses_swapped_edges_before_filtering(tmp_path, ignored_first) -> None:
  store = _store(op_seq=11, addr=Y_ABS, bits=[0])
  other = {"event": "scalar_load_accepted"}
  first, second = (other, store) if ignored_first else (store, other)
  probe = _issue(tmp_path, [{**first, "edge": 3}, {**second, "edge": 2}])
  with pytest.raises(guard.ProbeSidecarError, match="nondecreasing edge"):
    guard.parse_sidecar(probe)


def test_sidecar_refuses_every_malformed_shape(tmp_path) -> None:
  import pytest as _pytest

  with _pytest.raises(guard.ProbeSidecarError):
    guard.parse_sidecar(tmp_path / "missing")
  cases = {
    "header": (_issue(tmp_path / "a", [], header={"schema": "wrong", "tile": 0}), "header"),
    "tile": (_issue(tmp_path / "b", [], header={"schema": guard.ISSUE_SCHEMA, "tile": 1}), "header"),
    "no trailer": (_issue(tmp_path / "c", [], trailer=None), "trailer"),
    "records": (
      _issue(tmp_path / "d", [], trailer={"event": "end", "complete": True, "records": 99}),
      "incomplete",
    ),
    "not complete": (
      _issue(tmp_path / "e", [], trailer={"event": "end", "complete": False, "records": 2}),
      "incomplete",
    ),
    "bad int": (
      _issue(tmp_path / "f", [{**_store(op_seq=1, addr=Y_ABS, bits=[0]), "addr": "x"}]),
      "integer",
    ),
    "misaligned": (_issue(tmp_path / "g", [_store(op_seq=1, addr=Y_ABS + 1, bits=[0])]), "row base"),
    "zero strobe": (_issue(tmp_path / "h", [_store(op_seq=1, addr=Y_ABS, bits=[])]), "zero bytes"),
  }
  for label, (probe, needle) in cases.items():
    with _pytest.raises(guard.ProbeSidecarError) as caught:
      guard.parse_sidecar(probe)
    assert needle in str(caught.value), (label, str(caught.value))


def test_sidecar_refuses_records_after_the_trailer(tmp_path) -> None:
  import pytest as _pytest

  probe = _issue(tmp_path, [_store(op_seq=1, addr=Y_ABS, bits=[0])])
  with (probe / "issue_raw.jsonl").open("a") as stream:
    stream.write(_json.dumps(_store(op_seq=2, addr=Y_ABS, bits=[1])) + "\n")
  with _pytest.raises(guard.ProbeSidecarError):
    guard.parse_sidecar(probe)


def test_guard_accepts_exact_packing_tail_stores() -> None:
  writes = (
    _write(11, range(Y_ABS, Y_ABS + 10)),
    _write(12, range(Y_ABS + 10, Y_ABS + 20)),
  )
  errors, base = _verify(writes)
  assert errors == [], errors
  assert base == DTCM_ORIGIN


def test_guard_groups_beats_of_one_native_store() -> None:
  parts = (
    _write(11, range(Y_ABS, Y_ABS + 4)),
    _write(11, range(Y_ABS + 4, Y_ABS + 10)),
    _write(12, range(Y_ABS + 10, Y_ABS + 20)),
  )
  errors, _ = _verify(parts)
  assert errors == [], errors


def test_guard_refuses_a_byte_strobed_twice_by_one_store() -> None:
  parts = (
    _write(11, range(Y_ABS, Y_ABS + 6)),
    _write(11, range(Y_ABS + 4, Y_ABS + 10)),  # bytes 4..6 strobed twice
    _write(12, range(Y_ABS + 10, Y_ABS + 20)),
  )
  errors, _ = _verify(parts)
  assert any("more than once" in e for e in errors), errors


def test_guard_refuses_a_foreign_owner_store_even_beside_correct_writes() -> None:
  writes = (
    _write(11, range(Y_ABS, Y_ABS + 10)),
    _write(12, range(Y_ABS + 10, Y_ABS + 20)),
    _write(13, range(Y_ABS, Y_ABS + 10), owner=(1, 7)),
  )
  errors, _ = _verify(writes)
  assert any("non-admitted owner" in e for e in errors), errors


def test_packing_tail_row0_store_mask_defect_is_caught() -> None:
  writes = (
    _write(11, range(Y_ABS, Y_ABS + 16)),  # 16 B instead of 10 B: row 1's live bytes
    _write(12, range(Y_ABS + 10, Y_ABS + 20)),
  )
  errors, _ = _verify(writes)
  assert any("violates its own mask" in e for e in errors), errors
  assert any("more than one store" in e for e in errors), errors


def test_packing_tail_row1_overflow_past_y_is_caught() -> None:
  writes = (
    _write(11, range(Y_ABS, Y_ABS + 10)),
    _write(12, range(Y_ABS + 10, Y_ABS + 26)),
  )
  errors, _ = _verify(writes)
  assert any("violates its own mask" in e for e in errors), errors
  assert any("outside the Y extent" in e for e in errors), errors


def test_guard_refuses_swapped_stores_that_cover_the_same_union() -> None:
  """Expected ranges follow store identity (op_seq), never sorted write addresses."""
  writes = (
    _write(11, range(Y_ABS + 10, Y_ABS + 20)),
    _write(12, range(Y_ABS, Y_ABS + 10)),
  )
  errors, _ = _verify(writes)
  assert any("violates its own mask" in e for e in errors), errors


def test_guard_refuses_the_peer_region_as_a_frame_base() -> None:
  """A store set laid out at the PEER context's Frame (peer Y = peer base + out_offset).

  Starting at peer Y makes the derived base the peer base itself, so this fixture exercises the
  single-base rule rather than any address arithmetic: a guard that accepted origin+reservation
  as a second base would pass it.
  """
  peer_base = DTCM_ORIGIN + RESERVATION
  peer_y = peer_base + 1024
  writes = (
    _write(11, range(peer_y, peer_y + 10)),
    _write(12, range(peer_y + 10, peer_y + 20)),
  )
  errors, base = _verify(writes)
  assert base == peer_base
  assert any("is not the Frame base" in e for e in errors), errors


def test_guard_refuses_foreign_owner_only_and_wrong_count() -> None:
  foreign = (_write(11, range(Y_ABS, Y_ABS + 20), owner=(1, 7)),)
  errors, base = _verify(foreign)
  assert errors and base is None
  one = (_write(11, range(Y_ABS, Y_ABS + 10)),)
  errors, _ = _verify(one)
  assert any("expected 2" in e for e in errors), errors


def test_declared_ranges_are_relative_frame_offsets_in_program_order() -> None:
  assert guard.declared_ranges_for("packing", 5, 1024) == [(1024, 10), (1034, 10)]
  assert guard.declared_ranges_for("rope", 8, 2048) == [(2048, 16), (2064, 16)]
  assert guard.declared_ranges_for("rope", 5, 2048) == [(2048, 16), (2064, 4)]
  assert guard.declared_ranges_for("reduce_sum", 5, 1024) == [(1024, 2)]
  assert guard.declared_ranges_for("add", 5, 2048) == [(2048, 10)]
  assert guard.declared_ranges_for("softmax", 16, 1024) == [(1024, 16), (1040, 16)]
  assert guard.declared_ranges_for("softmax_online", 13, 1024) == [(1024, 16), (1040, 10)]
  assert guard.declared_ranges_for("norm", 13, 2048) == [(2048, 16), (2064, 10)]
