"""T005 independent host oracle: operand order, directed rounding and offline pins."""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

VERIFICATION = Path(__file__).resolve().parents[2] / "hardware/coral_nexus/verification"
SCENARIO = VERIFICATION / "scenarios/cu_oracle.yaml"
ORACLE = VERIFICATION / "oracle"
if str(ORACLE) not in sys.path:
  sys.path.insert(0, str(ORACLE))

import cu_scenarios as cu  # noqa: E402
import oracle_main  # noqa: E402
from bitwise_scalar import FLAG_NX  # noqa: E402
from bitwise_vme_matmul import vtfmm_cell  # noqa: E402


def _lanes(blob: bytes) -> tuple[int, ...]:
  return struct.unpack(f"<{len(blob) // 2}H", blob)


def _value(bits: int) -> Fraction:
  """Decode finite BF16 directly, independent of the RVV arithmetic oracle."""
  exp = (bits >> 7) & 255
  assert exp != 255
  sig = (bits & 127) + (128 if exp else 0)
  return (-sig if bits >> 15 else sig) * Fraction(2) ** (max(1, exp) - 134)


def test_affine_rounds_both_tie_directions_and_cancels_to_positive_zero() -> None:
  case = cu.load_case(SCENARIO, "cu_affine_frame")
  assert (case.pairs, case.blocks, case.inplace) == (0, 0, False)
  assert (case.vme_flags, case.rvv_flags) == (0, FLAG_NX)
  x, y = _lanes(case.inputs["X"]), _lanes(case.outputs["Y"])
  assert len(x) == len(y) == 16
  assert x[:8] != x[8:] and y[:8] != y[8:]
  assert [_value(word) for word in x[:3]] == [Fraction(1, 512), Fraction(3, 512), Fraction(-1, 2)]
  assert (_value(y[0]), _value(y[1]), y[2]) == (1, Fraction(65, 64), 0)
  for src, dst in zip(x, y, strict=True):
    exact = 2 * _value(src) + 1
    if exact == 0:
      assert dst == 0
      continue
    # For these finite normal results, neither neighbour may be closer;
    # a halfway result must have an even low bit.
    for adjacent in (dst - 1, dst + 1):
      assert (abs(_value(dst) - exact), dst & 1) < (abs(_value(adjacent) - exact), adjacent & 1)


def _drain_cell(a: tuple[int, ...], b: tuple[int, ...], row: int, col: int) -> int:
  # Direct C047 cell replay, independent of the tile-level layout/packing
  # adapter. These finite results narrow by adding half-minus-one + parity.
  acc = 0
  for k in range(0, 32, 2):
    pairs = [(a[i * 16 + row], b[i * 16 + col]) for i in (k, k + 1)]
    acc = vtfmm_cell(acc, pairs, tk=2).bits
  return (acc + 0x7FFF + ((acc >> 16) & 1)) >> 16


@pytest.mark.parametrize(
  ("name", "blocks", "inplace"),
  [("cu_fuse_matmul_relu", 1, False), ("cu_fuse_inplace", 1, True), ("cu_fuse_pingpong", 2, False)],
)
def test_independent_k_major_blocks_and_relu(name: str, blocks: int, inplace: bool) -> None:
  case = cu.load_case(SCENARIO, name)
  assert (case.blocks, case.inplace, case.pairs) == (blocks, inplace, blocks * 16 * 16 * 32)
  assert (case.vme_flags, case.rvv_flags) == (0, FLAG_NX)  # inexact drain, exact ReLU
  assert case.inputs.keys() == {"A", "B"} and case.outputs.keys() == {"Y"}
  for blob, size in ((case.inputs["A"], 1024), (case.inputs["B"], 1024), (case.outputs["Y"], 512)):
    assert len(blob) == blocks * size
    if blocks == 2:
      assert blob[:size] != blob[size:]  # stale/doubled block cannot pass

  drains = hashlib.sha256()
  for block in range(blocks):
    a, b = (_lanes(case.inputs[key][block * 1024 : (block + 1) * 1024]) for key in ("A", "B"))
    y = _lanes(case.outputs["Y"][block * 512 : (block + 1) * 512])
    c = tuple(_drain_cell(a, b, row, col) for row in range(16) for col in range(16))
    drains.update(struct.pack("<256H", *c))
    assert c != y and any(y)
    assert y == tuple(0 if word >> 15 else word for word in c)
    # ROD rounds 1 + 2^-24 up to 1 + 2^-23 in the tree and accumulator.
    # -1 + 2^-25 in a single pair rounds to -1 + 2^-24. Serial FMA would
    # instead cancel 1 with -1 first and leave 2^-25 in that third row.
    scale = _value(b[0])
    assert _value(y[0]) == _value(y[16]) == scale / (1 << 23)
    assert _value(y[32]) == scale / (1 << 24)
    assert _value(c[1]) == -_value(y[0]) and y[1] == 0
  assert case.drain_sha256 == drains.hexdigest()


