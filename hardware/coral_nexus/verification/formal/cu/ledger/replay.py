"""Standalone finite C2x32 temporal differential; never writes to LeanHardware or edits the DUT."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
H = HERE.parents[3]
ROOT = H.parents[1]
SPEC_SHA = "87f404db2b629218980b6da720e7ec406122bf58cf67f9c00efdb48cda9afa8c"
IFACE_SHA = "4f2983908df64524bf3ea312823e6650d09ad985b33119c1dc1582e183c9ee6d"


def sha(path):
  return hashlib.sha256(path.read_bytes()).hexdigest()


def stimulus():
  rows = []
  w = (1 << 64) - 1
  who = [(1 << 320) | (1 << 71) | 9, (1 << 384) | (3 << 320) | (1 << 71) | 9]
  fg = (1 << 63) + 21

  def put(case, **v):
    rows.append(
      (case, {"rst_n": 1, "order_ok_i": 1, "mfe_ready_i": 1, "reserve_ready_i": 1, "terminal_ok_i": 1, **v})
    )

  def submit(c, e, **v):
    return {
      "submit_valid_i": 1,
      "submit_owner_i": who[c],
      "submit_event_i": e,
      "submit_move_i": 1,
      "frame_gen_i": fg,
      "program_epoch_i": w - e,
      "binding_gen_i": w - c,
      "range_start_i": (1 << 31) + 2 * e,
      "range_bytes_i": 2 * (e + 1),
      "backing_i": w - e,
      **v,
    }

  def wait(c, e, **v):
    return {"wait_valid_i": 1, "wait_owner_i": who[c], "wait_event_i": e, **v}

  def release(c, e, seq=1):
    key = (who[c] >> 320) << 194 | e << 130 | fg << 66 | seq << 2
    return {"release_context_i": 1 << c, "context_release_key_i": key << (386 * c)}

  def term(tag):
    return {"terminal_i": 1, "terminal_txn_i": tag}

  def cancel(c):
    return {"cancel_context_i": 1 << c, "live_owner_i": who[c] << (512 * c)}

  put("cold_reset", rst_n=0)
  for e in range(32):
    for c in (0, 1):
      tag = 2 * e + c
      put("missing_producer", **wait(c, e))
      for gate in ("order_ok_i", "reserve_ready_i", "mfe_ready_i"):
        put("backpressure_" + gate, **submit(c, e, **{gate: 0}))
      put("accept_move_all_64_rows", **submit(c, e, inbound_i=e % 2))
      put("wrong_task_upper_word", **wait(c, e, wait_owner_i=who[c] ^ (1 << 73)))
      put("wait_offered_not_accepted", **wait(c, e))
      put("wait_accepted", **wait(c, e, w6_wait_accept_i=1))
      put("real_terminal", **term(tag))
      put("blocked_W6")
      put("W6_store", publish_ready_i=1)
      put("premature_reuse", **submit(c, e))
      put("release_wait", **release(c, e))
      put("late_terminal", **term(tag))
  put("quiescent_reset", rst_n=0)
  put("start_read", **submit(0, 1))
  put("same_direction_block", **submit(0, 2))
  put("start_write", **submit(0, 2, inbound_i=1, dependencies_i=1 << 1))
  put("other_context", **submit(1, 2))
  put("out_of_order_terminal", **term(1))
  put("dependency_absent", publish_ready_i=1)
  put("foreign_cancel", cancel_context_i=1, live_owner_i=who[0] ^ (1 << 70))
  put("park_write", **wait(0, 2, w6_wait_accept_i=1))
  put("same_edge_terminal_cancel", **(term(0) | cancel(0)))
  put("offered_W6_error")
  put("other_ctx_terminal", **term(2))
  put("consume_cancelled_ref", **(release(0, 2) | cancel(0)), publish_ready_i=1)
  for _ in range(4):
    put("drain", publish_ready_i=1, **cancel(0))
  put("consume_ctx1", **(wait(1, 2, w6_wait_accept_i=1) | release(1, 2)))
  put("reset_for_hold", rst_n=0)
  put("start_before_late_cancel", **submit(1, 31))
  put("success_first", **term(0))
  put("hold_success")
  put("late_cancel_keeps_payload", **cancel(1))
  put("close_old_success", **cancel(1), publish_ready_i=1)
  put("reuse_incarnation", **submit(1, 31))
  put("replay_old_tag", **term(0))
  put("cancel_new_move", **cancel(1))
  put("hold_cancel_request")
  put("cancel_sent", cancel_ready_i=1)
  put("isolated", **term(1), terminal_ok_i=0)
  put("drain_error", publish_ready_i=1)
  put("reset_for_capacity", rst_n=0)
  for e in range(8):
    put("control_grant", **submit(e % 2, e, submit_move_i=0))
    put("control_terminal", **term(e))
    put("store", publish_ready_i=1)
  put("ninth_no_credit", **submit(0, 9))
  put("consume_one", **(wait(0, 0, w6_wait_accept_i=1) | release(0, 0)))
  put("eighth_plus_reused_credit", **submit(0, 9))
  for seed in (0xC052, 0xC054, 0xC2):
    rnd = random.Random(seed)
    put("reset_random", rst_n=0)
    for j in range(256):
      c, e = rnd.randrange(2), rnd.randrange(12)
      peer = rnd.randrange(2)
      v = submit(
        c,
        e,
        submit_valid_i=rnd.randrange(2),
        inbound_i=rnd.randrange(2),
        submit_move_i=rnd.randrange(2),
        reserve_ready_i=rnd.randrange(2),
        mfe_ready_i=rnd.randrange(2),
        order_ok_i=rnd.randrange(2),
      )
      v.update(
        wait(peer, rnd.randrange(12), wait_valid_i=rnd.randrange(2), w6_wait_accept_i=rnd.randrange(2))
      )
      if j % 7 == 0:
        v.update(cancel(c))
      if j % 5 == 0:
        v.update(release(peer, rnd.randrange(12)))
      if j % 4 == 0:
        v.update(term(rnd.randrange(16)))
      put("mixed_" + str(seed), **v, publish_ready_i=rnd.randrange(2), cancel_ready_i=rnd.randrange(2))
  return rows


def oracle_source(inputs):
  fields = "\n".join(f"    {n} := xs[{j}]!" for j, n in enumerate(inputs))
  return (
    """import FrozenSpec
