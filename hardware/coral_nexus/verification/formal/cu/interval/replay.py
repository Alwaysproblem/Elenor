"""Finite C2 interval-fold replay from the independent fixed guard; not an LSU scoreboard proof."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
H = HERE.parents[3]
ROOT = H.parents[1]
SLOTS = 2 * 32 + 2 * 2 + 2
KEY = 1 << 44 | 7
WIDTHS = {
  "offer_i": 1,
  "sink_ready_i": 1,
  "inbound_i": 1,
  "backing_known_i": 1,
  "start_i": 32,
  "length_i": 32,
  "live_i": SLOTS,
  "write_i": SLOTS,
  "mfe_i": SLOTS,
  "backing_known_old_i": SLOTS,
  "interval_known_i": SLOTS,
  "backing_old_i": 64 * SLOTS,
  "start_old_i": 32 * SLOTS,
  "length_old_i": 32 * SLOTS,
  "backing_i": 64,
}


def stimulus():
  # Rotate the only blocker through the full physical fan-in. Never infer
  # release from a quiet bus; explicitly move the previous claim to inactive.
  for slot in range(SLOTS):
    bit = 1 << slot
    pending = {
      "offer_i": 1,
      "sink_ready_i": 1,
      "inbound_i": 1,
      "backing_known_i": 1,
      "backing_i": KEY,
      "start_i": 96,
      "length_i": 24,
      "live_i": bit,
      "write_i": 0,
      "mfe_i": 0,
      "backing_known_old_i": bit,
      "interval_known_i": bit,
      "backing_old_i": KEY << (64 * slot),
      "start_old_i": 118 << (32 * slot),
      "length_old_i": 2 << (32 * slot),
    }
    adjacent = {**pending, "start_i": 120}
    read = {**pending, "inbound_i": 0}
    yield "live_reader", pending
    yield "held_reader", {**pending, "sink_ready_i": 0}
    yield "two_reads", read
    yield "unseen_store", {**read, "write_i": bit}
    yield "older_mfe", {**read, "mfe_i": bit}
    yield "adjacent", adjacent
    yield "unknown_range", {**adjacent, "interval_known_i": 0}
    yield "unknown_old", {**adjacent, "backing_known_old_i": 0}
    yield "unknown_new", {**adjacent, "backing_known_i": 0}
    yield "upper_key_bit", {**pending, "backing_i": KEY ^ (1 << 63)}
    yield "older_zero", {**adjacent, "length_old_i": 0}
    yield "older_carry", {**adjacent, "start_old_i": ((1 << 32) - 1) << (32 * slot)}
    yield "new_carry", {**pending, "start_i": (1 << 32) - 23}
    yield "exclusive_end", {**pending, "start_i": (1 << 32) - 24}
    yield "released", {**pending, "live_i": 0}
  rnd = random.Random(0xC033)
  for index in range(384):
    # Both shared and private physical backings, simultaneous readers and
    # writers, independent request and sink pressure, and sparse unknowns.
    row = {name: rnd.getrandbits(width) for name, width in WIDTHS.items()}
    row.update(
      start_i=rnd.randrange(1024), length_i=rnd.randrange(128), backing_i=KEY,
      live_i=rnd.getrandbits(SLOTS), backing_known_i=int(index % 11 != 0),
      backing_known_old_i=(1 << SLOTS) - 1, interval_known_i=(1 << SLOTS) - 1,
      start_old_i=sum(rnd.randrange(1024) << (32 * i) for i in range(SLOTS)),
      length_old_i=sum(rnd.randrange(1, 128) << (32 * i) for i in range(SLOTS)),
      backing_old_i=sum((KEY ^ rnd.randrange(4)) << (64 * i) for i in range(SLOTS)),
    )
    yield "simultaneous", row


def bench(count: int) -> str:
  regs = "\n".join(f"  bit [{width - 1}:0] {p};" for p, width in WIDTHS.items())
  reads = "\n".join(f'    if ($fscanf(stim,"%h",{p}) != 1) $fatal;' for p in WIDTHS)
  return f"""module interval_replay;
{regs}
  wire safe_o, desc_valid_o, desc_ready_o;
  helper_mfe_order #(.SLOTS({SLOTS})) dut(.*);
  integer stim, gold;
  bit [2:0] want;
  initial begin
    stim=$fopen("inputs.hex","r"); gold=$fopen("expected.txt","r");
    if (stim==0 || gold==0) $fatal;
    for (int t=0;t<{count};t++) begin
{reads}
      #1; if ($fscanf(gold,"%d",want)!=1) $fatal;
      if ({{safe_o,desc_valid_o,desc_ready_o}}!==want)
        $fatal(1,"INTERVAL_DIFF sample=%0d expected=%0d",t,want);
    end
    $display("INTERVAL_PASS samples={count} slots={SLOTS}"); $finish;
  end
