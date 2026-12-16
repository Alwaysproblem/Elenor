"""Small edge controls for the T043 physical join (not performance observations)."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_fused3_overlap import _require_release, _Timing
from hardware.coral_nexus.verification.checkers.rvv_at06_check import FALU_CMP
from hardware.coral_nexus.verification.contracts.cu_perf_work_v2 import Route


def _relu(timing: _Timing, *, form: str = "vfmax.vv", mask: int = 0xFFFF) -> None:
  timing.wait.update(op_seq=6, retire_edge=11)
  paired = [
    {
      "ctx_slot": 0,
      "ctx_generation": timing.generation,
      "op_seq": 8,
      "unit": i,
      "rob_entry": 3 + i,
      "uop_idx": i,
      "last_uop": i,
      "uop_type": FALU_CMP,
      "issue_edge": 18,
      "return_edge": 22,
      "active_byte_mask": mask,
      "sew": 2,
      "active_elems": mask.bit_count() // 4,
      "form": form,
      "retire_edge": 25,
    }
    for i in range(2)
  ]
  lines = {("issue", 18, 0): 7, ("issue", 18, 1): 8, ("return", 22, 0): 9, ("return", 22, 1): 10}
  timing.add_relu((0, timing.generation, 8), paired, {"pc": 144, "retire_line": 93}, lines)


def _mac(
  timing: _Timing,
  edge: int,
  *,
  chain: int = 1,
  generation: int = 1,
  mask: int = (1 << 64) - 1,
  rob: int = 3,
) -> None:
  route = Route((0, 0, generation, 0, 0, 1, 0, 0), 14, chain, 2, 2, chain % 2)
  tag = (generation << 45) | (9 << 13)
  parent = {"tag": tag | (3 << 1), "e2_edge": 12, "e2_line": 35, "retire_edge": 30}
  pe = {
    "tag": tag | (rob << 1),
    "stage": "bf16_pe_accept",
    "pe_block": 2,
    "strip": 1,
    "mask": mask,
    "valid_lanes": mask.bit_count() // 2,
  }
  timing.add_mac(route, pe, edge, 2 + 3 * (edge - 1) + route.instance, parent)


@pytest.mark.parametrize("chain", [0, 1])
def test_exact_common_issue_and_accept(chain: int) -> None:
  left, right = _Timing(1, chain), _Timing(1, chain + 1)
  _relu(left)
  _mac(right, 18, chain=chain + 1)
  result = left.intersect(right)
  assert result["edges"] == [18] and result["count"] == 1  # two valid uops, one physical edge
  (witness,) = result["witnesses"]
  assert witness["relu"]["issue_line"] == 7 and witness["relu"]["return_line"] == 9
  assert witness["mac"]["line"] == 55 and witness["mac"]["phase_generation"] == 14
  assert witness["mac"]["logical_chain"] == chain + 1
  assert witness["mac"]["instance"] == 2


def test_adjacent_edges_and_return_or_retirement_do_not_overlap() -> None:
  left, right, other = _Timing(1, 0), _Timing(1, 1), _Timing(1, 2)
  _relu(left)
  for edge in (17, 19, 22, 25):
    _mac(right, edge)
  _mac(other, 18, chain=2)
  assert left.intersect(right) == {"edges": [], "count": 0, "witnesses": []}
  with pytest.raises(CaptureError, match="input_error: expected adjacent chains"):
    left.intersect(other)


def test_no_prime_to_measurement_stitching() -> None:
  prime, measured = _Timing(0, 0), _Timing(1, 1)
  _relu(prime)
  _mac(measured, 18)
  with pytest.raises(CaptureError, match="input_error: expected adjacent chains"):
    prime.intersect(measured)


@pytest.mark.parametrize(
  "change", [{"chain": 2}, {"generation": 0}, {"rob": 4}, {"mask": 0}, {"mask": (1 << 62) - 1}]
)
def test_reject_wrong_chain_generation_rob_or_pe_enables(change: dict) -> None:
  with pytest.raises(CaptureError, match="FAIL: foreign, misrouted or padded BF16 PE accept"):
    _mac(_Timing(1, 1), 18, **change)


@pytest.mark.parametrize("change", [{"form": "vfncvtbf16.f.f.w"}, {"mask": 0}, {"mask": 0xFFF0}])
def test_drain_or_inactive_lanes_are_not_relu(change: dict) -> None:
  with pytest.raises(CaptureError, match="FAIL: foreign, non-ReLU or padded vfmax stripe"):
    _relu(_Timing(1, 0), **change)


def test_wait_success_requires_same_edge_release() -> None:
  success = {
    "stage": "wait_success",
    "ctx_slot": 0,
    "ctx_generation": 1,
    "logical_slot": 3,
    "frame_generation": 2,
    "incarnation": 2,
  }
  release = {**success, "stage": "wait_release", "tile_id": 0, "scope": 0, "ok": 1}
  with pytest.raises(CaptureError, match="INCOMPLETE: missing same-edge W6 WAIT release"):
    _require_release({"closure": []}, success)
  for change in ({"ctx_generation": 0}, {"incarnation": 1}, {"frame_generation": 1}, {"ok": 0}):
    with pytest.raises(CaptureError, match="FAIL: duplicate, canceled or misattributed WAIT release"):
      _require_release({"closure": [release | change]}, success)
