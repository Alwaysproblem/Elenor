"""Collect or read back one original-C three-block control, never a candidate batch."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import uuid4

import yaml

from hardware.coral_nexus.verification.checkers import cu_fused3_check as check
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, hex_id, json_object, resolve
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_run import capture_pair
from hardware.coral_nexus.verification.checkers.test_cu_workloads import _publish
from hardware.coral_nexus.verification.checkers.test_rvv_supply import _session
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError


def _execute(args: argparse.Namespace) -> dict:
  if not __debug__:
    raise CaptureError("input_error", "assertions required for independent regrade")
  if args.write_bindings:
    if any((args.cell, args.temperature, args.builds, args.packages, args.inputs_sha256)) or not args.out:
      raise CaptureError("input_error", "--write-bindings takes only --out")
    args.out.mkdir(parents=True, exist_ok=True)
    if any(args.out.iterdir()):
      raise CaptureError("input_error", "binding output directory must be empty")
    for cell, stem in check.ASSEMBLIES.items():
      if cell != "S0":
        with (args.out / f"{stem}.yaml").open("x", encoding="utf-8") as stream:
          yaml.safe_dump(check.binding(cell), stream, sort_keys=False)
    return {"derived": sorted(set(check.ASSEMBLIES) - {"S0"})}
  if not all((args.cell, args.temperature, args.builds, args.packages)):
    raise CaptureError("input_error", "require --cell, --temperature, --builds and --packages")
  if args.describe:
    if args.out or args.inputs_sha256:
      raise CaptureError("input_error", "inspection cannot capture or replay")
  elif not args.out or not args.inputs_sha256:
    raise CaptureError("input_error", "require --out and the external --inputs-sha256")
  if args.replay:
    prior = json_object(resolve(args.out, "invocation.json"))
    batch = hex_id(prior.get("batch"), "original diagnostic batch", 32)
  else:
    batch = uuid4().hex
  item, subject = check.prepare(args.cell, args.temperature, args.builds, args.packages, batch)
  pin = digest(subject)
  if args.describe:
    return {"subject": subject, "inputs_sha256": pin}
  if args.inputs_sha256 != pin:
    raise CaptureError("input_error", "wrong original diagnostic inputs, program or temperature")
  session = check.invocation(item, subject)
  pair = args.out / "pair"
  if args.replay:
    if not same_json(session, prior):
      raise CaptureError("input_error", "original diagnostic invocation changed")
    if pair.is_symlink() or {p.name for p in args.out.iterdir()} - {
      "invocation.json",
      "pair",
      "report.json",
    }:
      raise CaptureError("input_error", "unexpected or aliased original diagnostic member")
    resolve(args.out, "report.json")
  else:
    args.out.mkdir(parents=True, exist_ok=True)
    if any(args.out.iterdir()):
      raise CaptureError("input_error", "refuse to replace an existing attempt")
    _publish(args.out / "invocation.json", session, False)
    with _session(session["supply_run"]):
      capture_pair(item, pair)
  report = check.grade(item, subject, pair)
  report_pin = _publish(args.out / "report.json", report, args.replay)
  return {
    **{k: report[k] for k in ("cell", "verdict", "perf_verdict", "threshold_evaluated", "e3")},
    "temperature": args.temperature,
    "batch": batch,
    "inputs_sha256": pin,
    "report_sha256": report_pin,
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  mode = parser.add_mutually_exclusive_group()
  for flag in ("--write-bindings", "--describe", "--replay"):
    mode.add_argument(flag, action="store_true")
  parser.add_argument("--cell", choices=tuple(check.ASSEMBLIES))
  parser.add_argument("--temperature", choices=("cold", "warm"))
  parser.add_argument("--inputs-sha256")
  for flag in ("--builds", "--packages", "--out"):
    parser.add_argument(flag, type=Path)
  args = parser.parse_args(argv)
  try:
    result = _execute(args)
  except CaptureError as exc:
    print(exc, file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.verdict]
  except (CuExecError, CosimInputError, PackageError, ObservationError, yaml.YAMLError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except abi.CnAbiError as exc:
    print(exc, file=sys.stderr)
    return 1 if exc.code == "DUT_FATAL" else 3
  except (OSError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
    print(f"INCOMPLETE: missing or malformed diagnostic evidence: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


def test_generated_binding_preserves_matrix_and_frame_contract(tmp_path: Path) -> None:
  baseline = check.binding("S0")
  assert main(["--write-bindings", "--out", str(tmp_path)]) == 0
  for cell, stem in check.ASSEMBLIES.items():
    if cell == "S0":
      continue
    binding = yaml.safe_load((tmp_path / f"{stem}.yaml").read_bytes())
    assert binding == baseline | {"assembly": stem}
    assert binding["assembly"] != baseline["assembly"]
  assert not (tmp_path / f"{baseline['assembly']}.yaml").exists()


def test_binding_output_cannot_overwrite_a_previous_trial(tmp_path: Path) -> None:
  out = tmp_path / "report.json"
  out.write_bytes(b"failed raw attempt")
  assert main(["--write-bindings", "--out", str(tmp_path)]) == 3
  assert out.read_bytes() == b"failed raw attempt" and list(tmp_path.iterdir()) == [out]


def test_profile_rejects_unsupported_cell_and_residency() -> None:
  import pytest

  for name, temp in (("D", "cold"), ("S0", "hot")):
    with pytest.raises(CaptureError, match="input_error"):
      check.recipe(name, temp)


def test_priming_precedes_the_same_unchanged_measured_work() -> None:
  for cell in check.ASSEMBLIES:
    row = check.recipe(cell, "warm")
    prime, actual = row.waves
    assert prime.warmup and not actual.warmup and prime.wave_id in actual.dependencies
    assert prime.case == actual.case == check.recipe("S0", "cold").measured[0].case
    assert actual.slot == prime.slot and actual.ctx == prime.ctx == 0


def test_early_schedule_rejects_drain_before_the_last_four_stripes() -> None:
  import pytest

  # All work and WAIT counts are intact, but the first block's tail slipped past C1's END.
  order = ["op4", "op4", *(["relu"] * 4)] * 7 + ["op5"] * 16 + ["end1", "wait6"] + ["relu"] * 4
  order += ["op7"] + ["op7", "op7", *(["relu"] * 4)] * 7 + ["relu"] * 4
  order += ["op8"] * 16 + ["end2", "wait9"] + ["relu"] * 32 + ["wait10"]
  with pytest.raises(CaptureError, match="interleaved"):
    check._check_rounds(iter(order), integer=False)


def test_relocated_windows_cover_the_final_parent_but_not_the_following_word() -> None:
  import pytest

  policy = {"operations": ({"chain": 1, "operand_group": 1}, {"chain": 2, "operand_group": 0})}
  sites = [{"operation": 0, "pc": 960}, {"operation": 1, "pc": 716}, {"operation": 0, "pc": 740}]
  first, second = check._relocated_policy(policy, sites)["operations"]
  assert (first["pc_begin"], first["pc_end"], first["operand_group"]) == (740, 964, 1)
  assert (second["pc_begin"], second["pc_end"], second["chain"]) == (716, 720, 2)
  with pytest.raises(CaptureError, match="missing original operation"):
    check._relocated_policy(policy, sites[:1])


def test_scalar_max_of_same_input_is_not_relu() -> None:
  import struct

  import pytest

  off = check._FRONT_BYTES
  spans = [{"pc": off, "op": "vle32.v", "min": 11264, "end": 11296, "count": 1}]
  zero = 0x02006007 | (30 << 7)
  maximum = 0x1A001057 | (4 << 20) | (4 << 15) | (4 << 7)
  text = bytes(off) + struct.pack("<II", zero, maximum)
  with pytest.raises(CaptureError, match="separate zero"):
    list(check._relu_sites(text, {"memory_spans": spans}))


if __name__ == "__main__":
  sys.exit(main())
