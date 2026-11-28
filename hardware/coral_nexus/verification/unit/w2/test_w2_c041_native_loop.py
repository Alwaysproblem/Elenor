"""C041 / W2-05: comparison-focused tests for W2_05_native_loop.py.

The comparator, the expected-record builder and the launch-spec / attestation gates are driven with
structurally exact inputs. The RTL words are the 36 real native retirement records of the C040e
oneTile smoke (out/coral_nexus/C040e/followup-gRxAVT/smoke/retirements.jsonl). The oracle-shaped
stream is a driver-schema fixture of the C038 golden case (inputs 1..8, x+7, fmul.s underflow
UF|NX, fflags clear): a comparator input, not oracle evidence. Real agreement between the DUT and
the pinned Spike reference is proven only by running the CLI against an actual C1/C2 capture.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.unit.w2 import W2_05_native_loop as nl

scr = nl.scr

GUEST_VA = 0x00010000  # the pinned upstream DTCM origin: the C041 Frame window guest VA
PACKAGE_HASH = "a" * 64
IMAGE_SHA256 = "b" * 64
GOLDEN_INPUT = b"".join(value.to_bytes(4, "little") for value in range(1, 9))
GOLDEN_OUTPUT = b"".join(value.to_bytes(4, "little") for value in range(8, 16))
ISA, HELPER = "spike_isa_ref", "nexus_extend"
MISSING = object()
CSRS = ["fflags", "frm", "fcsr"]
REQUIRED_MEMORY = {"l2_output": ["l2", "hbm"], "l2_input": ["l2"]}

# (edge_ordinal, lane, {word index: non-zero value}) of the 36 C040e smoke records, op_seq 0..35.
RTL_SMOKE = (
  (716, 0, {5: 2097172595, 6: 127}),
  (717, 0, {2: 1, 4: 4, 5: 2098221171, 6: 127}),
  (747, 0, {2: 2, 4: 8, 5: 336515, 6: 5, 7: 1}),
  (748, 0, {2: 3, 4: 12, 5: 7504531, 6: 5, 7: 8}),
  (758, 0, {2: 4, 4: 16, 5: 1079320611, 6: 126}),
  (767, 0, {2: 5, 4: 20, 5: 4530819, 6: 5, 7: 2}),
  (768, 0, {2: 6, 4: 24, 5: 7504531, 6: 5, 7: 9}),
  (778, 0, {2: 7, 4: 28, 5: 1079321123, 6: 126}),
  (787, 0, {2: 8, 4: 32, 5: 8725123, 6: 5, 7: 3}),
  (788, 0, {2: 9, 4: 36, 5: 7504531, 6: 5, 7: 10}),
  (798, 0, {2: 10, 4: 40, 5: 1079321635, 6: 126}),
  (807, 0, {2: 11, 4: 44, 5: 12919427, 6: 5, 7: 4}),
  (808, 0, {2: 12, 4: 48, 5: 7504531, 6: 5, 7: 11}),
  (818, 0, {2: 13, 4: 52, 5: 1079322147, 6: 126}),
  (827, 0, {2: 14, 4: 56, 5: 17113731, 6: 5, 7: 5}),
  (828, 0, {2: 15, 4: 60, 5: 7504531, 6: 5, 7: 12}),
  (838, 0, {2: 16, 4: 64, 5: 1079322659, 6: 126}),
  (847, 0, {2: 17, 4: 68, 5: 21308035, 6: 5, 7: 6}),
  (848, 0, {2: 18, 4: 72, 5: 7504531, 6: 5, 7: 13}),
  (858, 0, {2: 19, 4: 76, 5: 1079323171, 6: 126}),
  (867, 0, {2: 20, 4: 80, 5: 25502339, 6: 5, 7: 7}),
  (868, 0, {2: 21, 4: 84, 5: 7504531, 6: 5, 7: 14}),
  (878, 0, {2: 22, 4: 88, 5: 1079323683, 6: 126}),
  (887, 0, {2: 23, 4: 92, 5: 29696643, 6: 5, 7: 8}),
  (888, 0, {2: 24, 4: 96, 5: 7504531, 6: 5, 7: 15}),
  (898, 0, {2: 25, 4: 100, 5: 1079324195, 6: 126}),
  (898, 1, {2: 26, 4: 104, 5: 8389303, 6: 5, 7: 8388608}),
  (898, 2, {2: 27, 4: 108, 5: 4026695763, 6: 32, 7: 8388608}),
  (898, 3, {2: 28, 4: 112, 5: 268435667, 6: 33, 9: 1, 10: 3}),
  (900, 0, {2: 29, 4: 116, 5: 1057651, 6: 6, 7: 3}),
  (901, 0, {2: 30, 4: 120, 5: 1052787, 6: 127, 9: 1, 12: 1}),
  (902, 0, {2: 31, 4: 124, 5: 2097205363, 6: 127}),
  (903, 0, {2: 32, 4: 128, 5: 2098253939, 6: 127}),
  (927, 0, {2: 33, 4: 132, 5: 2099269747, 6: 127}),
  (932, 0, {2: 34, 4: 136, 5: 2099302515, 6: 127}),
  (933, 0, {2: 35, 4: 140, 5: 2100318323, 6: 127}),
)


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _line(edge: int, lane: int, nonzero: dict[int, int], ctx_slot: int = 0) -> dict[str, Any]:
  words = [0] * 16
  for index, value in nonzero.items():
    words[index] = value
  words[0] = ctx_slot
  return {"edge_ordinal": edge, "lane": lane, "tile": 0, "words": words}


def _text(lines: list[dict[str, Any]]) -> str:
  return "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines)


def _lines(text: str | None = None) -> list[dict[str, Any]]:
  return [json.loads(line) for line in (RTL_TEXT if text is None else text).splitlines()]


RTL_TEXT = _text([_line(edge, lane, nonzero) for edge, lane, nonzero in RTL_SMOKE])


def _pack(bank: list[int]) -> str:
  return "0x" + "".join(f"{value:08x}" for value in reversed(bank))


def _trace(
  guest_va: int = GUEST_VA,
  *,
  ctx_slot: int = 0,
  ctx_generation: int = 0,
  l2_in: int = 0x100000,
  l2_out: int = 0x200000,
) -> dict[str, Any]:
  """A driver-schema oracle trace of the C038 golden case at the given Frame guest VA."""
  x, f = [0] * 32, [0] * 32
  x[nl.LAUNCH_REGISTER] = guest_va
  stream: list[dict[str, Any]] = []
  flags: list[int] = []
  arch = 0

  def emit(
    pc: int,
    insn: int,
    *,
    reg: int | None = None,
    value: int = 0,
    fpr: bool = False,
    delta: int = 0,
    trap: int = 0,
    clear: bool = False,
    source: str = ISA,
  ) -> None:
    nonlocal arch
    x_wb = f_wb = 0
    x_rd = f_rd = None
    x_val = f_val = 0
    if reg is not None and not trap:
      if fpr:
        f[reg], f_wb, f_rd, f_val = value, 1 << reg, reg, value
      else:
        x[reg], x_wb, x_rd, x_val = value, 1 << reg, reg, value
    if clear:
      arch = 0
    arch |= delta
    stream.append(
      {
        "ctx_slot": ctx_slot,
        "ctx_generation": ctx_generation,
        "owner_op_seq": len(stream),
        "rob_tag": len(stream) & 0xF,
        "flags_delta": delta,
        "valid": 1,
        "order": len(stream),
        "insn": insn,
        "trap": trap,
        "mcause": 0,
        "pc_rdata": pc,
        "next_pc": pc + 4,
        "x_wb": x_wb,
        "x_rd": x_rd,
        "x_rd_val": x_val,
        "x_wdata": _pack(x),
        "f_wb": f_wb,
        "f_rd": f_rd,
        "f_rd_val": f_val,
        "f_wdata": _pack(f),
        "source": source,
      }
    )
    flags.append(arch)

  emit(0x00, 0x7D005073, source=HELPER)  # mfe_submit 0
  emit(0x04, 0x7D105073, source=HELPER)  # wait 0
  for k in range(8):
    emit(0x08 + 12 * k, 0x00052283 | (4 * k << 20), reg=5, value=k + 1)  # lw t0, 4k(a0)
    emit(0x0C + 12 * k, 0x00728293, reg=5, value=k + 8)  # addi t0, t0, 7
    emit(0x10 + 12 * k, 0x40552023 | (4 * k << 7))  # sw t0, 0x400+4k(a0)
  emit(0x68, 0x008002B7, reg=5, value=0x00800000)  # lui t0, 0x800
  emit(0x6C, 0xF0028053, reg=0, value=0x00800000, fpr=True)  # fmv.w.x ft0, t0
  emit(0x70, 0x100000D3, reg=1, value=0, fpr=True, delta=3)  # fmul.s ft1: UF|NX
  emit(0x74, 0x00102373, reg=6, value=3)  # csrr t1, fflags
  emit(0x78, 0x00101073, clear=True)  # csrrw x0, fflags, x0
  for pc, insn in (
    (0x7C, 0x7D00D073),
    (0x80, 0x7D10D073),
    (0x84, 0x7D205073),
    (0x88, 0x7D20D073),
    (0x8C, 0x7D305073),
  ):
    emit(pc, insn, source=HELPER)
  frame = bytearray([0xCD]) * 2048  # the driver's own Frame fill: never a DUT expectation
  frame[0:32] = GOLDEN_INPUT
  frame[1024:1056] = GOLDEN_OUTPUT
  return {
    "halted": False,
    "steps_executed": 36,
    "final_pc": 0x90,
    "final_gpr": {f"x{i}": x[i] for i in range(32)},
    "final_fpr": {f"f{i}": f[i] for i in range(32)},
    "initial_csr": {"fflags": 0, "frm": 0, "fcsr": 0, "vxsat": 0},
    "arch_fflags_stream": flags,
    "final_csr": {"fflags": 0, "frm": 0, "fcsr": 0, "vxsat": 0, "mstatus": 0, "mtvec": 0},
    "memory_bytes": {
      f"0x{guest_va:08x}:2048": frame.hex(),
      f"0x{l2_out:08x}:32": GOLDEN_OUTPUT.hex(),
      f"0x{l2_in:08x}:32": GOLDEN_INPUT.hex(),
    },
    "retire_stream": stream,
    "helper_trace": [],
    "nexus_csr_values": {},
    "task_exit": {"clean": True, "checked": True},
    "scalar_helpers": None,
  }


def _case(
  guest_va: int = GUEST_VA, *, text_base: int = 0, l2_in: int = 0x100000, l2_out: int = 0x200000
) -> Any:
  """A `scalar_ctl_run.ScalarCase` carrying the fields the reference builder consumes."""
  return scr.ScalarCase(
    slot="A",
    elf_path=Path("image.elf"),
    entry_pc=text_base,
    package={
      "package_hash": PACKAGE_HASH,
      "image": {
        "bytes_sha256": IMAGE_SHA256,
        "entry": text_base,
        "link_layout": {"text_base": text_base, "text_bytes": 144, "data_base": 65536, "data_bytes": 0},
      },
    },
    binding={},
    kernel={},
    descriptors=[
      {
        "index": 0,
        "direction": "l2_to_frame",
        "handle": "input",
        "bytes": 32,
        "slot_offset": 0,
        "frame_offset": 0,
      },
      {
        "index": 1,
        "direction": "frame_to_l2",
        "handle": "output",
        "bytes": 32,
        "slot_offset": 0,
        "frame_offset": 1024,
      },
    ],
    bindings={
      "input": {"base": l2_in, "length": 32, "access": "r"},
      "output": {"base": l2_out, "length": 32, "access": "w"},
    },
    frame_base=guest_va,
    frame_length=2048,
    input_bytes=GOLDEN_INPUT,
    expected_bytes=GOLDEN_OUTPUT,
    golden_file_bytes=GOLDEN_OUTPUT,
    golden_input_bytes=GOLDEN_INPUT,
    out_range={"address": l2_out, "length": 32},
    env_events=[],
    l2_source="cli-override",
    freeze={
      "frame": {
        "base_register": "a0",
        "reservation_bytes_per_context": 2048,
        "live_bytes_per_context": 1056,
      }
    },
  )


def _owner(**overrides: Any) -> nl.OwnerSpec:
  fields: dict[str, Any] = {
    "tile": 0,
    "ctx_slot": 0,
    "ctx_generation": 0,
    "first_owner_op_seq": 0,
    "op_seq_policy": "exact",
    "package": {"binding": Path("binding.yaml"), "slot": "A", "package_dir": Path("package")},
    "address_env": {"frame_guest_va": GUEST_VA, "frame_bytes": 2048, "defined_frame_ranges": []},
    "l2": {"input": {"address": 0x100000, "length": 32}, "output": {"address": 0x200000, "length": 32}},
    "input_bytes": GOLDEN_INPUT,
    "expected_output": GOLDEN_OUTPUT,
    "observed": {
      "arch_dump": None,
      "required_csrs": list(CSRS),
      "compared_csrs": list(CSRS),
      "required_memory": copy.deepcopy(REQUIRED_MEMORY),
    },
  }
  fields.update(overrides)
  return nl.OwnerSpec(**fields)


def _dump(
  *,
  sampled: int = 933,
  launch: bool = True,
  ctx_slot: int = 0,
  l2_in: int = 0x100000,
  l2_out: int = 0x200000,
) -> dict[str, Any]:
  """A genuine-looking dump; the DUT Frame padding differs from the Spike fill on purpose."""
  frame = bytearray(2048)
  frame[0:32] = GOLDEN_INPUT
  frame[1024:1056] = GOLDEN_OUTPUT
  gpr = {f"x{i}": 0 for i in range(32)}
  gpr["x5"], gpr["x6"], gpr["x10"] = 0x00800000, 3, GUEST_VA
  fpr = {f"f{i}": 0 for i in range(32)}
  fpr["f0"] = 0x00800000
  entry: dict[str, Any] = {
    "tile": 0,
    "ctx_slot": ctx_slot,
    "ctx_generation": 0,
    "sampled_edge_ordinal": sampled,
    "gpr": gpr,
    "fpr": fpr,
    "csrs": {"fflags": 0, "frm": 0, "fcsr": 0, "mstatus": 0x2000},
    "memory": [
      {"kind": "frame", "cpu_base": GUEST_VA, "length": 2048, "hex": frame.hex()},
      {
        "kind": "l2",
        "address": l2_out,
        "length": 32,
        "handle": "output",
        "binding": "Y",
        "hex": GOLDEN_OUTPUT.hex(),
      },
      {"kind": "hbm", "address": l2_out, "length": 32, "sha256": _sha(GOLDEN_OUTPUT)},
      {
        "kind": "l2",
        "address": l2_in,
        "length": 32,
        "handle": "input",
        "binding": "X",
        "hex": GOLDEN_INPUT.hex(),
      },
    ],
  }
  if launch:
    entry["launch"] = {"a0": GUEST_VA, "window_base": GUEST_VA, "sampled_edge_ordinal": 715}
  return entry


def _reference(owner: nl.OwnerSpec, trace: dict[str, Any] | None = None, case: Any = None) -> Any:
  trace = trace if trace is not None else _trace(owner.address_env["frame_guest_va"])
  case = case if case is not None else _case(owner.address_env["frame_guest_va"])
  return nl.reference_from_trace(owner, case, trace, self_check={"verdict": "PASS", "diffs": []})


def _grade(
  *,
  rtl_text: str = RTL_TEXT,
  dump: Any = MISSING,
  owner: nl.OwnerSpec | None = None,
  owners: list[nl.OwnerSpec] | None = None,
  references: list[Any] | None = None,
  dumps: dict[Any, Any] | None = None,
  context_count: int = 2,
) -> dict[str, Any]:
  owner_list = owners if owners is not None else [owner or _owner()]
  refs = references if references is not None else [_reference(item) for item in owner_list]
  if dumps is None:
    entry: nl.DumpEntry = (
      (_dump(), [], {"path": "dump.json"}, None) if dump is MISSING else (dump, [], {}, None)
    )
    dumps = {item.key: entry for item in owner_list}
  spec = nl.LaunchSpec(
    path=Path("launch.yaml"),
    sha256="0" * 64,
    run_dir=Path("run"),
    config_path=Path("config.yaml"),
    max_steps=4096,
    case=None,
    owners=owner_list,
  )
  attestation = {"diffs": [], "info": {}, "context_count": context_count, "retirements": rtl_text}
  return nl.grade(spec, refs, attestation, dumps)


def _kinds(report: dict[str, Any]) -> set[str]:
  return {diff["kind"] for diff in report["diffs"]}


def _one(report: dict[str, Any], kind: str) -> dict[str, Any]:
  found = [diff for diff in report["diffs"] if diff["kind"] == kind]
  assert len(found) == 1, report["diffs"]
  return found[0]


def _env(owner: nl.OwnerSpec | None = None) -> dict[str, Any]:
  return _reference(owner or _owner()).address_env


# ---------------------------------------------------------------------------
# Positive path and record-level diagnostics.
# ---------------------------------------------------------------------------


def test_positive_capture_passes_with_every_component_compared() -> None:
  owner = _owner()
  reference = _reference(owner)
  report = _grade(owner=owner, references=[reference])
  assert report["verdict"] == "PASS" and report["exit_code"] == 0 and report["diffs"] == []
  assert report["components"]["retire.ctx0_gen0"] == "PASS"
  assert report["owners"][0]["oracle"] == {"available": True}
  for name in nl.TERMINAL_COMPONENTS:
    assert report["components"][f"terminal_{name}.ctx0_gen0"] == "PASS"
  terminal = report["owners"][0]["terminal"]
  assert terminal["compared_by"] == {
    "l2_output:l2": "bytes",
    "l2_output:hbm": "sha256",
    "l2_input:l2": "bytes",
    "frame": "bytes",
  }
  assert terminal["frame_compared_bytes"] == 64 and terminal["frame_uncompared_bytes"] == 2048 - 64
  assert terminal["uncompared_csrs"] == ["mstatus"]
  assert terminal["memory_identity"]["l2_output:l2"] == {"binding": "Y", "handle": "output"}
  assert report["fields_not_compared"] == list(nl.FIELDS_NOT_COMPARED)
  records = reference.records or []
  assert len(records) == 36
  assert (records[2]["raw_debug_idx"], records[2]["scalar_data_low32"]) == (5, 1)  # lw t0
  assert records[4]["raw_debug_idx"] == nl.IDX_STORE and records[4]["writeback"]["class"] == "store"
  assert records[27]["raw_debug_idx"] == 32 and records[27]["writeback"]["register"] == "f0"
  assert (records[28]["fflags"], records[28]["flags_valid"], records[28]["raw_debug_idx"]) == (3, 1, 33)
  assert (records[30]["replace_fflags"], records[30]["fflags"], records[30]["flags_valid"]) == (1, 0, 1)
  assert records[0]["raw_debug_idx"] == nl.IDX_NO_WRITE and records[0]["source"] == HELPER
  assert all(record["subop_id"] == 0 and record["ctx_generation"] == 0 for record in records)


def test_gpr_data_and_destination_mismatch_are_reported_exactly() -> None:
  lines = _lines()
  lines[2]["words"][7] = 0x41  # lw t0, 0(a0) must load 1
  report = _grade(rtl_text=_text(lines))
  assert report["verdict"] == "FAIL" and report["exit_code"] == 1
  assert _kinds(report) == {"RECORD_FIELD_MISMATCH"}
  diff = _one(report, "RECORD_FIELD_MISMATCH")
  assert (diff["record"], diff["op_seq"], diff["pc"], diff["line"]) == (2, 2, "0x00000008", 3)
  assert (diff["field"], diff["expected"], diff["observed"]) == (
    "scalar_data_low32",
    "0x00000001",
    "0x00000041",
  )
  assert diff["writeback"] == {"class": "gpr", "register": "x5"}
  assert diff["bit_diff"]["lsb_diff_bit"] == 6

  lines = _lines()
  lines[2]["words"][6] = 6  # the value lands in t1, not t0
  diff = _one(_grade(rtl_text=_text(lines)), "RECORD_FIELD_MISMATCH")
  assert (diff["field"], diff["expected"], diff["observed"]) == ("raw_debug_idx", "5", "6")
  assert diff["writeback"] == {"class": "gpr", "register": "x5"}


def test_fpr_destination_data_and_flag_delta_mismatches() -> None:
  lines = _lines()
  lines[27]["words"][7] = 1  # fmv.w.x ft0, t0 must copy 0x00800000
  diff = _one(_grade(rtl_text=_text(lines)), "RECORD_FIELD_MISMATCH")
  assert (diff["field"], diff["writeback"]["register"]) == ("scalar_data_low32", "f0")

  lines = _lines()
  lines[27]["words"][6] = 33
  diff = _one(_grade(rtl_text=_text(lines)), "RECORD_FIELD_MISMATCH")
  assert (diff["field"], diff["expected"], diff["observed"]) == ("raw_debug_idx", "32", "33")

  lines = _lines()
  lines[28]["words"][10] = 1  # fmul.s must raise UF|NX = 3
  diff = _one(_grade(rtl_text=_text(lines)), "RECORD_FIELD_MISMATCH")
  assert (diff["field"], diff["expected"], diff["observed"]) == ("fflags", "3", "1")

  lines = _lines()
  lines[28]["words"][9] = 0  # flag words without flags_valid: structurally ill-formed
  assert _kinds(_grade(rtl_text=_text(lines))) == {"FLAGS_WITHOUT_VALID"}

  lines = _lines()
  lines[3]["words"][9] = lines[3]["words"][10] = 1  # an addi that claims a flag delta
  report = _grade(rtl_text=_text(lines))
  assert {(d["field"], d["expected"], d["observed"]) for d in report["diffs"]} == {
    ("flags_valid", "0", "1"),
    ("fflags", "0", "1"),
  }


@pytest.mark.parametrize(
  ("field", "value", "kind"),
  [
    ("pc", 0x0C, "RECORD_FIELD_MISMATCH"),
    ("instruction", 0x00852283, "RECORD_FIELD_MISMATCH"),
    ("subop_id", 1, "RECORD_FIELD_MISMATCH"),
    ("op_seq", 40, "MISSING_RTL_RECORD"),
  ],
)
def test_identity_and_encoding_field_mismatches(field: str, value: int, kind: str) -> None:
  lines = _lines()
  lines[2]["words"][nl.RETIRE_WORDS.index(field)] = value
  report = _grade(rtl_text=_text(lines))
  assert report["verdict"] == "FAIL" and kind in _kinds(report)
  if kind == "RECORD_FIELD_MISMATCH":
    diff = _one(report, kind)
    assert diff["field"] == field and diff["record"] == 2
  else:
    missing = _one(report, kind)
    assert missing["op_seq"] == 2 and missing["pc"] == "0x00000008"
    assert "UNEXPECTED_RTL_RECORD" in _kinds(report)


def test_trap_mismatch_in_either_direction_fails() -> None:
  lines = _lines()
  lines[3]["words"][8] = 1  # the DUT traps the addi yet still reports the t0 writeback
  report = _grade(rtl_text=_text(lines))
  assert _kinds(report) == {"INACTIVE_WRITEBACK", "RECORD_FIELD_MISMATCH"}
  assert _one(report, "RECORD_FIELD_MISMATCH")["field"] == "trap"

  trace = _trace()
  trapped = trace["retire_stream"][3]
  trapped.update(trap=1, x_wb=0, x_rd=None, x_rd_val=0)  # the oracle traps, the DUT does not
  report = _grade(references=[_reference(_owner(), trace)])
  assert _kinds(report) == {"RECORD_FIELD_MISMATCH"}
  assert {d["field"] for d in report["diffs"]} == {"raw_debug_idx", "scalar_data_low32", "trap"}


def test_owner_key_mismatch_missing_duplicate_extra_and_order() -> None:
  lines = _lines()
  lines[5]["words"][1] = 1  # a record of another generation
  report = _grade(rtl_text=_text(lines))
  assert _kinds(report) == {"UNEXPECTED_OWNER", "MISSING_RTL_RECORD"}
  assert report["components"]["run_attestation"] == "PASS"

  lines = _lines()
  del lines[10]
  missing = _one(_grade(rtl_text=_text(lines)), "MISSING_RTL_RECORD")
  assert (missing["record"], missing["op_seq"], missing["instruction"]) == (10, 10, "0x40552423")

  lines = _lines()
  duplicate = copy.deepcopy(lines[10])
  duplicate["edge_ordinal"] += 1
  lines.insert(11, duplicate)
  assert _kinds(_grade(rtl_text=_text(lines))) == {"DUPLICATE_RTL_RECORD"}

  extra = copy.deepcopy(lines[35])
  extra["words"][2] = 36
  extra["edge_ordinal"] += 1
  extra["lane"] = 1
  assert _kinds(_grade(rtl_text=_text([*lines, extra]))) == {"UNEXPECTED_RTL_RECORD"}

  lines = _lines()
  lines[10], lines[11] = lines[11], lines[10]  # two lanes of one edge leave in the wrong order
  assert _kinds(_grade(rtl_text=_text(lines))) == {"RECORD_ORDER"}


def test_malformed_records_and_inactive_writebacks_fail() -> None:
  fifteen = json.dumps({"edge_ordinal": 716, "lane": 0, "tile": 0, "words": [0] * 15}, sort_keys=True)
  no_lane = json.dumps(_lines()[0], sort_keys=True).replace('"lane": 0, ', "")
  for text, line in ((RTL_TEXT + fifteen + "\n", 37), (RTL_TEXT + no_lane + "\n", 37), ("not json\n", 1)):
    report = _grade(rtl_text=text)
    assert report["verdict"] == "FAIL" and [d["kind"] for d in report["diffs"]] == ["RETIREMENT_MALFORMED"]
    assert report["diffs"][0]["line"] == line

  for index in (4, 0):  # a store lane, then a helper no-write lane, that carry data
    lines = _lines()
    lines[index]["words"][7] = 5
    assert _kinds(_grade(rtl_text=_text(lines))) == {"INACTIVE_WRITEBACK"}

  lines = _lines()
  lines[2]["words"][6] = 70  # a vector destination in a scalar target
  assert _kinds(_grade(rtl_text=_text(lines))) == {"IDX_NOT_SCALAR"}

  lines = _lines()
  lines[2]["words"][1] = 1 << 16  # the upper bits of a zero-extended word are not zero
  assert "RECORD_FIELD_RANGE" in _kinds(_grade(rtl_text=_text(lines)))


def test_lane_geometry_follows_the_context_count() -> None:
  lines = _lines()
  lines[0]["lane"] = 9  # lane 9 belongs to Context 1
  assert _kinds(_grade(rtl_text=_text(lines))) == {"LANE_OWNER_MISMATCH"}
  assert _kinds(_grade(rtl_text=_text(lines), context_count=1)) == {"LANE_OUT_OF_RANGE"}


def test_two_contexts_are_paired_by_owner_key_never_by_pc() -> None:
  second = [(edge + 3, lane + 8, nonzero) for edge, lane, nonzero in RTL_SMOKE]
  interleaved = [item for pair in zip(RTL_SMOKE, second) for item in pair]
  lines = [_line(*record, ctx_slot=index % 2) for index, record in enumerate(interleaved)]
  l2 = {"input": {"address": 0x300000, "length": 32}, "output": {"address": 0x400000, "length": 32}}
  owner0, owner1 = _owner(), _owner(ctx_slot=1, l2=l2)
  references = [
    _reference(owner0),
    nl.reference_from_trace(
      owner1,
      _case(GUEST_VA, l2_in=0x300000, l2_out=0x400000),
      _trace(GUEST_VA, ctx_slot=1, l2_in=0x300000, l2_out=0x400000),
      self_check={"verdict": "PASS", "diffs": []},
    ),
  ]
  dumps: dict[nl.OwnerKey, nl.DumpEntry] = {
    owner0.key: (_dump(), [], {}, None),
    # Context 1's stream ends at edge 936: the dump must not predate this owner's last record.
    owner1.key: (_dump(ctx_slot=1, sampled=936, l2_in=0x300000, l2_out=0x400000), [], {}, None),
  }
  report = _grade(owners=[owner0, owner1], references=references, dumps=dumps, rtl_text=_text(lines))
  assert report["verdict"] == "PASS"
  assert report["owners"][1]["retire"]["records_compared"] == 36

  swapped = _lines(_text(lines))
  swapped[21]["words"][0] = 0  # one Context-1 record claims Context 0's key
  report = _grade(owners=[owner0, owner1], references=references, dumps=dumps, rtl_text=_text(swapped))
  assert {"DUPLICATE_RTL_RECORD", "MISSING_RTL_RECORD", "LANE_OWNER_MISMATCH"} <= _kinds(report)
  assert report["components"]["retire.ctx0_gen0"] == "FAIL"
  assert report["components"]["retire.ctx1_gen0"] == "FAIL"


# ---------------------------------------------------------------------------
# Expected records: flag semantics and oracle-side consistency.
# ---------------------------------------------------------------------------


def _replace_clear(trace: dict[str, Any], insn: int) -> None:
  """Swap the fflags clear for another CSR op; the raised UF|NX then stays architecturally set."""
  trace["retire_stream"][30]["insn"] = insn
  for index in range(30, 36):
    trace["arch_fflags_stream"][index] = 3


def test_software_flag_write_semantics_and_unmodelled_or_unobservable_cases() -> None:
  trace = _trace()
  _replace_clear(trace, 0x00132073)  # csrrs x0, fflags, t1 with t1 = 3: a replace by 3
  records, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert diffs == []
  assert (records[30]["replace_fflags"], records[30]["fflags"], records[30]["flags_valid"]) == (1, 3, 1)

  trace = _trace()
  _replace_clear(trace, 0x00201073)  # csrrw x0, frm, x0: commits frm, which g_retire never exports
  records, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert diffs == [] and (records[30]["commits_frm"], records[30]["flags_valid"]) == (1, 1)
  assert _kinds(_grade(references=[_reference(_owner(), trace)])) == {
    "FLAG_COMMIT_NOT_OBSERVABLE",
    "RECORD_FIELD_MISMATCH",
  }

  trace = _trace()
  _replace_clear(trace, 0x00901073)  # csrrw x0, vxsat, x0: no park in the scalar variant
  records, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert [d["kind"] for d in diffs] == ["FLAGS_SOFTWARE_VXSAT_WRITE_UNMODELED"]
  assert records[30]["flags_valid"] == 0

  trace = _trace()
  trace["arch_fflags_stream"][28] = 0  # the reference's own read-back disagrees with the model
  _, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert [d["kind"] for d in diffs] == ["ORACLE_FLAG_STATE"]

  trace = _trace()
  del trace["arch_fflags_stream"]
  records, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert records == [] and [d["kind"] for d in diffs] == ["ORACLE_EVIDENCE_MISSING"]

  trace = _trace()
  del trace["retire_stream"][5]["pc_rdata"]
  records, diffs = nl.expected_records(trace, owner=_owner(), env=_env())
  assert len(records) == 5 and diffs[0]["kind"] == "ORACLE_RECORD_INVALID"


def test_oracle_keys_come_from_the_launch_spec_not_from_pcs() -> None:
  owner = _owner(ctx_generation=7, first_owner_op_seq=100)
  records, diffs = nl.expected_records(_trace(), owner=owner, env=_env(owner))
  assert diffs == []
  assert [(r["ctx_generation"], r["op_seq"]) for r in records[:3]] == [(7, 100), (7, 101), (7, 102)]
  report = _grade(owner=owner, references=[_reference(owner)])
  assert report["verdict"] == "FAIL" and _kinds(report) == {"UNEXPECTED_OWNER", "MISSING_RTL_RECORD"}


# ---------------------------------------------------------------------------
# Terminal state.
# ---------------------------------------------------------------------------


def test_terminal_register_csr_launch_and_memory_diagnostics() -> None:
  dump = _dump()
  dump["gpr"]["x5"] = 0x00800001
  diff = _one(_grade(dump=dump), "GPR_MISMATCH")
  assert (diff["register"], diff["expected"], diff["observed"]) == ("x5", "0x00800000", "0x00800001")

  dump = _dump()
  dump["gpr"]["x10"] = 0  # the launch register is graded bit-exact against Spike
  assert _one(_grade(dump=dump), "GPR_MISMATCH")["register"] == "x10"

  dump = _dump()
  dump["fpr"]["f0"] = 1
  assert _one(_grade(dump=dump), "FPR_MISMATCH")["register"] == "f0"

  dump = _dump()
  dump["csrs"]["fflags"] = 3
  assert _one(_grade(dump=dump), "CSR_MISMATCH")["csr"] == "fflags"

  dump = _dump()
  dump["launch"]["a0"] = 0
  diff = _one(_grade(dump=dump), "LAUNCH_OBSERVATION_MISMATCH")
  assert (diff["a0"], diff["frame_guest_va"]) == ("0x00000000", "0x00010000")

  dump = _dump()
  next(item for item in dump["memory"] if item["kind"] == "hbm")["sha256"] = "0" * 64
  assert _kinds(_grade(dump=dump)) == {"MEMORY_SHA256_MISMATCH"}

  for offset, compared in ((1030, True), (500, False)):
    dump = _dump()
    frame = bytearray(bytes.fromhex(dump["memory"][0]["hex"]))
    frame[offset] ^= 0xFF
    dump["memory"][0]["hex"] = frame.hex()
    report = _grade(dump=dump)
    if compared:
      diff = _one(report, "MEMORY_MISMATCH")
      assert diff["byte_offset"] == 1030 and diff["range"] == "0x00010000:2048"
    else:
      assert report["verdict"] == "PASS", report["diffs"]  # padding is never compared


def test_missing_or_stale_observations_are_explicit_non_pass() -> None:
  report = _grade(dump=None)
  assert report["verdict"] == "NON_PASS" and report["exit_code"] == 2
  assert _kinds(report) == {"OBSERVATION_MISSING"} and report["blocked"] == report["diffs"]
  assert report["components"]["retire.ctx0_gen0"] == "PASS"

  dump = _dump()
  del dump["fpr"]["f31"]
  report = _grade(dump=dump)
  diff = _one(report, "DUMP_FIELD_MISSING")
  assert report["verdict"] == "NON_PASS" and (diff["fields"], diff["component"]) == (["f31"], "fpr")

  dump = _dump()
  del dump["csrs"]["frm"]  # required and compared: reported once
  assert _one(_grade(dump=dump), "DUMP_FIELD_MISSING")["fields"] == ["frm"]

  dump = _dump()
  del dump["launch"]
  assert _one(_grade(dump=dump), "OBSERVATION_MISSING")["component"] == "launch"

  report = _grade(dump=_dump(sampled=900))
  assert report["verdict"] == "FAIL" and _kinds(report) == {"DUMP_STALE"}
  assert set(report["owners"][0]["terminal"]["components"].values()) == {"FAIL"}

  expectations = (
    (lambda d: d.update(memory=[i for i in d["memory"] if i["kind"] != "hbm"]), "memory.l2_output"),
    (lambda d: d.update(memory=[i for i in d["memory"] if i.get("handle") != "input"]), "memory.l2_input"),
    (lambda d: d["memory"][0].update(cpu_base=0), "memory.frame"),
  )
  for mutate, component in expectations:
    dump = _dump()
    mutate(dump)
    assert _one(_grade(dump=dump), "OBSERVATION_MISSING")["component"] == component

  dump = _dump()
  next(item for item in dump["memory"] if item["kind"] == "l2")["handle"] = "scratch"
  assert _one(_grade(dump=dump), "DUMP_HANDLE_MISMATCH")["expected"] == "output"

  dump = _dump()
  dump["memory"] = [item for item in dump["memory"] if item["kind"] != "l2"]
  dump["memory"].append(
    {"kind": "l2", "address": 0x100000, "length": 32, "handle": "input", "file": "in.bin"}
  )
  report = _grade(dump=dump)
  assert report["verdict"] == "FAIL"
  assert _one(report, "DUMP_UNREADABLE")["field"] == "memory.l2_input:l2.file"


# ---------------------------------------------------------------------------
# Address environment.
# ---------------------------------------------------------------------------


def test_frame_guest_va_must_be_materialisable_in_flat_spike_memory() -> None:
  legacy = _owner(address_env={"frame_guest_va": 0, "frame_bytes": 2048, "defined_frame_ranges": []})
  env, diffs = nl.address_environment(legacy, _case(0))  # C040: slot A text starts at 0
  assert env["spike_placement_ok"] is False and [d["kind"] for d in diffs] == ["ADDRESS_ENV_OVERLAP"]
  assert (diffs[0]["region"], diffs[0]["frame_guest_va"]) == ("text", "0x00000000")
  reference = _reference(legacy, _trace(0), _case(0))
  assert reference.records is None
  report = _grade(owner=legacy, references=[reference])
  assert report["verdict"] == "NON_PASS" and "ADDRESS_ENV_OVERLAP" in _kinds(report)
  assert report["owners"][0]["oracle"] == {"available": False}

  env, diffs = nl.address_environment(legacy, _case(0, text_base=0x1000))  # slot B text at 0x1000
  assert diffs == [] and env["spike_placement_ok"] is True

  env, diffs = nl.address_environment(_owner(), _case())  # C041: the DTCM origin, both slots disjoint
  assert diffs == [] and env["spike_frame_base"] == GUEST_VA
  if env["dtcm_origin"] is not None:
    assert (env["dtcm_origin"], env["frame_guest_va_is_dtcm_origin"]) == ("0x00010000", True)

  env, diffs = nl.address_environment(_owner(), _case(l2_in=GUEST_VA + 0x400))
  assert env["spike_placement_ok"] is False and diffs[0]["region"] == "l2:input"

  smaller = {"frame_guest_va": GUEST_VA, "frame_bytes": 1024, "defined_frame_ranges": []}
  wrong_bytes = _owner(address_env=smaller)
  assert [d["kind"] for d in nl.address_environment(wrong_bytes, _case())[1]] == ["FRAME_BYTES_MISMATCH"]


def test_defined_private_frame_ranges_are_compared_and_bounded() -> None:
  ranges = [[1056, 1072]]
  declared = {"frame_guest_va": GUEST_VA, "frame_bytes": 2048, "defined_frame_ranges": ranges}
  owner = _owner(address_env=declared)
  final = _reference(owner).final
  assert final is not None and final["memory"]["frame"]["compared_ranges"] == [[0, 32], [1024, 1072]]
  dump = _dump()  # the DUT never wrote its private stack bytes: zero where Spike holds its fill
  diff = _one(_grade(owner=owner, dump=dump), "MEMORY_MISMATCH")
  assert (diff["byte_offset"], diff["differing_bytes"]) == (1056, 16)

  far_env = {"frame_guest_va": GUEST_VA, "frame_bytes": 2048, "defined_frame_ranges": [[2000, 2048]]}
  far = _owner(address_env=far_env)
  diffs = nl.address_environment(far, _case())[1]
  assert [d["kind"] for d in diffs] == ["DEFINED_RANGE_OUTSIDE_LIVE_FRAME"]


# ---------------------------------------------------------------------------
# Architectural dump file, launch specification and attestation.
# ---------------------------------------------------------------------------


def test_arch_dump_file_selection_schema_and_hash(tmp_path: Path) -> None:
  path = tmp_path / "dump.json"
  path.write_text(json.dumps({"schema": nl.SCHEMA_ARCH_DUMP, "owners": [_dump(), _dump(ctx_slot=1)]}))
  owner = _owner()
  owner.observed["arch_dump"] = {"path": path, "sha256": _sha(path.read_bytes())}
  entry, diffs, info, base = nl.load_arch_dump(owner)
  assert diffs == [] and entry is not None and entry["ctx_slot"] == 0 and base == tmp_path
  assert info["sha256"] == _sha(path.read_bytes())
  for other in (_owner(ctx_slot=7), _owner(ctx_generation=3)):
    other.observed["arch_dump"] = {"path": path, "sha256": None}
    assert nl.load_arch_dump(other)[1][0]["kind"] == "OBSERVATION_MISSING"

  owner.observed["arch_dump"] = {"path": path, "sha256": "0" * 64}
  assert nl.load_arch_dump(owner)[1][0]["kind"] == "DUMP_HASH_MISMATCH"
  path.write_text(json.dumps({"schema": "other", "owners": []}))
  owner.observed["arch_dump"] = {"path": path, "sha256": None}
  assert nl.load_arch_dump(owner)[1][0]["kind"] == "DUMP_SCHEMA"


def _write_json(path: Path, doc: Any) -> bytes:
  data = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode()
  path.write_bytes(data)
  return data


def _edit_json(path: Path, mutate: Callable[[dict[str, Any]], Any]) -> None:
  doc = json.loads(path.read_text())
  mutate(doc)
  _write_json(path, doc)


def _capture(directory: Path, *, rtl_text: str = RTL_TEXT) -> dict[str, Any]:
  """A sealed capture-case run directory with its manifest owners, dump and case report."""
  run = directory / "run"
  run.mkdir(parents=True)
  (run / "retirements.jsonl").write_text(rtl_text)
  config = directory / "cs1_c2.yaml"
  config.write_text("name: cs1_c2\n")
  dump_path = directory / "dump.json"
  _write_json(dump_path, {"schema": nl.SCHEMA_ARCH_DUMP, "owners": [_dump()]})
  report_bytes = _write_json(
    run / "report.json",
    {"verdict": "PASS", "retire_records": {"count": 36, "sha256": _sha(rtl_text.encode())}},
  )
  manifest_bytes = _write_json(
    run / "manifest.json",
    {
      "machine": {"backend": "rtl", "evidence_tier": "one_tile_rtl", "context_count": 2},
      "config": {"sha256": _sha(config.read_bytes())},
      "packages": {"A": {"package_hash": PACKAGE_HASH, "image_sha256": IMAGE_SHA256}},
      "owners": [
        {
          "ctx_slot": 0,
          "slot": "A",
          "input": {"binding": "X", "base_iova": 0x100000, "sha256": _sha(GOLDEN_INPUT)},
          "output": {"binding": "Y", "base_iova": 0x200000, "sha256": _sha(GOLDEN_OUTPUT)},
        }
      ],
    },
  )
  _write_json(
    run / "run_end.json",
    {"manifest_sha256": _sha(manifest_bytes), "report_sha256": _sha(report_bytes), "verdict": "PASS"},
  )
  case_path = directory / "case.json"
  case_bytes = _write_json(
    case_path,
    {
      "schema": nl.SCHEMA_CASE_REPORT,
      "variant": "P1",
      "capture_seal": {
        "retirements_sha256": _sha(rtl_text.encode()),
        "arch_dump_sha256": _sha(dump_path.read_bytes()),
      },
    },
  )
  return {"run": run, "config": config, "dump": dump_path, "case": case_path, "case_sha": _sha(case_bytes)}


def _spec(capture: dict[str, Any], *, with_case: bool = True, case_sha: str | None = None) -> nl.LaunchSpec:
  owner = _owner()
  owner.observed["arch_dump"] = {"path": capture["dump"], "sha256": None}
  case = None
  if with_case:
    case = {"path": capture["case"], "sha256": case_sha or capture["case_sha"], "variant": "P1"}
  return nl.LaunchSpec(
    path=Path("launch.yaml"),
    sha256="1" * 64,
    run_dir=capture["run"],
    config_path=capture["config"],
    max_steps=4096,
    case=case,
    owners=[owner],
  )


def _attest(
  directory: Path,
  mutate: Callable[[dict[str, Any]], Any] | None = None,
  *,
  with_case: bool = True,
  rehash_case: bool = False,
) -> tuple[nl.LaunchSpec, dict[str, Any]]:
  capture = _capture(directory)
  if mutate is not None:
    mutate(capture)
  case_sha = _sha(capture["case"].read_bytes()) if rehash_case else None
  spec = _spec(capture, with_case=with_case, case_sha=case_sha)
  dumps = {spec.owners[0].key: nl.load_arch_dump(spec.owners[0])}
  return spec, nl.attest_run(spec, [_reference(spec.owners[0])], dumps)


def _attest_kinds(directory: Path, *args: Any, **kwargs: Any) -> set[str]:
  return {diff["kind"] for diff in _attest(directory, *args, **kwargs)[1]["diffs"]}


def test_attestation_accepts_a_sealed_capture_and_rejects_tampering(tmp_path: Path) -> None:
  spec, attestation = _attest(tmp_path / "clean")
  assert attestation["ok"] and attestation["diffs"] == [] and attestation["context_count"] == 2
  assert attestation["info"]["verdict"] == "PASS" and attestation["info"]["case"]["variant"] == "P1"
  dumps = {spec.owners[0].key: nl.load_arch_dump(spec.owners[0])}
  assert nl.grade(spec, [_reference(spec.owners[0])], attestation, dumps)["verdict"] == "PASS"

  def edit_manifest(name: str, mutate: Callable[[dict[str, Any]], Any], **kwargs: Any) -> set[str]:
    def edit(capture: dict[str, Any]) -> None:
      _edit_json(capture["run"] / "manifest.json", mutate)

    kinds = _attest_kinds(tmp_path / name, edit, **kwargs)
    assert "RUN_SEAL_MISMATCH" in kinds  # a manifest edited after run_end sealed it
    return kinds - {"RUN_SEAL_MISMATCH"}

  def edit_case(name: str, mutate: Callable[[dict[str, Any]], Any], **kwargs: Any) -> set[str]:
    return _attest_kinds(tmp_path / name, lambda c: _edit_json(c["case"], mutate), **kwargs)

  def entry(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["owners"][0]

  def retitle(capture: dict[str, Any]) -> None:
    path = capture["run"] / "retirements.jsonl"
    path.write_text(path.read_text() + "\n")

  def drop_report(capture: dict[str, Any]) -> None:
    (capture["run"] / "report.json").unlink()

  def case_variant(doc: dict[str, Any]) -> None:
    doc.update(variant="PN")

  def drop_seal(doc: dict[str, Any]) -> None:
    doc.pop("capture_seal")

  def wrong_seal(field: str) -> Callable[[dict[str, Any]], Any]:
    return lambda doc: doc["capture_seal"].update({field: "e" * 64})

  rehashed: dict[str, Any] = {"rehash_case": True}
  retitled = _attest_kinds(tmp_path / "retitle", retitle)
  assert retitled == {"RUN_RETIREMENTS_UNSEALED", "CAPTURE_SEAL_MISMATCH"}
  owners = edit_manifest("owners", lambda d: d.pop("owners"))
  assert owners == {"MANIFEST_OWNERS_MISSING", "MANIFEST_OWNER_MISSING"}
  assert edit_manifest("golden", lambda d: entry(d)["output"].update(sha256="0" * 64)) == {
    "MANIFEST_GOLDEN_HASH"
  }
  assert edit_manifest("l2", lambda d: entry(d)["input"].update(base_iova=0x500000)) == {
    "MANIFEST_L2_PLACEMENT"
  }
  assert edit_manifest("slot", lambda d: entry(d).update(slot="B")) == {"MANIFEST_OWNER_SLOT"}
  assert edit_manifest("package", lambda d: d["packages"]["A"].update(package_hash="f" * 64)) == {
    "MANIFEST_PACKAGE_IDENTITY"
  }
  assert _attest_kinds(tmp_path / "no-report", drop_report) == {"RUN_FILE_MISSING"}
  assert edit_case("case-hash", case_variant) == {"CASE_REPORT_HASH"}
  assert edit_case("variant", case_variant, **rehashed) == {"CASE_VARIANT_MISMATCH"}
  assert edit_case("seal-retire", wrong_seal("retirements_sha256"), **rehashed) == {"CAPTURE_SEAL_MISMATCH"}
  assert edit_case("seal-dump", wrong_seal("arch_dump_sha256"), **rehashed) == {"CAPTURE_SEAL_MISMATCH"}
  assert edit_case("seal-none", drop_seal, **rehashed) == {"CAPTURE_SEAL_MISSING"}
  assert edit_manifest("legacy", lambda d: d.pop("owners"), with_case=False) == {
    "CASE_REPORT_MISSING",
    "MANIFEST_OWNERS_MISSING",
    "MANIFEST_OWNER_MISSING",
  }


def test_launch_spec_loading_resolves_paths_and_refuses_bad_input(tmp_path: Path) -> None:
  base = tmp_path / "space"
  base.mkdir()
  (base / "input.bin").write_bytes(GOLDEN_INPUT)
  (base / "output.bin").write_bytes(GOLDEN_OUTPUT)
  (base / "run").mkdir()
  (base / "dump.json").write_text("{}")
  (base / "case.json").write_text("{}")
  binding = base / "binding.yaml"
  binding.write_text("kernel: scalar_ctl_v1\n")
  config = tmp_path / "cs1_c2.yaml"
  config.write_text("name: cs1_c2\n")
  document: dict[str, Any] = {
    "schema": nl.SCHEMA_LAUNCH,
    "run": {"dir": "run"},
    "target": {"config": str(config)},
    "oracle": {"max_steps": 512},
    "case": {"report": "case.json", "variant": "PN"},
    "owners": [
      {
        "tile": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "first_owner_op_seq": 0,
        "package": {"binding": str(binding), "package_dir": "pkg", "slot": "A"},
        "address_env": {"frame_guest_va": "0x10000", "frame_bytes": 2048},
        "l2": {"input": {"address": 0x100000, "length": 32}, "output": {"address": "0x200000"}},
        "input": {"file": "input.bin", "sha256": _sha(GOLDEN_INPUT)},
        "expected_output": {"file": "output.bin"},
        "observed": {"arch_dump": {"path": "dump.json"}, "required_memory": REQUIRED_MEMORY},
      }
    ],
  }
  spec_path = base / "launch.yaml"

  def _load(doc: dict[str, Any]) -> nl.LaunchSpec:
    spec_path.write_text(yaml.safe_dump(doc))
    return nl.load_launch_spec(spec_path)

  spec = _load(document)
  owner = spec.owners[0]
  assert spec.case is not None
  assert spec.run_dir == base / "run" and spec.max_steps == 512 and spec.case["variant"] == "PN"
  assert spec.case["path"] == base / "case.json" and spec.config_path == config
  assert owner.address_env == {"frame_guest_va": GUEST_VA, "frame_bytes": 2048, "defined_frame_ranges": []}
  assert owner.package["package_dir"] == nl.REPO / "pkg"
  assert owner.l2["output"] == {"address": 0x200000, "length": 0}
  assert owner.observed["arch_dump"]["path"] == base / "dump.json"
  assert owner.observed["required_csrs"] == CSRS and owner.observed["required_memory"] == REQUIRED_MEMORY

  def _refused(mutate: Callable[[dict[str, Any]], Any], code: str) -> None:
    doc = copy.deepcopy(document)
    mutate(doc)
    with pytest.raises(nl.NativeLoopError) as excinfo:
      _load(doc)
    assert excinfo.value.code == code

  def first(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["owners"][0]

  def csr_sets(doc: dict[str, Any]) -> None:
    first(doc)["observed"].update(required_csrs=["mstatus"], compared_csrs=["fflags"])

  def memory_kinds(doc: dict[str, Any]) -> None:
    first(doc)["observed"].update(required_memory={"l2_output": ["ddr"]})

  _refused(lambda d: d.update(extra=1), "SPEC_UNKNOWN_KEY")
  _refused(lambda d: d.update(schema="other"), "SPEC_SCHEMA")
  _refused(lambda d: d.update(owners=[]), "SPEC_FIELD_RANGE")
  _refused(lambda d: d["owners"].append(copy.deepcopy(d["owners"][0])), "SPEC_DUPLICATE_OWNER")
  _refused(lambda d: d.update(case={"report": "case.json", "variant": "P2"}), "SPEC_CASE_VARIANT")
  _refused(lambda d: first(d).update(package={"binding": str(binding), "slot": "A"}), "SPEC_PACKAGE_SOURCE")
  _refused(lambda d: first(d)["package"].update(freeze="f.json"), "SPEC_PACKAGE_SOURCE")
  _refused(lambda d: first(d)["package"].update(slot="C"), "SPEC_SLOT")
  _refused(lambda d: first(d)["address_env"].update(frame_bytes=0), "SPEC_FIELD_RANGE")
  _refused(lambda d: first(d)["address_env"].update(defined_frame_ranges=[[0, 4096]]), "SPEC_FIELD_RANGE")
  _refused(lambda d: first(d).update(op_seq_policy="guess"), "SPEC_OP_SEQ_POLICY")
  _refused(csr_sets, "SPEC_CSR_SET")
  _refused(memory_kinds, "SPEC_MEMORY_KINDS")
  _refused(lambda d: first(d)["input"].update(sha256="0" * 64), "SPEC_HASH_MISMATCH")


def test_cli_exit_codes_and_evidence_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  capture = _capture(tmp_path)
  reference = _reference(_owner())
  monkeypatch.setattr(nl, "execute_oracle", lambda spec, owner, cache_dir=None: reference)
  binding = tmp_path / "binding.yaml"
  binding.write_text("kernel: scalar_ctl_v1\n")
  spec_path = tmp_path / "launch.yaml"
  spec_path.write_text(
    yaml.safe_dump(
      {
        "schema": nl.SCHEMA_LAUNCH,
        "run": {"dir": "run"},
        "target": {"config": str(capture["config"])},
        "case": {"report": "case.json", "variant": "P1"},
        "owners": [
          {
            "tile": 0,
            "ctx_slot": 0,
            "ctx_generation": 0,
            "first_owner_op_seq": 0,
            "package": {"binding": str(binding), "package_dir": "pkg", "slot": "A"},
            "address_env": {"frame_guest_va": "0x10000", "frame_bytes": 2048},
            "l2": {"input": {"address": 0x100000}, "output": {"address": 0x200000}},
            "input": {"file": "input.bin"},
            "expected_output": {"file": "output.bin"},
            "observed": {"arch_dump": {"path": "dump.json"}},
          }
        ],
      }
    )
  )
  (tmp_path / "input.bin").write_bytes(GOLDEN_INPUT)
  (tmp_path / "output.bin").write_bytes(GOLDEN_OUTPUT)

  out = tmp_path / "oracle"
  assert nl.main(["--launch-spec", str(spec_path), "--out", str(out)]) == 0
  names = sorted(path.name for path in out.iterdir())
  assert names == ["oracle_reference.json", "oracle_report.json", "oracle_self_check_ctx0_gen0.json"]
  report = json.loads((out / "oracle_report.json").read_text())
  assert report["verdict"] == "PASS" and report["exit_code"] == 0 and report["blocked"] == []
  assert report["expected"]["sha256"] == _sha((out / "oracle_reference.json").read_bytes())
  assert report["run"]["case"]["variant"] == "P1"
  self_check = report["owners"][0]["oracle"]["self_check"]["path"]
  assert self_check.endswith("oracle_self_check_ctx0_gen0.json")
  assert nl.main(["--launch-spec", str(spec_path), "--out", str(out)]) == 3  # single-attempt evidence

  retired = capture["run"] / "retirements.jsonl"
  sealed_text = retired.read_text()
  retired.write_text(_text(_lines()[1:]))
  out = tmp_path / "mismatch"
  assert nl.main(["--launch-spec", str(spec_path), "--out", str(out)]) == 1
  assert json.loads((out / "oracle_report.json").read_text())["verdict"] == "FAIL"

  retired.write_text(sealed_text)
  capture["case"].write_text("{}")
  out = tmp_path / "no-case"
  assert nl.main(["--launch-spec", str(spec_path), "--out", str(out)]) == 2
  # An unreadable case report is a NON_PASS verdict, not a refusal: the same launch graded above.
  # A CLI usage error (a missing required argument) is input refused.
  assert nl.main(["--launch-spec", str(spec_path)]) == 3
  absent = tmp_path / "absent.yaml"
  assert nl.main(["--launch-spec", str(absent), "--out", str(tmp_path / "x")]) == 3