open SpecIR.Gen
private def render (v : SpecIR.Val) : IO String := do
  let some n := v.nat? | throw (IO.userError "undetermined specification output")
  return String.ofList (Nat.toDigits 16 n)
def main (args : List String) : IO Unit := do
  let [input, output] := args | throw (IO.userError "expected input/output paths")
  let out ← IO.FS.Handle.mk output .write
  let mut s : Ledger := {}
  for line in (← IO.FS.readFile input).splitOn "\\n" do
    if !line.isEmpty then
      let some ns := (line.splitOn " ").mapM String.toNat? | throw (IO.userError "bad unsigned stimulus")
      let xs := ns.toArray
      if xs.size != """
    + str(len(inputs))
    + """ then throw (IO.userError "wrong input arity")
      let i : In := {
"""
    + "\n".join("    " + x for x in fields.splitlines())
    + """
      }
      out.putStrLn (String.intercalate " " (← (observe s i).mapM (fun (_,v) => render v)))
      s := step s i
"""
  )


def bench(inputs, outputs, count):
  src = [
    "`timescale 1ns/1ps",
    "module ledger_replay;",
    "bit clk=0; int stim, gold, rc; string input_file,gold_file;",
  ]
  for name, bits in inputs.items():
    src.append(f"logic [{bits - 1}:0] {name};")
  for name, bits in outputs.items():
    if name in ("range_backing_o", "range_start_o", "range_bytes_o"):
      elem = bits // 64
      src.extend(
        [
          f"wire [{elem - 1}:0] {name}[64];",
          f"wire [{bits - 1}:0] seen_{name};",
          f"for(genvar j=0;j<64;j++) assign seen_{name}[(63-j)*{elem}+:{elem}]={name}[j];",
        ]
      )
    else:
      src.extend([f"wire [{bits - 1}:0] {name};", f"wire [{bits - 1}:0] seen_{name}={name};"])
    src.append(f"logic [{bits - 1}:0] expect_{name};")
  src += [
    # T004 presents already-routed completions. The source discriminator
    # comes only from its independent accepted-request history, never from
    # DUT state. Wrong-source responses are separate T035 negative tests.
    f"bit accepted_move[{count}];",
    "wire terminal_move_i = terminal_txn_i < " + str(count) + " && accepted_move[terminal_txn_i];",
    "cu_move_ledger #(.CONTEXTS(2),.EVENTS(32)) dut(.local_settled_i('1),.*);",
    "initial begin",
    'if (!$value$plusargs("stim=%s",input_file) || !$value$plusargs("gold=%s",gold_file)) $fatal;',
    'stim=$fopen(input_file,"r");gold=$fopen(gold_file,"r");if(stim==0 || gold==0) $fatal;',
    f"for(int sample=0;sample<{count};sample++) begin",
  ]
  for n in inputs:
    src.append(f'if ($fscanf(stim,"%h",{n})!=1) $fatal(1,"short stimulus at %d",sample);')
  src.append("#1;")
  for n in outputs:
    src.extend(
      [
        f'if ($fscanf(gold,"%h",expect_{n})!=1) $fatal(1,"short oracle at %d",sample);',
        f'if (seen_{n} !== expect_{n}) $fatal(1,"LEDGER_DIFF edge=%0d port={n} got=%h want=%h",'
        f"sample,seen_{n},expect_{n});",
      ]
    )
  src.append("if (expect_accept_o) accepted_move[expect_txn_o] = submit_move_i;")
  return "\n".join(
    [
      *src,
      "clk=1;#1;clk=0;#1;end",
      f'$display("LEDGER_DIFFERENTIAL_PASS edges={count} ports={len(outputs)}"); $finish;',
      "end",
      "endmodule",
      "",
    ]
  )


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", required=True, type=Path)
  parser.add_argument(
    "--specir-lib",
    required=True,
    type=Path,
    help="already-built directory containing SpecIR/Machine.olean, read only",
  )
  args = parser.parse_args()
  out = args.out.resolve()
  out.mkdir(parents=True, exist_ok=False)
  if sha(HERE / "FrozenSpec.lean") != SPEC_SHA or sha(HERE / "iface.json") != IFACE_SHA:
    raise ValueError("independent specification/interface changed after freeze")
  interface = json.loads((HERE / "iface.json").read_bytes())
  ins = {p["name"]: p["width"] for p in interface["inputs"] if p["name"] != "clk"}
  outs = {p["name"]: p["width"] for p in interface["outputs"]}
  vectors = stimulus()
  labels = []
  with (out / "inputs.dec").open("w") as dec, (out / "inputs.hex").open("w") as hx:
    for label, vs in vectors:
      if vs.keys() - ins.keys():
        raise ValueError(f"unrecognized input in {label}")
      vals = [vs.get(n, 0) for n in ins]
      if not all(0 <= x < 1 << w for x, w in zip(vals, ins.values(), strict=True)):
        raise ValueError(f"input exceeds its physical width in {label}")
      labels.append(label)
      dec.write(" ".join(str(x) for x in vals) + "\n")
      hx.write(" ".join(format(x, "x") for x in vals) + "\n")
  (out / "labels.json").write_text(json.dumps(labels) + "\n")
  (out / "Replay.lean").write_text(oracle_source(ins))
  (out / "ledger_replay.sv").write_text(bench(ins, outs, len(labels)))
  env = {
    **os.environ,
    "ELAN_TOOLCHAIN": (ROOT / "LeanHardware/lean-toolchain").read_text().strip(),
    "LEAN_PATH": f"{out}:{args.specir_lib.resolve()}",
  }
  subprocess.run(
    ["lean", "-R", str(HERE), "-o", str(out / "FrozenSpec.olean"), str(HERE / "FrozenSpec.lean")],
    env=env,
    check=True,
  )
  subprocess.run(["lean", "-R", str(HERE), str(HERE / "SpecChecks.lean")], env=env, check=True)
  subprocess.run(
    ["lean", "--run", str(out / "Replay.lean"), str(out / "inputs.dec"), str(out / "expected.hex")],
    env=env,
    cwd=out,
    check=True,
  )
  oracle = (out / "expected.hex").read_text().splitlines()
  if len(oracle) != len(labels) or not all(len(x.split()) == len(outs) for x in oracle):
    raise ValueError("oracle did not return one complete physical observation for every edge")
  # No pattern/stdout matching in the oracle. The DUT and all mutants see identical physical inputs.
  vroot = "/repo/out/coral_nexus/C017/build/verilator-5.052"
  image = json.loads((H / "env/image.lock").read_bytes())["tag"]
  rtl = H / "rtl/top/cu_move_ledger.sv"
  pkg = H / "rtl/w6/c033_event_pkg.sv"
  unit_mutants = H / "verification/unit/cu/mutants"
  mutants = [
    unit_mutants / f"move_ledger-{n}.patch" for n in ("early-reuse", "fifo", "ignore-task", "wait-on-offer")
  ]
  mutants += [HERE / "mutants" / f"{n}.patch" for n in ("cancel-same-edge", "rewrite-held-success")]
  results = {}
  for mutation in [None, *sorted(mutants)]:
    name = mutation.stem if mutation else "production"
    d = out / name
    (d / "top").mkdir(parents=True)
    source = d / "top/cu_move_ledger.sv"
    source.write_bytes(rtl.read_bytes())
    if mutation:
      subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(mutation)], cwd=d, check=True)
    inner = f"""set -eu