endmodule
"""


def sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", required=True, type=Path)
  parser.add_argument("--specir-lib", required=True, type=Path)
  args = parser.parse_args()
  out = args.out.resolve()
  out.mkdir(parents=True, exist_ok=False)
  spec = HERE / "FrozenSpec.lean"
  if sha(spec) != "c44fdd230d91a2085ac474a10e9683acf5f5492ec609d26879c59d6a26144ceb":
    raise ValueError("interval contract changed")
  labels = []
  with (out / "inputs.dec").open("w") as dec, (out / "inputs.hex").open("w") as hx:
    for label, row in stimulus():
      if row.keys() != WIDTHS.keys() or any(not 0 <= row[k] < 1 << w for k, w in WIDTHS.items()):
        raise ValueError(f"invalid port shape in {label}")
      labels.append(label)
      dec.write(" ".join(str(row[k]) for k in WIDTHS) + "\n")
      hx.write(" ".join(format(row[k], "x") for k in WIDTHS) + "\n")
  (out / "labels.json").write_text(json.dumps(labels) + "\n")
  (out / "interval_replay.sv").write_text(bench(len(labels)))
  env = {
    **os.environ,
    "LEAN_PATH": f"{out}:{args.specir_lib.resolve()}",
    "ELAN_TOOLCHAIN": (ROOT / "LeanHardware/lean-toolchain").read_text().strip(),
  }
  subprocess.run(["lean", "-R", HERE, "-o", out / "FrozenSpec.olean", spec], env=env, check=True)
  subprocess.run(
    ["lean", "--run", HERE / "Replay.lean", "inputs.dec", "expected.txt"], cwd=out, env=env, check=True
  )
  words = (out / "expected.txt").read_text().splitlines()
  if len(words) != len(labels) or set(words) != {"0", "4", "5", "6", "7"}:
    raise ValueError("incomplete handshake truth table")
  source = H / "rtl/top/helper_mfe_order.sv"
  image = json.loads((H / "env/image.lock").read_bytes())["tag"]
  command = f"""set -eu
v=/repo/out/coral_nexus/C017/build/verilator-5.052
export VERILATOR_ROOT=$v HOME=/tmp
"$v/bin/verilator_bin" --binary --timing --assert -j 4 --Mdir /tmp/obj --top-module interval_replay \\
  /repo/{source.relative_to(ROOT)} interval_replay.sv > compile.log 2>&1
/tmp/obj/Vinterval_replay > simulation.log 2>&1"""
  subprocess.run(
    [
      "docker", "run", "--rm", "--network=none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=2g",
      "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{ROOT}:/repo:ro", "-v", f"{out}:/out",
      "-w", "/out", image, "bash", "-c", command,
    ],
    check=True,
  )
  if f"INTERVAL_PASS samples={len(labels)} slots={SLOTS}" not in (out / "simulation.log").read_text():
    raise ValueError("missing complete DUT trace")
  result = {
    "method": "finite pre-edge differential; not an unbounded temporal proof",
    "slots": SLOTS,
    "samples": len(words),
    "blocked": words.count("0"),
    "accepted": words.count("7"),
    "source_sha256": sha(source),
    "spec_sha256": sha(spec),
    "inputs_sha256": sha(out / "inputs.hex"),
    "oracle_sha256": sha(out / "expected.txt"),
  }
  (out / "receipt.json").write_text(json.dumps(result, indent=2) + "\n")
  print(json.dumps(result))


if __name__ == "__main__":
  main()
