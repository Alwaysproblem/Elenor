"""AT-02 short K. Run as a module in the builder, then use --replay on the closed pair.

This additional test does not change the seven registered N3 windows. It has a
separate workload identity: only ctx1 bank 0 stops halfway through its K extent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_asymmetric_check import _success
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _reference
from pipeline_validator.cosim.cu_asymmetric import AsymmetricLaunch, AsymmetricSchedule, H
from pipeline_validator.cosim.cu_capture import evidence_digests
from pipeline_validator.cosim.native_cu import _run

# Independent workload dimensions, not inferred from counters or the ELF.
_K = ((32, 32), (16, 32))
_TN = (16, 12)


def _short_block(a: bytes, b: bytes) -> tuple[bytes, bytes]:
  """Exact integer dot products for the signed unit/double-unit bank of C047."""
  units = {0x3F80: 1, 0x4000: 2, 0xBF80: -1, 0xC000: -2}
  k = _K[1][0]
  av, bv = ([units[v] for v in struct.unpack_from(f"<{16 * k}H", data)] for data in (a, b))
  raw, y = bytearray(), bytearray()
  for m in range(16):
    for n in range(16):
      result = sum(av[i * 16 + m] * bv[i * 16 + n] for i in range(k))
      # Every intermediate is an integer within [-64,64], exactly representable in BF16.
      raw.extend(struct.pack("<f", result)[2:])
      y.extend(struct.pack("<f", max(result, 0))[2:])
  return bytes(raw), bytes(y)


def test_short_k_is_not_a_column_mask() -> None:
  ref = yaml.safe_load((H / "verification/scenarios/cu_quad_oracle.yaml").read_bytes())
  data = ref["cases"]["cu_dual_chain.ctx1"]
  a, b = (bytes.fromhex(data["inputs"][name]["bf16_le_hex"]) for name in ("A", "B"))
  _, y = _short_block(a, b)
  full = bytes.fromhex(data["expect"]["outputs"]["Y"]["bf16_le_hex"])
  # Both marked columns are active, including the column just beyond the other bank's TN.
  assert struct.unpack_from("<2H", y, 2 * 11) == (0x4180, 0x4180)  # 16
  assert struct.unpack_from("<2H", full, 2 * 11) == (0x4200, 0x4200)  # 32
  assert _short_block(a[:512], b[:512])[1] == y


def _launch(schedule: AsymmetricSchedule) -> AsymmetricLaunch:
  launch = schedule.compile("dual", "base")
  for ctx, audit in launch.progress.items():
    ops = launch.kernels[ctx]["setup_policy"]["operations"]
    extents = [0, 0]
    for site in audit["matrix_parents"]:
      op = ops[site["operation"]]
      if op["step"] == "mac":
        extents[op["chain"]] += 2 * site["count"]
    if tuple(extents) != _K[ctx]:
      raise ValueError(f"ctx{ctx}: sealed K extents {extents} differ from {_K[ctx]}")
  full = launch.cases[1]
  a, b = (full.inputs[name] for name in ("A", "B"))
  raw, y = _short_block(a, b)
  _, _, other, other_y, _ = _reference(a[1024:], b[1024:], _TN[1])
  assert full.outputs["Y"][512:] == other_y and full.outputs["Y"][:512] != y
  assert full.chain_vme_flags[0] == full.chain_rvv_flags[0] == 0
  pairs = (16 * 16 * _K[1][0], full.chain_pairs[1])
  short = replace(
    full,
    outputs={"Y": y + other_y},
    drain_sha256=hashlib.sha256(raw + struct.pack("<256H", *other)).hexdigest(),
    chain_pairs=pairs,
    pairs=sum(pairs),
  )
  scenario = launch.identity["scenario"] | {
    "name": "short_k",
    "k_rows": [list(k) for k in _K],
    "expected_ctx1_sha256": hashlib.sha256(short.outputs["Y"]).hexdigest(),
  }
  return replace(
    launch, cases={0: launch.cases[0], 1: short}, identity=launch.identity | {"scenario": scenario}
  )


def _audit(launch: AsymmetricLaunch, out: Path) -> dict[str, Any]:
  witness = _success(launch, out, "short")
  pool = witness["asymmetric"]
  result = {}
  for ctx, task in witness["tasks"].items():
    for c in task["chains"]:
      i = c["logical_chain"]
      parents = c["parents"]
      macs = [p for p in parents if p["step"] == "mac"]
      assert [p["step"] for p in parents] == ["seed"] + ["mac"] * (_K[ctx][i] // 2) + ["drain"] * 16
      assert [p["tn"] for p in macs] == [16] * (len(macs) - 1) + [_TN[i]]
      assert sum(p["pairs"] for p in macs) == launch.cases[ctx].chain_pairs[i]
      result[f"ctx{ctx}.{i}"] = {
        "instance": c["instance"],
        "bank": c["am_bank"],
        "mac_parents": len(macs),
        "parents": len(parents),
        "pairs": c["pairs"],
        "last_mac": max(c["mac_edges"]),
        "first_d": min(c["d_edges"]),
        "end": c["end"],
        "numeric": task["numeric"][i],
      }
  short, peer = result["ctx1.0"], result["ctx1.1"]
  assert short["instance"] == peer["instance"] and (short["bank"], peer["bank"]) == (0, 1)
  assert short["last_mac"] < peer["last_mac"] < short["end"]
  assert len({c["numeric"]["fp32_sha256"] for c in result.values()}) == 4
  assert len({c["numeric"]["y_sha256"] for c in result.values()}) == 4
  return {"chains": result, "pool": pool, "counts": witness["counts"], "evidence": evidence_digests(out)}


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--scenario", type=Path, required=True)
  parser.add_argument("--library", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args()
  if not __debug__:
    parser.error("assertions required")
  doc = yaml.safe_load(args.scenario.read_bytes())
  schedule = AsymmetricSchedule(doc, args.scenario, H / "configs/cu_c2_n3.yaml", args.library)
  launch = _launch(schedule)
  if not args.replay:
    for mode in ("normal", "passive"):
      _run(
        launch.program,
        schedule.library,
        launch.cases,
        launch.identity,
        launch.inputs,
        doc["max_cycles"],
        launch.inject,
        False,
        args.out / mode,
        args.out / "normal" if mode == "passive" else None,
        programs=launch.programs,
      )
  report = _audit(launch, args.out)
  encoded = json.dumps(report, sort_keys=True, indent=2) + "\n"
  path = args.out / "short.json"
  if args.replay:
    assert path.read_text() == encoded, "short-K receipt differs from raw evidence"
  else:
    with path.open("x") as f:
      f.write(encoded)
  print("AT-02 short K PASS", hashlib.sha256(encoded.encode()).hexdigest())


if __name__ == "__main__":
  main()
