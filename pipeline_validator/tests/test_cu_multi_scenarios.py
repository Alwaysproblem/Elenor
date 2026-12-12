"""Independent per-cell checks for multi-instance CU Task and chain pins."""

from __future__ import annotations

import hashlib
import struct
import sys
from pathlib import Path

import pytest
import yaml

VERIFICATION = Path(__file__).resolve().parents[2] / "hardware/coral_nexus/verification"
SCENARIO = VERIFICATION / "scenarios/cu_multi_oracle.yaml"
ORACLE = VERIFICATION / "oracle"
if str(ORACLE) not in sys.path:
  sys.path.insert(0, str(ORACLE))

import cu_scenarios as cu  # noqa: E402
import oracle_main  # noqa: E402
from bitwise_scalar import FLAG_NV, FLAG_NX, FLAG_OF  # noqa: E402
from bitwise_vme_matmul import vtfmm_cell  # noqa: E402


def _cell(a: tuple[int, ...], b: tuple[int, ...], r: int, c: int, k: int) -> tuple[int, int]:
  acc = flags = 0
  for start in range(0, k, 2):
    pairs = [(a[i * 16 + r], b[i * 16 + c]) for i in (start, start + 1)]
    step = vtfmm_cell(acc, pairs, tk=2)
    acc = step.bits
    flags |= step.fflags_delta
  return acc, flags


def _verify_chain(case: cu.CuCase, chain: int, *, last_tn: int, exception: int) -> bytes:
  # Decode the actual public K-major blobs. A tail drops two products per
  # masked column, not any C or Y bytes. No tile-mask or RVV replay.
  assert case.chain_last_tn[chain] == last_tn
  a, b = (struct.unpack_from("<512H", case.inputs[key], chain * 1024) for key in ("A", "B"))
  y = struct.unpack_from("<256H", case.outputs["Y"], chain * 512)
  drain = []
  pairs = vme_flags = rvv_flags = 0
  for r in range(16):
    for c in range(16):
      k = 30 if c >= last_tn else 32
      pairs += k
      acc, flags = _cell(a, b, r, c, k)
      vme_flags |= flags
      # The two directed special results survive the drain. Only the qNaN
      # is replaced by +0 by vfmax; the overflow must reach Y as +Inf.
      if exception == FLAG_NV and c == 12:
        assert (acc, flags) == (0x7FC00000, FLAG_NV)
        narrowed = 0x7FC0
      elif exception == FLAG_OF and (r, c) == (1, 1):
        assert (a[1], b[1]) == (0x7F7F, 0x7F7F)
        assert _cell(a, b, r, c, 2) == (0x7F800000, FLAG_OF)
        assert (acc, flags) == (0x7F800000, FLAG_OF)
        narrowed = 0x7F80
      else:
        assert flags == 0
        assert (acc >> 23) & 255 != 255
        if acc & 0xFFFF:
          rvv_flags |= FLAG_NX
        narrowed = (acc + 0x7FFF + ((acc >> 16) & 1)) >> 16
      drain.append(narrowed)
      expected = 0 if narrowed & 0x8000 or narrowed == 0x7FC0 else narrowed
      assert y[r * 16 + c] == expected
  assert tuple(drain) != y and any(y)
  assert case.chain_pairs[chain] == pairs
  assert (case.chain_vme_flags[chain], case.chain_rvv_flags[chain]) == (vme_flags, rvv_flags)
  assert (vme_flags, rvv_flags) == (exception, FLAG_NX if exception == FLAG_NV else 0)
  if last_tn < 16:
    assert y[last_tn - 1 : last_tn + 1] == (0x4200, 0x41F0)  # 32 and the undisturbed prefix 30
    for col in range(last_tn, 16):
      assert _cell(a, b, 0, col, 32) == (0x7FC00000, FLAG_NV)  # ignoring TN would be visible
  return struct.pack("<256H", *drain)


def test_same_program_distinct_task_data_and_flag_ledgers() -> None:
  first, second = (cu.load_task_case(SCENARIO, "cu_pair_task", ctx) for ctx in (0, 1))
  assert first.inputs["A"] != second.inputs["A"] and first.inputs["B"] != second.inputs["B"]
  assert first.outputs["Y"] != second.outputs["Y"]
  for ctx, case in enumerate((first, second)):
    drain = _verify_chain(case, 0, last_tn=16, exception=FLAG_NV if ctx == 0 else FLAG_OF)
    assert case.drain_sha256 == hashlib.sha256(drain).hexdigest()
    assert case.chain_pairs == (case.pairs,) == (8192,)
    assert (case.vme_flags, case.rvv_flags) == (case.chain_vme_flags[0], case.chain_rvv_flags[0])


