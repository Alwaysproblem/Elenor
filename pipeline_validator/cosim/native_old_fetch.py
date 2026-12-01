"""T-07: fetch-redirect old-epoch rejection witness (``K-SCALAR-REDIRECT``).

The directed ``nativescalar_fetch_redirect.S`` image has 72 words (288 bytes) with ONE forward
conditional branch at offset ``0x10`` (``beq t0, t1, redirect_taken`` -> ``0x9c``) and two
acyclic epilogues:

* taken path (input lane 0 == 1): ``0x00..0x10`` then ``0x9c..0x11c`` (38 retire records; none of
  the 34 fall-through words ``0x14..0x98`` may retire);
* not-taken path (input lane 0 != 1): ``0x00..0x98`` straight-line with zero redirects (39 retire
  records; every fall-through word ``0x14..0x70`` and its epilogue retire intact).

When a redirecting Context fails to drop old-epoch prefetched lines after ``beq`` at ``0x10``,
authentic fall-through words from ``0x14..0x98`` appear in that Context's native retirement stream
(``old_epoch_fallthrough_retired``), while the peer Context's straight-line 39-record stream stays
unchanged. Any missing owner, corrupted prefix, foreign word, peer corruption, or sealed report
mismatch fails closed.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Never

from .abi import NativeRetirement
from .native_store_completion import read_retirements

SCHEMA = "cn_native_old_fetch_witness/v1"
OLD_FETCH_FAILURE = "old_fetch: stale old-epoch fetch instructions retired after redirect"
IMAGE_WORDS = 72
BRANCH_INDEX = 4  # 0x10
TAKEN_TARGET_INDEX = 39  # 0x9c
TAKEN_RETIRE_RECORDS = 38
NOT_TAKEN_RETIRE_RECORDS = 39
FALLTHROUGH_INDICES = frozenset(range(BRANCH_INDEX + 1, TAKEN_TARGET_INDEX))
TYPED_CODES = frozenset({"old_epoch_fallthrough_retired"})


class OldFetchEvidence(ValueError):
  """Base class: evidence offered for the old-fetch witness is not usable."""


class OldFetchIncomplete(OldFetchEvidence):
  """The capture does not cover the canonical directed redirect retirement."""


class OldFetchContradiction(OldFetchEvidence):
  """The evidence is self-inconsistent or does not match the authentic image/case."""


def _fail(what: str, cls: type[OldFetchEvidence] = OldFetchContradiction) -> Never:
  raise cls(f"old_fetch: {what}")


def _uint(value: object, what: str, cls: type[OldFetchEvidence] = OldFetchContradiction) -> int:
  if type(value) is not int or not 0 <= value < 2**32:
    _fail(f"{what} is not an unsigned 32-bit decimal integer", cls)
  return value


def _owner_label(ctx_slot: int, generation: int) -> str:
  return f"ctx{ctx_slot}_gen{generation}"


def _decode_beq_offset(word: int) -> int | None:
  if (word & 0x7F) != 0x63 or ((word >> 12) & 7) != 0:
    return None
  raw = (
    (((word >> 31) & 1) << 12)
    | (((word >> 7) & 1) << 11)
    | (((word >> 25) & 0x3F) << 5)
    | (((word >> 8) & 0xF) << 1)
  )
  return raw - (1 << 13) if raw & (1 << 12) else raw


def _owner_text(item: dict[str, Any], index: int) -> tuple[tuple[int, ...], str]:
  raw = item.get("text")
  if not isinstance(raw, bytes):
    _fail(f"owner {index} has no authenticated program text", OldFetchIncomplete)
  if len(raw) != 4 * IMAGE_WORDS:
    _fail(
      f"owner {index} text is {len(raw)} bytes, not the canonical {4 * IMAGE_WORDS}-byte REDIRECT image"
    )
  words = struct.unpack(f"<{IMAGE_WORDS}I", raw)
  beq_off = _decode_beq_offset(words[BRANCH_INDEX])
  expected_off = 4 * (TAKEN_TARGET_INDEX - BRANCH_INDEX)
  if beq_off != expected_off:
    _fail(f"owner {index} word {BRANCH_INDEX} is not a forward beq to +{expected_off:#x} (got {beq_off!r})")
  return words, hashlib.sha256(raw).hexdigest()


def _owners(owners: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  if not isinstance(owners, Sequence) or isinstance(owners, (str, bytes)) or not owners:
    _fail("the canonical owner contract is missing", OldFetchIncomplete)
  rows: list[dict[str, Any]] = []
  for index, item in enumerate(owners):
    if not isinstance(item, dict):
      _fail(f"owner contract {index} is not an object")
    try:
      ctx = item["ctx_slot"]
      generation = item["ctx_generation"]
      first = item["first_op_seq"]
      count = item["retire_records"]
    except KeyError as exc:
      _fail(f"owner contract {index} lacks {exc.args[0]}", OldFetchIncomplete)
    ctx = _uint(ctx, f"owner contract {index}.ctx_slot")
    generation = _uint(generation, f"owner contract {index}.ctx_generation")
    first = _uint(first, f"owner contract {index}.first_op_seq")
    count = _uint(count, f"owner contract {index}.retire_records")
    if count not in (TAKEN_RETIRE_RECORDS, NOT_TAKEN_RETIRE_RECORDS):
      _fail(
        f"owner contract {index} declares {count} records, not {TAKEN_RETIRE_RECORDS} (taken) "
        f"or {NOT_TAKEN_RETIRE_RECORDS} (not_taken)"
      )
    base = _uint(item.get("text_base"), f"owner {index} authenticated text_base", OldFetchIncomplete)
    if base % 4:
      _fail(f"owner contract {index}.text_base {base:#x} is not 4-byte aligned")
    words, text_sha = _owner_text(item, index)
    rows.append(
      {
        "ctx_slot": ctx,
        "ctx_generation": generation,
        "first_op_seq": first,
        "retire_records": count,
        "path": "taken" if count == TAKEN_RETIRE_RECORDS else "not_taken",
        "text_base": base,
        "text_words": words,
        "text_sha256": text_sha,
      }
    )
  keys = {(row["ctx_slot"], row["ctx_generation"]) for row in rows}
  if len(keys) != len(rows):
    _fail("the canonical owner contract repeats an owner")
  slots = sorted(row["ctx_slot"] for row in rows)
  if slots not in ([0], [0, 1]):
    _fail(f"the canonical directed redirect case is C1 (ctx 0) or C2 (ctx 0+1), not slots {slots}")
  by_slot = {row["ctx_slot"]: row for row in rows}
  if by_slot[0]["path"] != "taken":
    _fail("ctx 0 must be the redirecting (taken) owner")
  if 1 in by_slot and by_slot[1]["path"] != "not_taken":
    _fail("ctx 1 must be the straight-line (not_taken) peer owner")
  return rows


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
    key = (lane.field("ctx_slot"), lane.field("ctx_generation"))
    if key not in wanted:
      _fail(f"retirement {position} belongs to unexpected owner {_owner_label(*key)}")
    groups.setdefault(key, []).append(lane)
  missing = wanted - groups.keys()
  if missing:
    _fail(
      "retirement stream lacks owners " + ", ".join(sorted(_owner_label(*key) for key in missing)),
      OldFetchIncomplete,
    )
  return groups


def _check_not_taken(
  row: dict[str, Any], lanes: list[NativeRetirement]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  ctx, gen, first, base = row["ctx_slot"], row["ctx_generation"], row["first_op_seq"], row["text_base"]
  words: tuple[int, ...] = row["text_words"]
  expected_indices = list(range(0, NOT_TAKEN_RETIRE_RECORDS))
  violations: list[dict[str, Any]] = []
  if len(lanes) != len(expected_indices):
    violations.append(
      {
        "code": "peer_fetch_corrupted",
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "detail": f"expected {len(expected_indices)} straight-line peer retirements, got {len(lanes)}",
      }
    )
  else:
    for idx, lane in enumerate(lanes):
      seq = first + idx
      exp_pc = base + 4 * expected_indices[idx]
      exp_word = words[expected_indices[idx]]
      if (
        lane.field("op_seq") != seq
        or lane.field("pc") != exp_pc
        or lane.field("instruction") != exp_word
        or lane.field("trap") != 0
      ):
        violations.append(
          {
            "code": "peer_fetch_corrupted",
            "ctx_slot": ctx,
            "ctx_generation": gen,
            "record_index": idx,
            "op_seq": lane.field("op_seq"),
            "expected_pc": exp_pc,
            "observed_pc": lane.field("pc"),
          }
        )
        break
  summary = {
    "ctx_slot": ctx,
    "ctx_generation": gen,
    "owner": _owner_label(ctx, gen),
    "path": "not_taken",
    "text_base": base,
    "text_sha256": row["text_sha256"],
    "expected_retire_records": NOT_TAKEN_RETIRE_RECORDS,
    "retired_records": len(lanes),
    "fallthrough_retired": sum(
      1
      for lane in lanes
      if base <= lane.field("pc") < base + 4 * IMAGE_WORDS
      and (lane.field("pc") - base) % 4 == 0
      and ((lane.field("pc") - base) // 4) in FALLTHROUGH_INDICES
    ),
    "intact": not violations,
  }
  return summary, violations


def _check_taken(
  row: dict[str, Any], lanes: list[NativeRetirement]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  ctx, gen, first, base = row["ctx_slot"], row["ctx_generation"], row["first_op_seq"], row["text_base"]
  words: tuple[int, ...] = row["text_words"]
  expected_indices = list(range(0, BRANCH_INDEX + 1)) + list(range(TAKEN_TARGET_INDEX, IMAGE_WORDS))
  violations: list[dict[str, Any]] = []

  # Verify contiguous op_seq and valid non-trapping image instructions across every record.
  prefix_ok = len(lanes) >= BRANCH_INDEX + 1
  if prefix_ok:
    for idx in range(BRANCH_INDEX + 1):
      lane = lanes[idx]
      if (
        lane.field("op_seq") != first + idx
        or lane.field("pc") != base + 4 * idx
        or lane.field("instruction") != words[idx]
        or lane.field("trap") != 0
      ):
        prefix_ok = False
        break

  fallthrough_records: list[dict[str, int]] = []
  all_image_words_ok = True
  for idx, lane in enumerate(lanes):
    if lane.field("op_seq") != first + idx or lane.field("trap") != 0:
      all_image_words_ok = False
      break
    pc = lane.field("pc")
    if pc < base or pc >= base + 4 * IMAGE_WORDS or (pc - base) % 4 != 0:
      all_image_words_ok = False
      break
    word_idx = (pc - base) // 4
    if lane.field("instruction") != words[word_idx]:
      all_image_words_ok = False
      break
    if idx > BRANCH_INDEX and word_idx in FALLTHROUGH_INDICES:
      fallthrough_records.append(
        {
          "record_index": idx,
          "op_seq": lane.field("op_seq"),
          "pc": pc,
          "word": lane.field("instruction"),
          "word_index": word_idx,
        }
      )

  exact_taken = (
    all_image_words_ok
    and len(lanes) == len(expected_indices)
    and all(
      lanes[idx].field("pc") == base + 4 * expected_indices[idx] for idx in range(len(expected_indices))
    )
  )

  if not exact_taken:
    if not prefix_ok:
      violations.append(
        {
          "code": "prefix_corrupted",
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "detail": "redirect prefix 0x00..0x10 did not retire intact",
        }
      )
    elif (
      all_image_words_ok
      and fallthrough_records
      and fallthrough_records[0]["record_index"] == BRANCH_INDEX + 1
    ):
      lead = fallthrough_records[0]
      violations.append(
        {
          "code": "old_epoch_fallthrough_retired",
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "record_index": lead["record_index"],
          "op_seq": lead["op_seq"],
          "expected_pc": base + 4 * TAKEN_TARGET_INDEX,
          "observed_pc": lead["pc"],
          "observed_word": lead["word"],
          "fallthrough_count": len(fallthrough_records),
          "fallthrough_pcs": [rec["pc"] for rec in fallthrough_records],
          "retired_count": len(lanes),
          "expected_count": TAKEN_RETIRE_RECORDS,
        }
      )
    else:
      violations.append(
        {
          "code": "taken_stream_corrupted",
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "retired_count": len(lanes),
          "expected_count": TAKEN_RETIRE_RECORDS,
          "fallthrough_count": len(fallthrough_records),
        }
      )

  summary = {
    "ctx_slot": ctx,
    "ctx_generation": gen,
    "owner": _owner_label(ctx, gen),
    "path": "taken",
    "text_base": base,
    "text_sha256": row["text_sha256"],
    "branch_pc": base + 4 * BRANCH_INDEX,
    "target_pc": base + 4 * TAKEN_TARGET_INDEX,
    "expected_retire_records": TAKEN_RETIRE_RECORDS,
    "retired_records": len(lanes),
    "fallthrough_retired": len(fallthrough_records),
    "fallthrough_pcs": [rec["pc"] for rec in fallthrough_records],
    "intact": exact_taken,
  }
  return summary, violations


def check_old_fetch(
  retirements: Sequence[tuple[int, NativeRetirement]], *, owners: Sequence[dict[str, Any]]
) -> dict[str, Any]:
  """Verify the directed fetch-redirect retirement stream against the authenticated REDIRECT image."""
  expected = _owners(owners)
  groups = _lane_rows(retirements, expected)
  summaries: list[dict[str, Any]] = []
  violations: list[dict[str, Any]] = []
  for row in expected:
    key = (row["ctx_slot"], row["ctx_generation"])
    lanes = groups[key]
    if row["path"] == "taken":
      summary, found = _check_taken(row, lanes)
    else:
      summary, found = _check_not_taken(row, lanes)
    summaries.append(summary)
    violations.extend(found)
  codes = {v["code"] for v in violations}
  if not violations:
    verdict = "GENUINE"
  elif codes == TYPED_CODES:
    verdict = "OLD_EPOCH_ACCEPTED"
  else:
    verdict = "CORRUPTED"
  return {
    "schema": SCHEMA,
    "verdict": verdict,
    "owners": summaries,
    "violations": violations,
    "violation_count": len(violations),
  }


def replay_old_fetch(
  directory: Path, report: dict[str, Any], *, owners: Sequence[dict[str, Any]]
) -> dict[str, Any]:
  """Re-verify the sealed capture's ``old_fetch`` witness from raw ``retirements.jsonl``."""
  recorded = report.get("old_fetch")
  if not isinstance(recorded, dict) or recorded.get("schema") != SCHEMA:
    _fail("capture report lacks an old_fetch witness", OldFetchIncomplete)
  retire_path = directory / "retirements.jsonl"
  if not retire_path.is_file():
    _fail("missing raw retirements.jsonl", OldFetchIncomplete)
  lanes = read_retirements(retire_path)
  witness = check_old_fetch(lanes, owners=owners)
  if witness != recorded:
    _fail("sealed report old_fetch witness differs from raw retirement replay")
  return witness
