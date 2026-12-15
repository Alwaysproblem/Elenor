"""T038 binding preparation and directed VL=5 diagnostic on the original oneTile N3 library."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import yaml

from hardware.coral_nexus.verification.checkers import test_rvv_at06 as at06
from hardware.coral_nexus.verification.checkers.cu_asymmetric_check import _capture_errors
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.rvv_service_check import grade_supply
from hardware.coral_nexus.verification.checkers.rvv_widen_check import (
  _writeback,
  add_witness,
  check_implementation,
  check_widened_stripes,
)
from hardware.coral_nexus.verification.checkers.test_cu_workloads import CONFIGS, H
from hardware.coral_nexus.verification.checkers.test_rvv_supply import _publish, _session
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.cosim.cu_exec_abi import CuExecError, verify_exec_receipt
from pipeline_validator.cosim.program_prepare import load_program_release

_ASSEMBLIES = {
  "rvv_fadd_4096": "rvv_fadd_4096_widen",
  "rvv_add_tail": "rvv_add_tail_widen",
  "cu_wide_n3": "cu_quad_widen",
  "cu_banked_n3": "cu_banked_n3_widen",
}


def write_bindings(out: Path) -> None:
  """Keep one authority for the control program, arithmetic, Frame and event policy."""
  out.mkdir(parents=True, exist_ok=True)
  for name, stem in _ASSEMBLIES.items():
    path = H / f"kernels/bindings/{name}.yaml"
    binding = yaml.safe_load(path.read_bytes())
    binding["assembly"] = stem
    if name == "rvv_add_tail":
      binding["manifest_kernel"]["clobber"] = [
        "t0",
        "t1",
        "t2",
        "v2",
        "v4",
        *(f"v{i}" for i in range(6, 17)),
      ]
    with (out / path.name).open("x", encoding="utf-8") as stream:
      yaml.safe_dump(binding, stream, sort_keys=False)


def _tails(integer: bool) -> dict[int, at06.PureCase]:
  base = at06._load_pure_oracle_cases()["controls"]["add_tail"]
  # Signalling NaN and payload NaN in different lanes; opposite halfway ties,
  # signed zeros, subnormals and overflow. The constants are independent KATs.
  vectors = (
    (
      (0x7F81, 0xFFD2, 0, 0x8000, 0x3F80),
      (0, 0, 0x8000, 0x8000, 0x3B80),
      (0x7FC0, 0x7FC0, 0, 0x8000, 0x3F80),
      0x11,
    ),
    (
      (0x7F7F, 1, 0x3F81, 0xFF80, 0x8001),
      (0x7F7F, 1, 0x3B80, 0x3F80, 1),
      (0x7F80, 2, 0x3F82, 0xFF80, 0),
      0x05,
    ),
  )
  return {
    ctx: replace(
      base,
      name=f"directed_add_tail_{ctx}",
      launch_slot="AB"[ctx],
      input_bytes={"X": struct.pack("<5H", *x), "B": struct.pack("<5H", *b)},
      expected_output_bytes=struct.pack("<5H", *y),
      rvv_flags_delta=flags,
      witness=add_witness(1) if integer else base.witness,
    )
    for ctx, (x, b, y, flags) in enumerate(vectors)
  }


def _tail(packages: Path, library: Path, out: Path, replay: bool) -> None:
  config = CONFIGS["cu_c2_n3"]
  verify_exec_receipt(library, target=yaml.safe_load(config.read_bytes()))
  path = out / "manifest.json"
  if replay:
    label = json.loads(path.read_bytes()).get("nonce")
    if not isinstance(label, str) or len(label) != 32 or any(c not in "0123456789abcdef" for c in label):
      raise CaptureError("input_error", "invalid tail run label")
  else:
    out.mkdir(parents=True, exist_ok=True)
    label = uuid4().hex
  plan = {
    "schema": "cn_rvv_widen_tail/v1",
    "nonce": label,
    "oracle": file_sha256(H / "verification/oracle/rvv_widen.py"),
    "library": file_sha256(library),
    "target": file_sha256(config),
  }
  _publish(path, plan, replay)
  controls = {}
  for impl, integer in (("original", False), ("cs1_c2", True)):
    root = packages / impl
    dest = out / impl
    programs, freezes, images = {}, {}, {}
    cases = _tails(integer)
    for ctx, case in cases.items():
      release = root / case.package_dir
      slot = case.launch_slot
      image = load_program_release(release / "release.yaml", release, config_path=at06.CS1_CONFIG).packages[
        slot
      ]
      check_implementation(image.text, integer)
      images[ctx] = (release, slot)
      programs[ctx] = (image.view["image"]["link_layout"]["text_base"], image.text)
      freezes[ctx] = json.loads((release / "slot_freeze.json").read_bytes())
    run = hashlib.sha256(f"{label}:{impl}".encode()).hexdigest()[:32]
    identity = at06._pure_identity(library, images, cases, {"case": "widen_tail", "run": run})
    identity["target_sha256"] = plan["target"]
    if not replay:
      with _session(run):
        for mode in ("normal", "passive"):
          at06._run_pure_once(cases, root, library, identity, dest / mode, passive=mode == "passive")
    numeric = at06.grade_pure_rvv(
      dest / "normal",
      dest / "passive",
      expected_cases=cases,
      programs=programs,
      expected_identity=identity,
      slot_freezes=freezes,
      require_distinct_dual=True,
    )
    facts = grade_supply(dest / "passive", run=run, programs=programs, expected_elements={0: 10, 1: 10})
    if integer:
      facts["integer_widen"] = check_widened_stripes(dest / "passive", facts, cases, fused=False)
    _publish(dest / "facts.json", facts, replay)
    _publish(dest / "report.json", numeric, replay)
    controls[impl] = [
      (r["output_sha256"], r["rvv_flags"], r["store_bytes"]) for r in numeric["per_context"].values()
    ]
  if controls["original"] != controls["cs1_c2"]:
    fail("tail outputs, flags or byte coverage changed")
  print("tail: PASS, facts_only, 2 pairs")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--write-bindings", action="store_true")
  parser.add_argument("--library", type=Path)
  parser.add_argument("--packages", type=Path)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args(argv)
  try:
    with _capture_errors(args.out):
      if args.write_bindings:
        if args.library or args.packages or args.replay:
          parser.error("--write-bindings takes only --out")
        write_bindings(args.out)
      else:
        if not args.library or not args.packages:
          parser.error("--library and --packages are required")
        _tail(args.packages, args.library, args.out, args.replay)
  except CuExecError as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except CaptureError as exc:
    print(exc, file=sys.stderr)
    return {"input_error": 3, "INCOMPLETE": 2, "FAIL": 1}[exc.verdict]
  return 0


def test_completion_sample_can_be_the_high_group_but_not_a_different_lane_or_flag() -> None:
  import pytest

  # Dual ctx0: the first halfword of each physical register is bb61 / 432c.
  row = {
    "instruction": 10 << 7,
    "raw_debug_idx": 74,
    "scalar_data_low32": 0x432C0000,
    "ctx_slot": 0,
    "op_seq": 66,
    "fflags": 0,
    "flags_valid": 0,
  }
  _writeback(row, 0xBB610000, 0, upper=0x432C0000)
  with pytest.raises(CaptureError, match="low word"):
    _writeback(row, 0xBB610000, 0)
  for change in ({"raw_debug_idx": 75}, {"scalar_data_low32": 0xBB620000}):
    with pytest.raises(CaptureError, match="register or low word"):
      _writeback(row | change, 0xBB610000, 0, upper=0x432C0000)
  with pytest.raises(CaptureError, match="step flags"):
    _writeback(row | {"fflags": 16, "flags_valid": 1}, 0xBB610000, 0, upper=0x432C0000)


def test_conversion_cannot_replace_a_bitwise_widen() -> None:
  at06._ensure_oracle_path()
  import rvv_widen as w
  from bitwise_bf16_f32 import bf16_to_fp32_bits

  result = w.stripe("relu", [0xFF81, 0xFFD2, 0x8000, 1], vl=4)
  assert result.x32 == (0xFF810000, 0xFFD20000, 0x80000000, 0x10000)
  assert result.output == (0, 0, 0, 1)
  assert (result.widen_flags, result.arithmetic_flags, result.narrow_flags) == (0, 0x10, 0)
  assert bf16_to_fp32_bits(0xFF81) == (0x7FC00000, 0x10)
  assert bf16_to_fp32_bits(0xFFD2) == (0x7FC00000, 0)


def test_tail_stripes_and_inactive_poison() -> None:
  at06._ensure_oracle_path()
  import rvv_widen as w

  for case in _tails(True).values():
    x, b = (struct.unpack("<5H", case.input_bytes[k]) for k in ("X", "B"))
    got = w.stripe("add", x + (0x7F81,) * 3, b + (0xFF81,) * 3, vl=5)
    assert struct.pack("<5H", *got.output) == case.expected_output_bytes
    assert got.flags == case.rvv_flags_delta and not got.widen_flags
  masked = w.stripe("add", [0x3F81, 0x7F81, 0x3F80], [0x3B80, 0, 0x3B80], vl=3, mask=5)
  assert masked.active == (0, 2) and masked.output == (0x3F82, 0x3F80)
  assert (masked.arithmetic_flags, masked.narrow_flags) == (0, 1)
  assert w.stripe("relu", [0x7F81], vl=0).flags == 0


def test_bad_widen_config_or_lane_is_not_an_inactive_zero() -> None:
  import pytest

  at06._ensure_oracle_path()
  import rvv_widen as w

  for config in (
    w.Config(load="e16,m2,ta,ma"),
    w.Config(wide="e32,m1,ta,ma"),
    w.Config(drain="e16,m1,tu,mu"),
    w.Config(shift=15),
    w.Config(frm=False),
    w.Config(frm=1),
    w.Config(profile="other"),
  ):
    with pytest.raises(ValueError, match="RNE"):
      w.stripe("relu", [1], vl=1, config=config)
  for vl, mask in ((9, None), (True, 1), (2, 4), (2, True), (1, -1)):
    with pytest.raises(ValueError, match="VL"):
      w.stripe("relu", [1, 2], vl=vl, mask=mask)
  for x in ([-1], [False], [0x10000]):
    with pytest.raises(ValueError, match="halfword"):
      w.stripe("relu", x, vl=0)


def test_exhaustive_integer_expansion_and_current_w5_controls() -> None:
  at06._ensure_oracle_path()
  import rvv_widen as w

  report = w.diagnose()
  # Of 254 NaN encodings, one already equals the canonical positive qNaN.
  assert report["conversion_bit_differences"] == 253 and report["conversion_nv"] == 126
  assert report["patterns"] == 65536 and report["masked_stripes"] == 4 * (2**9 - 1)
  assert report["replay"] == {"add": 8, "add_tail": 5, "relu": 8, "relu_tail": 5, "add_stream": 384}


if __name__ == "__main__":
  raise SystemExit(main())
