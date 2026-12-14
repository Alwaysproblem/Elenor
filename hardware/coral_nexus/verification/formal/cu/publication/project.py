"""Extract cu_tile_issue's decoded OUTPUT_READY guard; not a proof of decoding or ledger state."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def project(source: Path) -> str:
  # Both C2 slots have the same controller. Treat the selected slot as an input,
  # not as slot zero. Reject new default behavior or an unmodelled pass driver.
  text = re.sub(r"//[^\n]*", "", source.read_text())
  compact = re.sub(r"\s+", "", text)
  for declaration in (
    "wire[4:0]index=inst_i[19:15];",
    "inputlogic[15:0]issue_gen_i,",
    "[C-1:0]current_i,",
    "logic[C-1:0][1:0]phases;",
    "wiresignal_phase=present&&iw&&csr==12'(CN_CSR_NEXUS_PHASE_SIGNAL);",
    "inputlogic[31:0]input_mask_i,output_mask_i,",
    "always_combbeginlegacy_pass_o=0;ready_o=0;fault_o=0;rsp_o=RSP_OK;if(present)beginif(!live)fault_o=1;",
    "logic[C-1:0][31:0]consumed;",
  ):
    if compact.count(declaration) != 1:
      raise ValueError(f"unexpected cu_tile_issue declaration or dispatch: {declaration}")
  if compact.count("legacy_pass_o=") != 3 or "legacy_pass_o<=" in compact:
    raise ValueError("unexpected phase pass driver")
  (live,) = re.findall(r"\bwire\s+live\s*=\s*([^;]+);", text)
  (guard,) = re.findall(
    r"else\s+if\s*\(signal_phase\)\s*begin\s*if\s*\(([^;]+)\)\s*fault_o=1;\s*"
    r"else\s+legacy_pass_o=1;\s*end\s+else\s+if\s*\(stop\)",
    text,
  )
  live = live.replace("current_i[ctx_i]", "current_i").replace(
    "owner_i[ctx_i].ctx.ctx_generation[15:0]", "owner_gen_i"
  )
  guard = guard.replace("phases[ctx_i]", "phases_i").replace("consumed[ctx_i]", "consumed_i")
  interface = json.loads(Path(__file__).with_name("iface.json").read_bytes())
  ports = [f"input [{p['width'] - 1}:0] {p['name']}" for p in interface["inputs"]]
  # The CSR immediate is 1 for OUTPUT_READY. The other branch's input mask is
  # dead under this specialization; no event, acknowledgement or generation is fixed.
  return (
    "`default_nettype none\n"
    f"module cu_output_release({', '.join(ports)}, output publish_o);\n"
    "  localparam [4:0] index = 5'd1;\n"
    "  localparam [31:0] input_mask_i = 32'b0;\n"
    f"  wire live = {live};\n"
    f"  assign publish_o = live && !({guard});\n"
    "endmodule\n"
  )


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("source", type=Path)
  parser.add_argument("out", type=Path)
  args = parser.parse_args()
  code = project(args.source).encode()
  with args.out.open("xb") as stream:
    stream.write(code)
  print(json.dumps({
    "source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest(),
    "projected_sha256": hashlib.sha256(code).hexdigest(),
  }))


if __name__ == "__main__":
  main()
