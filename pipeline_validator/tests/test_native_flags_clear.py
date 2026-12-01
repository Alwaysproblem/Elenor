"""A stale F-class CSR read is neither an incorrect FP delta nor a missing FLAGSCLR image."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.unit.w2.test_w2_c041_native_loop import RTL_SMOKE
from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_flags_clear import (
  FlagsContradiction,
  FlagsIncomplete,
  check_flags_clear,
)

# Five linked instructions between ADD7's clearing write and the output phase. Test input is
# independent of the production witness. Both owners execute the same text at DIFFERENT VAs.
YOUNGER = (
  (0x3F8002B7, 5, 0x3F800000),
  (0x00128293, 5, 0x3F800001),
  (0xF0028053, 32, 0x3F800001),
  (0x100000D3, 33, 0x3F800002),
  (0x00102373, 6, 1),
)


def _inputs():
  owners = [
    {"ctx_slot": c, "slot": slot, "ctx_generation": 0, "first_op_seq": 0, "retire_records": 41}
    for c, slot in enumerate(("A", "B"))
  ]
  arch = {"schema": "cn_native_arch_dump/v1", "owners": []}
  retired = []
  words = [[nz.get(i, 0) for i in range(16)] for _, _, nz in RTL_SMOKE]
  extra = []
  for i, (op, rd, val) in enumerate(YOUNGER):
    row = [0] * 16
    row[5:8] = [op, rd, val]
    if i == 3:
      row[9:11] = [1, 1]
    extra.append(row)
  words[31:31] = extra
  for c in (0, 1):
    base = c * 4096
    owners[c].update(text_base=base, text=b"".join(row[5].to_bytes(4, "little") for row in words))
    arch["owners"].append(
      {
        "tile": 0,
        "ctx_slot": c,
        "ctx_generation": 0,
        "launch": {"pc": base, "first_owner_op_seq": 0},
        "sampled_edge_ordinal": 110,
        "csrs": {"fcsr": 1, "fflags": 1, "frm": 0},
        "gpr": {"x6": 1},
      }
    )
    for seq, reference in enumerate(words):
      row = reference.copy()
      row[:5] = [c, 0, seq, 0, base + 4 * seq]
      retired.append((0, NativeRetirement(c * 8, 10 + seq * 2, tuple(row))))
  retired.sort(key=lambda rec: (rec[1].edge_ordinal, rec[1].lane))
  return owners, arch, retired


def _change(lanes, ctx, seq, **update):
  for i, (tile, lane) in enumerate(lanes):
    if (lane.field("ctx_slot"), lane.field("op_seq")) == (ctx, seq):
      words = list(lane.words)
      for offset, val in update.items():
        words[int(offset.removeprefix("w"))] = val
      lanes[i] = (tile, NativeRetirement(lane.lane, lane.edge_ordinal, tuple(words)))
      return
  raise AssertionError((ctx, seq))


def test_relocated_peer_read_is_attributed_to_its_actual_owner_and_pc():
  owners, arch, retired = _inputs()
  assert check_flags_clear(retired, arch, owners=owners)["verdict"] == "GENUINE"
  _change(retired, 1, 29, w7=0)  # A still observes 3. B's final value still correctly equals 1.
  red = check_flags_clear(retired, arch, owners=owners)
  assert red["verdict"] == "STALE_READ"
  assert [(r["ctx_slot"], r["pc"], r["expected"], r["observed"]) for r in red["violations"]] == [
    (1, 0x1074, 3, 0)
  ]
  _change(retired, 1, 29, w7=7)  # Neither older nor younger writer can set this bit.
  assert check_flags_clear(retired, arch, owners=owners)["verdict"] == "DEFECT"


@pytest.mark.parametrize(
  "fault",
  [
    "missing_clear",
    "wrong_delta",
    "late_replace",
    "unrelated_frm",
    "unrelated_fflags",
    "wrong_result",
    "unrelated_rf_index",
  ],
)
def test_flags_interlock_cannot_take_credit_for_an_unrelated_retirement_defect(fault):
  owners, arch, lanes = _inputs()
  _change(lanes, 0, 29, w7=0)
  if fault == "missing_clear":
    _change(lanes, 0, 30, w12=0)
  elif fault == "wrong_delta":
    _change(lanes, 0, 34, w10=3)
  elif fault == "late_replace":
    _change(lanes, 0, 34, w12=1)
  elif fault == "unrelated_frm":
    arch["owners"][1]["csrs"].update(frm=1, fcsr=33)
  elif fault == "unrelated_fflags":
    _change(lanes, 0, 25, w9=1, w10=1)
  elif fault == "wrong_result":
    _change(lanes, 0, 34, w7=0x3F800001)
  else:
    _change(lanes, 0, 29, w6=9)
  assert check_flags_clear(lanes, arch, owners=owners)["verdict"] == "DEFECT"


@pytest.mark.parametrize(
  "fault",
  [
    "truncated",
    "shift_b_to_a",
    "shift_retire_and_launch",
    "foreign_generation",
    "foreign_word",
    "duplicate",
    "wrong_launch",
  ],
)
def test_missing_or_substituted_owner_never_proves_the_mutation(fault):
  owners, arch, lanes = _inputs()
  if fault == "truncated":
    lanes = [rec for rec in lanes if rec[1].field("op_seq") < 36]
  elif fault in ("shift_b_to_a", "shift_retire_and_launch"):
    for k in range(41):
      _change(lanes, 1, k, w4=k * 4)
    if fault == "shift_retire_and_launch":
      arch["owners"][1]["launch"]["pc"] = 0
  elif fault == "foreign_generation":
    _change(lanes, 1, 29, w1=1)
  elif fault == "foreign_word":
    _change(lanes, 0, 34, w5=0x00000013)
  elif fault == "duplicate":
    lanes.append(lanes[-1])
  else:
    arch["owners"][0]["launch"]["pc"] = 4096
  with pytest.raises(FlagsIncomplete if fault == "truncated" else FlagsContradiction):
    check_flags_clear(lanes, arch, owners=owners)


@pytest.mark.parametrize("defect", ["missing_peer", "duplicate", "wrong_seq", "wrong_x6", "invented_csr"])
def test_oracle_must_observe_every_stale_read_and_only_its_consequences(defect):
  from hardware.coral_nexus.verification import g2_native_gate as gate

  owners, arch, lanes = _inputs()
  for c in (0, 1):
    _change(lanes, c, 29, w7=0)
  _change(lanes, 1, 35, w7=0)
  arch["owners"][1]["gpr"]["x6"] = 0
  w = check_flags_clear(lanes, arch, owners=owners)
  diffs = [
    {
      "grade": "FAIL",
      "owner": f"ctx{ctx}_gen0",
      "kind": "RECORD_FIELD_MISMATCH",
      "field": "scalar_data_low32",
      "writeback": {"class": "gpr", "register": "x6"},
      "op_seq": seq,
      "record": seq,
      "pc": f"0x{ctx * 4096 + 4 * seq:08x}",
      "expected": f"0x{want:08x}",
      "observed": "0x00000000",
    }
    for ctx, seq, want in ((0, 29, 3), (1, 29, 3), (1, 35, 1))
  ]
  diffs.append(
    {
      "grade": "FAIL",
      "owner": "ctx1_gen0",
      "kind": "GPR_MISMATCH",
      "register": "x6",
      "expected": 1,
      "observed": 0,
    }
  )
  oracle = {
    "owners": [{"owner": {"owner": f"ctx{c}_gen0"}, "status": "FAIL"} for c in (0, 1)],
    "diffs": diffs,
  }
  gate._flags_diff_link("ordered_flags", w, oracle)
  if defect == "missing_peer":
    del diffs[0]
  elif defect == "duplicate":
    diffs[0] = dict(diffs[1])
  elif defect == "wrong_seq":
    diffs[1]["op_seq"] += 1
  elif defect == "wrong_x6":
    diffs[-1]["observed"] = 3
  else:
    diffs.append({**diffs[-1], "kind": "CSR_MISMATCH", "csr": "fflags"})
  with pytest.raises(gate.Rejected):
    gate._flags_diff_link("ordered_flags", w, oracle)