def test_independent_mt0_chains_and_poisoned_final_tn() -> None:
  case = cu.load_task_case(SCENARIO, "cu_dual_chain", 0)
  for key in ("A", "B"):
    assert len(case.inputs[key]) == 2048 and case.inputs[key][:1024] != case.inputs[key][1024:]
  assert len(case.outputs["Y"]) == 1024 and case.outputs["Y"][:512] != case.outputs["Y"][512:]
  first = _verify_chain(case, 0, last_tn=16, exception=FLAG_NV)
  second = _verify_chain(case, 1, last_tn=12, exception=FLAG_OF)
  assert case.drain_sha256 == hashlib.sha256(first + second).hexdigest()
  assert (case.pairs, case.chain_pairs, case.chain_last_tn) == (16256, (8192, 8064), (16, 12))
  assert (case.vme_flags, case.rvv_flags) == (FLAG_NV | FLAG_OF, FLAG_NX)


def test_pipeline_reused_half_has_distinct_operands_results_and_masks() -> None:
  case = cu.load_task_case(SCENARIO, "cu_pipeline3", 0)
  for blob, size in ((case.inputs["A"], 1024), (case.inputs["B"], 1024), (case.outputs["Y"], 512)):
    assert len(blob) == 3 * size
    assert len({blob[i : i + size] for i in range(0, len(blob), size)}) == 3
  drains = (
    _verify_chain(case, 0, last_tn=16, exception=FLAG_NV),
    _verify_chain(case, 1, last_tn=12, exception=FLAG_OF),
    _verify_chain(case, 2, last_tn=8, exception=0),
  )
  assert case.drain_sha256 == hashlib.sha256(b"".join(drains)).hexdigest()
  assert (case.blocks, case.pairs, case.chain_pairs) == (3, 24192, (8192, 8064, 7936))
  assert (case.vme_flags, case.rvv_flags) == (FLAG_NV | FLAG_OF, FLAG_NX)


def test_reject_wrong_owner_and_cross_corpus_pins() -> None:
  with pytest.raises(ValueError, match="unknown CU oracle case"):
    cu.load_task_case(SCENARIO, "cu_dual_chain", 1)
  with pytest.raises(ValueError, match="invalid CU Context"):
    cu.load_task_case(SCENARIO, "cu_pair_task", True)
  with pytest.raises(ValueError, match="CU oracle pin mismatch"):
    cu.load_task_case(SCENARIO.with_name("cu_oracle.yaml"), "cu_pair_task", 0)


def test_cli_regeneration_and_detecting_reassigned_results(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  path = tmp_path / "tasks.yaml"
  monkeypatch.setattr(sys, "argv", ["oracle_main.py", "cu", "--tasks", "--scenario", str(path), "--write"])
  assert oracle_main.main() == 0
  assert path.read_bytes() == SCENARIO.read_bytes()
  original = path.read_text()
  document = yaml.safe_load(original)
  cases = document["cases"]
  # Replace bytes AND digest with the other valid role's answer.
  cases["cu_pair_task.ctx0"]["expect"]["outputs"] = cases["cu_pair_task.ctx1"]["expect"]["outputs"]
  path.write_text(yaml.safe_dump(document))
  with pytest.raises(ValueError, match=r"cu_pair_task\.ctx0\.expect\.outputs\.Y"):
    cu.load_task_case(path, "cu_pair_task", 0)
  document = yaml.safe_load(original)
  chains = document["cases"]["cu_dual_chain.ctx0"]["chains"]
  # Swapping NV and OF between chains preserves the aggregate Task flags.
  chains["chain0"]["vme_flags"], chains["chain1"]["vme_flags"] = FLAG_OF, FLAG_NV
  path.write_text(yaml.safe_dump(document))
  with pytest.raises(ValueError, match=r"cu_dual_chain\.ctx0\.chains\.chain0\.vme_flags"):
    cu.load_task_case(path, "cu_dual_chain", 0)