def test_offline_cli_regenerates_then_rejects_rehashed_output(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
  path = tmp_path / "cu.yaml"
  argv = ["oracle_main.py", "cu", "--scenario", str(path)]
  monkeypatch.setattr(sys, "argv", [*argv, "--write"])
  assert oracle_main.main() == 0
  assert path.read_bytes() == SCENARIO.read_bytes()
  capsys.readouterr()
  monkeypatch.setattr(sys, "argv", argv)
  assert oracle_main.main() == 0
  report = json.loads(capsys.readouterr().out)
  document = yaml.safe_load(path.read_text())
  pin = document["cases"]["cu_fuse_pingpong"]["expect"]["outputs"]["Y"]
  assert report["cases"]["cu_fuse_pingpong"]["output_sha256"] == pin["sha256"]
  stale = bytes.fromhex(pin["bf16_le_hex"])[:512] * 2
  pin.update(bf16_le_hex=stale.hex(), sha256=hashlib.sha256(stale).hexdigest())
  path.write_text(yaml.safe_dump(document))
  with pytest.raises(SystemExit) as exc:
    oracle_main.main()
  assert exc.value.code != 0 and "cu_fuse_pingpong.expect.outputs.Y" in capsys.readouterr().err


def test_rejects_rehashed_inputs_even_after_loading_good_file(tmp_path: Path) -> None:
  path = tmp_path / "cu.yaml"
  path.write_bytes(SCENARIO.read_bytes())
  name = "cu_affine_frame"
  case = cu.load_case(path, name)
  swapped = case.inputs["X"][16:] + case.inputs["X"][:16]
  case.inputs["X"] = swapped
  assert cu.load_case(path, name).inputs["X"] != swapped
  document = yaml.safe_load(path.read_text())
  document["cases"][name]["inputs"]["X"].update(
    bf16_le_hex=swapped.hex(), sha256=hashlib.sha256(swapped).hexdigest()
  )
  path.write_text(yaml.safe_dump(document))
  with pytest.raises(ValueError, match=r"cu_affine_frame\.inputs\.X"):
    cu.load_case(path, name)


@pytest.mark.parametrize("defect", ["duplicate", "bool_as_flags", "missing_case", "unknown_key"])
def test_pin_schema_is_strict(tmp_path: Path, defect: str) -> None:
  path = tmp_path / "cu.yaml"
  document = yaml.safe_load(SCENARIO.read_text())
  if defect == "bool_as_flags":
    document["cases"]["cu_fuse_inplace"]["expect"]["rvv_flags"] = True
  elif defect == "missing_case":
    del document["cases"]["cu_fuse_inplace"]
  elif defect == "unknown_key":
    document["oracle"]["tolerance"] = 0
  prefix = "schema: wrong\n" if defect == "duplicate" else ""
  path.write_text(prefix + yaml.safe_dump(document))
  with pytest.raises(ValueError, match="CU oracle"):
    cu.load_case(path, "cu_affine_frame")
