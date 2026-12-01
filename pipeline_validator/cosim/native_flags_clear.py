"""T-06: retire-ordered fflags merge across a zeroing ``csrrw fflags``.

The directed FLAGSCLR image (``nativescalar_flags_clear.S``) is straight-line and retires
exactly 41 words per Context: an older ``fmul.s`` whose underflow delta is ``0x3``, a
``csrr t1, fflags`` that must read it, a ``csrrw x0, fflags, x0`` that replaces the register
with zero at its own retire, a younger ``fmul.s`` whose delta is ``0x1``, and a second
``csrr t1, fflags`` that must read exactly ``0x1``. The final per-Context ``fflags`` is the
younger delta, ``frm`` is untouched, and ``fcsr`` is its architectural composition.

The witness deliberately requires the whole canonical word/PC sequence: the sealed
K-SCALAR-ADD7 image shares the prefix and the clear but has no younger FP instruction, so it
retires 36 words and is refused here as incomplete, never relabelled FLAGSCLR. A stale CSR
read on an otherwise correct FP/clear/younger stream is the typed ``STALE_READ`` defect.
A lost delta, a wrong final CSR or unrelated register corruption is not that defect.
Fail-closed discipline: a missing record, owner or final CSR sample raises
``FlagsIncomplete``; a wrong image, duplicate/foreign owner, malformed field or a sealed
report that does not equal the recomputation raises ``FlagsContradiction``. The replay reads
the pinned ``rtl/arch_raw.jsonl`` and the receipted retirement stream, never a graded dump.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Never

from .abi import NativeRetirement
from .native_store_completion import read_retirements

SCHEMA = "cn_native_flags_witness/v1"
ARCH_SCHEMA = "cn_native_arch_dump/v1"
FLAGS_FAILURE = "flags_clear: ordered fflags merge/read violated"
RETIRE_RECORDS = 41
# SHA-256 of the 164 linked .text bytes of the registered FLAGSCLR v1 A/B images.
# Read the actual words and entry from the authenticated slot; never derive either from DUT output.
CANONICAL_TEXT_SHA256 = "0e4f367284ddb9114a4d42311b50229984a9e07506cd21fa2db67666e409540f"

OLDER_FMUL_OFF = 0x70
FIRST_CSRR_OFF = 0x74
CLEAR_OFF = 0x78
YOUNGER_FMUL_OFF = 0x88
SECOND_CSRR_OFF = 0x8C
FINAL_FLAGS_VALUES = frozenset((0x0, 0x3))
#: Only a wrong software read on an otherwise correct ordered stream is the typed 0402 defect.
TYPED_CODES = frozenset({"stale_fflags_read"})


class FlagsEvidence(ValueError):
  """Base class: evidence offered for the ordered-flags witness is not usable."""


class FlagsIncomplete(FlagsEvidence):
  """The capture does not cover the canonical directed FLAGSCLR retirement."""


class FlagsContradiction(FlagsEvidence):
  """The evidence is self-inconsistent or is not the authentic image/case."""


def _fail(what: str, cls: type[FlagsEvidence] = FlagsContradiction) -> Never:
  raise cls(f"flags_clear: {what}")


def _uint(value: object, what: str, cls: type[FlagsEvidence] = FlagsContradiction) -> int:
  if type(value) is not int or not 0 <= value < 2**32:
    _fail(f"{what} is not an unsigned 32-bit decimal integer", cls)
  return value


def _owner_label(ctx_slot: int, generation: int) -> str:
  return f"ctx{ctx_slot}_gen{generation}"


def _owner_text(item: dict[str, Any], index: int) -> tuple[int, ...]:
  raw = item.get("text")
  if not isinstance(raw, bytes):
    _fail(f"owner {index} has no authenticated program text", FlagsIncomplete)
  if len(raw) != 4 * RETIRE_RECORDS or hashlib.sha256(raw).hexdigest() != CANONICAL_TEXT_SHA256:
    _fail(f"owner {index} did not load FLAGSCLR v1")
  return struct.unpack(f"<{RETIRE_RECORDS}I", raw)


def _owners(owners: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  if not isinstance(owners, Sequence) or isinstance(owners, (str, bytes)) or not owners:
    _fail("the canonical owner contract is missing", FlagsIncomplete)
  rows: list[dict[str, Any]] = []
  for index, item in enumerate(owners):
    if not isinstance(item, dict):
      _fail(f"owner contract {index} is not an object")
    try:
      ctx = item["ctx_slot"]
      generation = item["ctx_generation"]
      first = item["first_op_seq"]
    except KeyError as exc:
      _fail(f"owner contract {index} lacks {exc.args[0]}", FlagsIncomplete)
    ctx = _uint(ctx, f"owner contract {index}.ctx_slot")
    generation = _uint(generation, f"owner contract {index}.ctx_generation")
    first = _uint(first, f"owner contract {index}.first_op_seq")
    base = _uint(item.get("text_base"), f"owner {index} authenticated text_base", FlagsIncomplete)
    if base % 4:
      _fail(f"owner contract {index}.text_base {base:#x} is not 4-byte aligned")
    count = item.get("retire_records", RETIRE_RECORDS)
    if _uint(count, f"owner contract {index}.retire_records") != RETIRE_RECORDS:
      _fail(f"owner contract {index} declares {count} records, not the canonical {RETIRE_RECORDS}")
    text = _owner_text(item, index)
    rows.append(
      {
        "ctx_slot": ctx,
        "ctx_generation": generation,
        "first_op_seq": first,
        "retire_records": RETIRE_RECORDS,
        "text_base": base,
        "text_words": text,
        "text_sha256": CANONICAL_TEXT_SHA256,
      }
    )
  keys = {(row["ctx_slot"], row["ctx_generation"]) for row in rows}
  if len(keys) != len(rows):
    _fail("the canonical owner contract repeats an owner")
  slots = sorted(row["ctx_slot"] for row in rows)
  if slots not in ([0], [0, 1]):
    _fail(f"the canonical directed image is a C1 (ctx 0) or C2 (ctx 0+1) case, not slots {slots}")
  if len({row["text_base"] for row in rows}) != len(rows):
    _fail("distinct slots must have distinct trusted text bases")
  return rows


def _arch_table(arch: dict[str, Any], expected: list[dict[str, Any]]) -> dict[tuple[int, int], dict]:
  if not isinstance(arch, dict) or arch.get("schema") != ARCH_SCHEMA:
    _fail(f"architectural probe is not {ARCH_SCHEMA}")
  entries = arch.get("owners")
  if not isinstance(entries, list):
    _fail("architectural probe has no owner list")
  table: dict[tuple[int, int], dict[str, Any]] = {}
  for entry in entries:
    if not isinstance(entry, dict):
      _fail("architectural probe owner is not an object")
    tile, ctx, generation = entry.get("tile"), entry.get("ctx_slot"), entry.get("ctx_generation")
    tile = _uint(tile, "architectural owner tile")
    ctx = _uint(ctx, "architectural owner ctx_slot")
    generation = _uint(generation, "architectural owner ctx_generation")
    if tile != 0:
      _fail(f"architectural owner {ctx}/{generation} is on Tile {tile}, not the one-Tile capture")
    key = (ctx, generation)
    if key in table:
      _fail(f"architectural probe repeats owner {_owner_label(*key)}")
    table[key] = entry
  wanted = {(row["ctx_slot"], row["ctx_generation"]) for row in expected}
  missing = wanted - table.keys()
  if missing:
    _fail(
      "architectural probe lacks final CSR state for "
      + ", ".join(sorted(_owner_label(*key) for key in missing)),
      FlagsIncomplete,
    )
  extra = table.keys() - wanted
  if extra:
    _fail(
      "architectural probe contains owners outside the canonical case: "
      + ", ".join(sorted(_owner_label(*key) for key in extra))
    )
  return table


def _lane_rows(
  retirements: Sequence[tuple[int, NativeRetirement]], expected: list[dict[str, Any]]
) -> dict[tuple[int, int], list[NativeRetirement]]:
  if not isinstance(retirements, Sequence) or isinstance(retirements, (str, bytes)):
    _fail("retirement stream is not a sequence")
  wanted = {(row["ctx_slot"], row["ctx_generation"]) for row in expected}
  groups: dict[tuple[int, int], list[NativeRetirement]] = {}
  for position, item in enumerate(retirements):
    try:
      tile, lane = item
    except (TypeError, ValueError) as exc:
      _fail(f"retirement {position} is not a (tile, lane) pair: {exc}")
    if type(tile) is not int or tile != 0:
      _fail(f"retirement {position} is on Tile {tile!r}, not the one-Tile capture")
    if not isinstance(lane, NativeRetirement):
      _fail(f"retirement {position} is not a decoded NativeRetirement")
    if len(lane.words) != 16:
      _fail(f"retirement {position} is not sixteen words")
    for word in lane.words:
      _uint(word, f"retirement {position} word")
    key = (lane.field("ctx_slot"), lane.field("ctx_generation"))
    if key not in wanted:
      _fail(f"retirement {position} belongs to {_owner_label(*key)}, outside the canonical owner set")
    groups.setdefault(key, []).append(lane)
  missing = wanted - groups.keys()
  if missing:
    _fail(
      "the directed image did not retire for " + ", ".join(sorted(_owner_label(*key) for key in missing)),
      FlagsIncomplete,
    )
  return groups


def _record_digest(lanes: list[NativeRetirement]) -> str:
  digest = hashlib.sha256()
  for lane in lanes:
    digest.update(
      struct.pack(
        "<IIIIIIIIII",
        lane.field("pc"),
        lane.field("instruction"),
        lane.field("op_seq"),
        lane.field("subop_id"),
        lane.field("scalar_data_low32"),
        lane.field("flags_valid"),
        lane.field("fflags"),
        lane.field("replace_fflags"),
        lane.field("commits_frm"),
        lane.field("frm_value"),
      )
    )
  return digest.hexdigest()


def _violation(
  code: str, owner: tuple[int, int], pc: int | None, detail: str, **observed: Any
) -> dict[str, Any]:
  row: dict[str, Any] = {
    "code": code,
    "owner": _owner_label(*owner),
    "ctx_slot": owner[0],
    "ctx_generation": owner[1],
    "pc": pc,
    "detail": detail,
  }
  row.update(observed)
  return row


def _check_record(
  lane: NativeRetirement,
  index: int,
  owner: tuple[int, int],
  first_op_seq: int,
  base: int,
  text_words: tuple[int, ...],
  violations: list[dict[str, Any]],
) -> dict[str, Any]:
  pc = lane.field("pc")
  instruction = lane.field("instruction")
  op_seq = lane.field("op_seq")
  subop = lane.field("subop_id")
  if op_seq != first_op_seq + index:
    _fail(f"{_owner_label(*owner)} record {index} has op_seq {op_seq}, not {first_op_seq + index}")
  if subop != 0:
    _fail(f"{_owner_label(*owner)} record {index} has subop_id {subop}, not 0")
  expected_pc = base + 4 * index
  if pc != expected_pc or instruction != text_words[index]:
    _fail(
      f"{_owner_label(*owner)} record {index} is pc {pc:#x} word {instruction:#010x}, "
      f"not the authentic image's pc {expected_pc:#x} word {text_words[index]:#010x}"
    )
  if lane.field("trap") != 0:
    _fail(f"{_owner_label(*owner)} record {index} at pc {pc:#x} traps")
  for name in ("flags_valid", "replace_fflags", "commits_frm"):
    if lane.field(name) not in (0, 1):
      _fail(f"{_owner_label(*owner)} record {index} has {name}={lane.field(name)}")
  for name in ("fflags", "vxsat", "replace_vxsat", "frm_value"):
    _uint(lane.field(name), f"{_owner_label(*owner)} record {index} {name}")
  if lane.field("commits_frm") != 0:
    violations.append(
      _violation(
        "frm_commit",
        owner,
        pc,
        "the directed image never commits frm",
        expected=0,
        observed=lane.field("commits_frm"),
      )
    )
  if lane.field("frm_value") != 0:
    violations.append(
      _violation(
        "frm_commit",
        owner,
        pc,
        "a non-zero frm value would make frm affected",
        expected=0,
        observed=lane.field("frm_value"),
      )
    )
  if lane.field("vxsat") != 0 or lane.field("replace_vxsat") != 0:
    violations.append(
      _violation(
        "vxsat_changed",
        owner,
        pc,
        "the directed image has no vector flag path",
        expected=0,
        observed=[lane.field("vxsat"), lane.field("replace_vxsat")],
      )
    )
  if lane.field("flags_valid") == 1 and pc not in {
    base + OLDER_FMUL_OFF,
    base + CLEAR_OFF,
    base + YOUNGER_FMUL_OFF,
  }:
    violations.append(
      _violation(
        "unexpected_flags_delta",
        owner,
        pc,
        "a flags delta on an instruction outside the directed FP/clear path",
        expected=0,
        observed={"flags_valid": lane.field("flags_valid"), "fflags": lane.field("fflags")},
      )
    )
  if lane.field("replace_fflags") == 1 and pc != base + CLEAR_OFF:
    violations.append(
      _violation(
        "unexpected_flags_replace",
        owner,
        pc,
        "only the csrrw at the clear PC replaces fflags",
        expected=base + CLEAR_OFF,
        observed=pc,
      )
    )
  return {
    "pc": pc,
    "instruction": instruction,
    "op_seq": op_seq,
    "scalar_data_low32": lane.field("scalar_data_low32"),
    "flags_valid": lane.field("flags_valid"),
    "fflags": lane.field("fflags"),
    "replace_fflags": lane.field("replace_fflags"),
  }


def _check_owner(
  owner: dict[str, Any], lanes: list[NativeRetirement], violations: list[dict[str, Any]]
) -> dict[str, Any]:
  key = (owner["ctx_slot"], owner["ctx_generation"])
  label = _owner_label(*key)
  if len(lanes) < RETIRE_RECORDS:
    _fail(
      f"{label} retired {len(lanes)} words, not the canonical {RETIRE_RECORDS}; "
      "this is not the directed FLAGSCLR image",
      FlagsIncomplete,
    )
  if len(lanes) > RETIRE_RECORDS:
    _fail(f"{label} retired {len(lanes)} words, more than the straight-line {RETIRE_RECORDS}")
  base = owner["text_base"]
  records = [
    _check_record(lane, index, key, owner["first_op_seq"], base, owner["text_words"], violations)
    for index, lane in enumerate(lanes)
  ]

  def lane_at(offset: int) -> NativeRetirement:
    return lanes[offset // 4]

  def expect_written(offset: int, idx: int, data: int | None = None) -> None:
    lane = lane_at(offset)
    pc = base + offset
    observed_idx = lane.field("raw_debug_idx")
    observed_data = lane.field("scalar_data_low32")
    if observed_idx != idx or (data is not None and observed_data != data):
      violations.append(
        _violation(
          "writeback_mismatch",
          key,
          pc,
          "the directed instruction's destination or result differs",
          expected={"raw_debug_idx": idx, "scalar_data_low32": data},
          observed={"raw_debug_idx": observed_idx, "scalar_data_low32": observed_data},
        )
      )

  def read_fact(offset: int, expected: int) -> dict[str, Any]:
    pc = base + offset
    lane = lane_at(offset)
    observed = lane.field("scalar_data_low32")
    fact = {"pc": pc, "value": observed, "expected": expected}
    if lane.field("flags_valid") != 0:
      violations.append(
        _violation(
          "csr_record_flags_delta",
          key,
          pc,
          "a csrr read must not carry a flags delta",
          expected=0,
          observed=lane.field("flags_valid"),
        )
      )
    if observed != expected:
      typed = observed == 0 or (offset == SECOND_CSRR_OFF and observed == 3)
      violations.append(
        _violation(
          "stale_fflags_read" if typed else "csr_read_unexpected",
          key,
          pc,
          "the csrr did not read the ordered fflags value"
          if typed
          else "the csrr read an arbitrary value, not one of the documented stale results",
          expected=expected,
          observed=observed,
        )
      )
    return fact

  def delta_fact(offset: int, expected: int) -> dict[str, Any]:
    pc = base + offset
    lane = lane_at(offset)
    valid, flags, replace = (lane.field("flags_valid"), lane.field("fflags"), lane.field("replace_fflags"))
    fact = {"pc": pc, "flags_valid": valid, "fflags": flags, "expected": expected}
    if (valid, flags, replace) != (1, expected, 0):
      violations.append(
        _violation(
          "fp_delta_mismatch",
          key,
          pc,
          "the FP instruction did not retire its ordered delta",
          expected={"flags_valid": 1, "fflags": expected, "replace_fflags": 0},
          observed={"flags_valid": valid, "fflags": flags, "replace_fflags": replace},
        )
      )
    return fact

  clear_lane = lane_at(CLEAR_OFF)
  clear = {
    "pc": base + CLEAR_OFF,
    "flags_valid": clear_lane.field("flags_valid"),
    "fflags": clear_lane.field("fflags"),
    "replace_fflags": clear_lane.field("replace_fflags"),
  }
  if (clear["flags_valid"], clear["fflags"], clear["replace_fflags"]) != (1, 0, 1):
    violations.append(
      _violation(
        "flags_replace_mismatch",
        key,
        base + CLEAR_OFF,
        "the csrrw did not replace fflags with zero at its own retire",
        expected={"flags_valid": 1, "fflags": 0, "replace_fflags": 1},
        observed={
          "flags_valid": clear["flags_valid"],
          "fflags": clear["fflags"],
          "replace_fflags": clear["replace_fflags"],
        },
      )
    )
  older = delta_fact(OLDER_FMUL_OFF, 0x3)
  first = read_fact(FIRST_CSRR_OFF, 0x3)
  younger = delta_fact(YOUNGER_FMUL_OFF, 0x1)
  second = read_fact(SECOND_CSRR_OFF, 0x1)
  expect_written(OLDER_FMUL_OFF, 33, 0)
  expect_written(FIRST_CSRR_OFF, 6)
  expect_written(CLEAR_OFF, 127, 0)
  expect_written(YOUNGER_FMUL_OFF, 33, 0x3F800002)
  expect_written(SECOND_CSRR_OFF, 6)
  return {
    "owner": label,
    "ctx_slot": key[0],
    "ctx_generation": key[1],
    "first_op_seq": owner["first_op_seq"],
    "retire_records": RETIRE_RECORDS,
    "text_base": base,
    "text_sha256": owner["text_sha256"],
    "records_sha256": _record_digest(lanes),
    "older_fp_delta": older,
    "first_csr_read": first,
    "flags_replace": clear,
    "younger_fp_delta": younger,
    "second_csr_read": second,
    "records": records,
  }


def _check_arch_launch(owner: dict[str, Any], entry: dict[str, Any]) -> None:
  """The probed launch entry is the trusted per-slot base, not an observed first CSV PC."""
  key = (owner["ctx_slot"], owner["ctx_generation"])
  launch = entry.get("launch")
  if not isinstance(launch, dict):
    _fail(f"{_owner_label(*key)} has no launch observation", FlagsIncomplete)
  base = owner["text_base"]
  observed = launch.get("pc", launch.get("entry_pc"))
  if type(observed) is not int or observed != base:
    _fail(f"{_owner_label(*key)} launch entry {observed!r} is not its trusted text base {base:#x}")
  if "entry_pc" in launch and launch["entry_pc"] != base:
    _fail(f"{_owner_label(*key)} launch.entry_pc is not the trusted text base {base:#x}")
  if "first_owner_op_seq" in launch and launch["first_owner_op_seq"] != owner["first_op_seq"]:
    _fail(f"{_owner_label(*key)} launch first_owner_op_seq differs from the committed case")


def _check_final(
  owner: dict[str, Any], entry: dict[str, Any], violations: list[dict[str, Any]]
) -> dict[str, Any]:
  key = (owner["ctx_slot"], owner["ctx_generation"])
  csrs = entry.get("csrs")
  if not isinstance(csrs, dict):
    _fail(f"{_owner_label(*key)} has no final csrs sample", FlagsIncomplete)
  try:
    fflags = _uint(csrs["fflags"], f"{_owner_label(*key)} final fflags")
    frm = _uint(csrs["frm"], f"{_owner_label(*key)} final frm")
    fcsr = _uint(csrs["fcsr"], f"{_owner_label(*key)} final fcsr")
  except KeyError as exc:
    _fail(f"{_owner_label(*key)} lacks final {exc.args[0]}", FlagsIncomplete)
  if fflags != 0x1:
    violations.append(
      _violation(
        "final_fflags_mismatch" if fflags in FINAL_FLAGS_VALUES else "final_fflags_unexpected",
        key,
        None,
        "final fflags is not exactly the younger delta",
        expected=0x1,
        observed=fflags,
      )
    )
  if frm != 0:
    violations.append(
      _violation(
        "frm_changed", key, None, "frm is not the untouched static-rounding zero", expected=0, observed=frm
      )
    )
  if fcsr != 0x1:
    violations.append(
      _violation(
        "final_fcsr_mismatch" if fcsr in FINAL_FLAGS_VALUES else "final_fcsr_unexpected",
        key,
        None,
        "final fcsr is not fflags with frm zero",
        expected=0x1,
        observed=fcsr,
      )
    )
  composed = (frm << 5) | fflags
  if fcsr != composed:
    violations.append(
      _violation(
        "final_fcsr_inconsistent",
        key,
        None,
        "final fcsr is not frm<<5|fflags",
        expected=composed,
        observed=fcsr,
      )
    )
  sampled = entry.get("sampled_edge_ordinal")
  if sampled is not None:
    sampled = _uint(sampled, f"{_owner_label(*key)} drain edge")
  return {"fflags": fflags, "frm": frm, "fcsr": fcsr, "sampled_edge_ordinal": sampled}


def _verdict(codes: set[str]) -> str:
  if not codes:
    return "GENUINE"
  # Exactly one class of measured wrongness may earn the typed stale-read label: the software
  # CSR read stale on a stream whose deltas, clear, destinations and results are all correct.
  if codes == TYPED_CODES:
    return "STALE_READ"
  return "DEFECT"


def check_flags_clear(
  retirements: Sequence[tuple[int, NativeRetirement]],
  arch: dict[str, Any],
  *,
  owners: Sequence[dict[str, Any]],
) -> dict[str, Any]:
  """Return the T-06 witness of one directed FLAGSCLR execution, or reject the evidence.

  ``owners`` is the committed case's per-owner launch contract; the witness requires exactly
  those owners, 41 canonical words each, the ordered deltas/read/clear facts, and each owner's
  younger delta, ``frm`` unchanged, and the corresponding ``fcsr``. Only a coherent stale
  software read is ``STALE_READ``; a wrong final flags state or unrelated corruption is
  ``DEFECT``. Missing coverage raises ``FlagsIncomplete``; a wrong image or inconsistent
  evidence raises ``FlagsContradiction``.
  """
  canonical_owners = _owners(owners)
  arch_table = _arch_table(arch, canonical_owners)
  groups = _lane_rows(retirements, canonical_owners)
  violations: list[dict[str, Any]] = []
  rows = []
  for owner in canonical_owners:
    key = (owner["ctx_slot"], owner["ctx_generation"])
    _check_arch_launch(owner, arch_table[key])
    row = _check_owner(owner, groups[key], violations)
    row["final"] = _check_final(owner, arch_table[key], violations)
    gpr = arch_table[key].get("gpr")
    if isinstance(gpr, dict) and "x5" in gpr and _uint(gpr["x5"], f"{row['owner']} final x5") != 0x3F800001:
      violations.append(
        _violation(
          "terminal_rf_mismatch",
          (owner["ctx_slot"], owner["ctx_generation"]),
          None,
          "terminal x5 is not the directed image's last t0 value",
          expected=0x3F800001,
          observed=gpr["x5"],
        )
      )
    fpr = arch_table[key].get("fpr")
    if isinstance(fpr, dict):
      for name, expected in (("f0", 0x3F800001), ("f1", 0x3F800002)):
        if name in fpr and _uint(fpr[name], f"{row['owner']} final {name}") != expected:
          violations.append(
            _violation(
              "terminal_rf_mismatch",
              (owner["ctx_slot"], owner["ctx_generation"]),
              None,
              f"terminal {name} is not the directed image's value",
              expected=expected,
              observed=fpr[name],
            )
          )
    if isinstance(gpr, dict) and "x6" in gpr:
      observed = _uint(gpr["x6"], f"{row['owner']} final x6")
      if observed != row["second_csr_read"]["value"]:
        violations.append(
          _violation(
            "terminal_x6_mismatch",
            (owner["ctx_slot"], owner["ctx_generation"]),
            None,
            "terminal x6 is not the actually retired second csrr read",
            expected=row["second_csr_read"]["value"],
            observed=observed,
          )
        )
    rows.append(row)
  violations.sort(key=lambda v: (v["ctx_slot"], v["ctx_generation"], v["pc"] or -1, v["code"]))
  codes = {v["code"] for v in violations}
  return {
    "schema": SCHEMA,
    "verdict": _verdict(codes),
    "text_sha256": CANONICAL_TEXT_SHA256,
    "owners": sorted(rows, key=lambda row: (row["ctx_slot"], row["ctx_generation"])),
    "violations": violations,
    "violation_count": len(violations),
  }


def replay_flags_clear(
  directory: Path,
  report: dict[str, Any],
  *,
  owners: Sequence[dict[str, Any]],
  decode_arch: Callable[[bytes], dict[str, Any]],
) -> dict[str, Any]:
  """Recompute the sealed ordered-flags witness from the pinned raw bytes.

  ``report`` must carry the capture's ``flags_clear`` witness and the terminal pin of
  ``rtl/arch_raw.jsonl``. The raw architecture is hashed against that pin and decoded by
  ``decode_arch``; the retirement file is decoded against its receipt. Any difference from
  the sealed witness is a contradiction, and a capture without the witness is incomplete.
  """
  if not isinstance(report, dict):
    _fail("capture report is not an object", FlagsIncomplete)
  recorded = report.get("flags_clear")
  if not isinstance(recorded, dict):
    _fail("capture report has no sealed ordered-flags witness; recapture it", FlagsIncomplete)
  receipt = report.get("retire_records")
  if not isinstance(receipt, dict):
    _fail("capture report has no retirement stream receipt", FlagsIncomplete)
  pins = report.get("terminal_state_sha256")
  if not isinstance(pins, dict):
    _fail("capture report has no terminal state pins", FlagsIncomplete)
  pin = pins.get("rtl/arch_raw.jsonl")
  if not isinstance(pin, str):
    _fail("capture report does not pin the raw architectural probe", FlagsIncomplete)
  raw_path = directory / "rtl/arch_raw.jsonl"
  try:
    raw = raw_path.read_bytes()
  except OSError as exc:
    _fail(f"cannot read the sealed architectural probe: {exc}", FlagsIncomplete)
  if hashlib.sha256(raw).hexdigest() != pin:
    _fail("architectural probe does not match the sealed terminal pin")
  try:
    arch = decode_arch(raw)
  except Exception as exc:  # The authoritative decoder's rejection is a contradiction.
    _fail(f"architectural probe rejected: {exc}")
  try:
    lanes = read_retirements(directory / "retirements.jsonl", receipt=receipt)
  except OSError as exc:
    _fail(f"cannot read the sealed retirement stream: {exc}", FlagsIncomplete)
  except ValueError as exc:
    _fail(f"retirement stream rejected: {str(exc).removeprefix('T02: ')}")
  witness = check_flags_clear(lanes, arch, owners=owners)
  if witness != recorded:
    _fail("recomputed ordered-flags witness differs from the sealed capture report")
  return witness