ulimit -c 0
cd /out/{name}
"$VERILATOR_ROOT/bin/verilator_bin" --binary --timing --assert --x-initial 0 -j 3 \\
  --Mdir obj --top-module ledger_replay /repo/{pkg.relative_to(ROOT)} \\
  top/cu_move_ledger.sv /out/ledger_replay.sv > compile.log 2>&1
touch compiled
obj/Vledger_replay +stim=/out/inputs.hex +gold=/out/expected.hex > simulation.log 2>&1"""
    rc = subprocess.run(
      [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{ROOT}:/repo:ro",
        "-v",
        f"{out}:/out",
        "-e",
        f"VERILATOR_ROOT={vroot}",
        image,
        "bash",
        "-c",
        inner,
      ]
    ).returncode
    if not (d / "compiled").is_file():
      raise RuntimeError(f"{name} did not compile; see {d}/compile.log")
    log = (d / "simulation.log").read_text()
    m = re.search(r"LEDGER_DIFF edge=(\d+) port=(\w+)", log)
    if mutation:
      if rc == 0 or not m:
        raise RuntimeError(f"{name}: no behavioral kill: {log[:500]}")
      results[name] = {
        "rc": rc,
        "edge": int(m[1]),
        "case": labels[int(m[1])],
        "port": m[2],
        "mutation_sha256": sha(mutation),
      }
    elif rc or f"LEDGER_DIFFERENTIAL_PASS edges={len(labels)} ports={len(outs)}" not in log:
      raise RuntimeError(log[:3000])
    else:
      results[name] = {"rc": rc, "edges": len(labels), "ports": len(outs)}
  receipt = {
    "verdict": "PASS",
    "method": "finite binary-input, pre-rising-edge differential; NOT unbounded refinement",
    "contexts": 2,
    "events_per_context": 32,
    "edges": len(labels),
    "output_port_samples": len(labels) * len(outs),
    "scenarios": sorted(set(labels)),
    "dut_sha256": sha(rtl),
    "package_sha256": sha(pkg),
    "spec_sha256": SPEC_SHA,
    "inputs_sha256": sha(out / "inputs.hex"),
    "oracle_sha256": sha(out / "expected.hex"),
    "results": results,
  }
  (out / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
  print(json.dumps(receipt))


if __name__ == "__main__":
  main()
