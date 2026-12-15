"""Check the authorized in-register BF16 expansion after the normal program and supply grades."""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_workloads_check import Rvv4kCase, _ensure_oracle_path
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from pipeline_validator.package.instruction_coverage import WIDEN_FORMS, decode_form

_LOAD = "vle16.v"
_EXTEND = "vzext.vf2"
_SHIFT = "vsll.vi"
_NARROW = "vfncvtbf16.f.f.w"
_STORE = "vse16.v"
_ADD = (_LOAD, _LOAD, _EXTEND, _EXTEND, _SHIFT, _SHIFT, "vfadd.vv", _NARROW, _STORE)
_RELU = (_LOAD, _EXTEND, _SHIFT, "vfmax.vv", _NARROW, _STORE)


def check_implementation(text: bytes, integer_widen: bool) -> None:
  """The requested experiment must match the loaded image before opening a handle."""
  forms = {decode_form(w) for (w,) in struct.iter_unpack("<I", text)}
  if WIDEN_FORMS.intersection(forms) != (WIDEN_FORMS if integer_widen else set()):
    raise CaptureError("input_error", "integer-widen selection differs from the loaded program")


def add_witness(stripes: int) -> dict[str, int]:
  return {
    _LOAD: 2 * stripes,
    _EXTEND: 2 * stripes,
    _SHIFT: 2 * stripes,
    "vfadd.vv": stripes,
    _NARROW: stripes,
    _STORE: stripes,
    "vle32.v": 0,
    "lhu": 0,
  }


def widened_add(case: Rvv4kCase) -> Rvv4kCase:
  return replace(case, witness=add_witness(case.n // 8))


def _read(beat: dict, size: int) -> bytes:
  mask = beat["mask"]
  first = (mask & -mask).bit_length() - 1
  if first < 0 or mask != ((1 << size) - 1) << first or beat["reply_mask"] != mask:
    fail(f"widen input byte coverage changed at {beat['reply_edge']}")
  return struct.pack("<8I", *beat["reply_data"])[first : first + size]


def _writeback(row: dict, first: int, flags: int, *, upper: int | None = None) -> None:
  # RetirementBuffer keeps the parent vd, but samples the lowest matching
  # write port on the completion edge. For m2 the low word of vd+1 (lane 4)
  # may win instead of vd. Neither sample certifies the other lanes.
  vd = (row["instruction"] >> 7) & 31
  sampled = row["scalar_data_low32"]
  if row["raw_debug_idx"] != 64 + vd or (sampled != first and sampled != upper):
    fail(f"widen register or low word mismatch at ctx{row['ctx_slot']} seq {row['op_seq']}")
  if row["fflags"] != flags or (flags and not row["flags_valid"]):
    fail(f"widen step flags mismatch at ctx{row['ctx_slot']} seq {row['op_seq']}")


def check_widened_stripes(
  passive: Path, facts: dict, cases: Mapping[int, Any], *, fused: bool
) -> dict[str, dict[str, int]]:
  """Replay each owner's stripes, starting only after the CU's proven post-WAIT zero load."""
  _ensure_oracle_path()
  import rvv_widen

  pattern = _RELU if fused else _ADD
  groups: dict[int, list[dict]] = {c: [] for c in cases}
  started = dict.fromkeys(cases, not fused)
  config = dict.fromkeys(cases, (0, 0))
  consumed = dict.fromkeys(cases, 0)
  drained = {c: hashlib.sha256() for c in cases}
  counts = {str(c): {"stripes": 0, "elements": 0, "arithmetic_flags": 0, "narrow_flags": 0} for c in cases}
  reads = {(v["ctx"], v["seq"]): v for v in facts["vectors"] if not v["write"]}
  for _, row in iter_retirements_raw(
    passive / "retirements.jsonl", first_edge=1, last_edge=facts["observation_edges"]
  ):
    ctx, word = row["ctx_slot"], row["instruction"]
    if (
      ctx not in cases
      or row["commits_frm"]
      or row["replace_fflags"]
      or row["vxsat"]
      or row["replace_vxsat"]
    ):
      fail("widen owner or rounding/flags configuration changed")
    form = decode_form(word)
    if form == "vsetivli":
      config[ctx] = (word >> 20, (word >> 15) & 31)
      continue
    if fused and form == "vle32.v":
      if started[ctx]:
        fail("extra FP32 work-area read in direct C path")
      started[ctx] = True
      continue
    if not started[ctx] or not form or not form.startswith("v"):
      continue
    group, case = groups[ctx], cases[ctx]
    output = case.outputs["Y"] if fused else case.expected_output_bytes
    offset = consumed[ctx]
    size = min(16, len(output) - offset)
    vtype = 0xCC8 if form in (_LOAD, _NARROW, _STORE) else 0xCD1
    if not size or pattern[len(group)] != form or config[ctx] != (vtype, size // 2):
      fail(f"widen instruction order or VL/VTYPE mismatch at ctx{ctx} seq {row['op_seq']}")
    group.append(row)
    if form != _STORE:
      continue
    operands = []
    sources = ("C",) if fused else ("X", "B")
    for i, name in enumerate(sources):
      load = group[i]
      beat = reads.get((ctx, load["op_seq"]))
      if beat is None:
        fail("missing physical BF16 input")
      data = _read(beat, size)
      if fused:
        drained[ctx].update(data)
      elif data != case.input_bytes[name][offset : offset + size]:
        fail(f"widened {name} differs from the input at ctx{ctx} byte {offset}")
      lanes = struct.unpack(f"<{size // 2}H", data)
      _writeback(load, int.from_bytes(data[:4], "little"), 0)
      upper = lanes[4] if len(lanes) > 4 else None
      _writeback(group[len(sources) + i], lanes[0], 0, upper=upper)
      _writeback(
        group[2 * len(sources) + i],
        rvv_widen.expand(lanes[0]),
        0,
        upper=None if upper is None else rvv_widen.expand(upper),
      )
      operands.append(lanes)
    result = rvv_widen.stripe("relu" if fused else "add", *operands, vl=size // 2)
    expected = struct.pack(f"<{size // 2}H", *result.output)
    _writeback(
      group[-3],
      result.arithmetic[0],
      result.arithmetic_flags,
      upper=result.arithmetic[4] if len(result.arithmetic) > 4 else None,
    )
    _writeback(group[-2], int.from_bytes(expected[:4], "little"), result.narrow_flags)
    if expected != output[offset : offset + size]:
      fail(f"integer expansion changed output at ctx{ctx} byte {offset}")
    metrics = counts[str(ctx)]
    metrics["stripes"] += 1
    metrics["elements"] += size // 2
    metrics["arithmetic_flags"] |= result.arithmetic_flags
    metrics["narrow_flags"] |= result.narrow_flags
    consumed[ctx] += size
    group.clear()
  for ctx, case in cases.items():
    size = len(case.outputs["Y"] if fused else case.expected_output_bytes)
    if groups[ctx] or consumed[ctx] != size or (fused and drained[ctx].hexdigest() != case.drain_sha256):
      fail(f"incomplete expansion or incorrect rounded C at ctx{ctx}")
  return counts
