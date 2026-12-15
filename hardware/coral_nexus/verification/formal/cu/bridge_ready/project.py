"""Project the unchanged Core-facing vec_dbus_bridge acknowledgement expression.

Each comparison is one Boolean pin, including invalid-owner combinations. The
projection is not a claim about the clocked producer of done_owner or rdata.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def project(bridge: Path) -> str:
  text = re.sub(r"//[^\n]*", "", bridge.read_text())
  compact = re.sub(r"\s+", "", text)
  if (
    compact.count("vdbus_ready_o") != 2
    or compact.count("resp_match") != 3
    or "vdbus_ready_o=resp_match;" not in compact
    or "B_RESP=3'd3;" not in compact
  ):
    raise ValueError("expected one Core ready assignment from the B_RESP comparator")
  (expression,) = re.findall(r"assignresp_match=([^;]+);", compact)
  atoms = {
    "(st==B_RESP)": "responding",
    "vdbus_valid_i": "valid",
    "(vdbus_owner_i.ctx_slot==done_owner.ctx_slot)": "same_slot",
    "(vdbus_owner_i.ctx_generation==done_owner.ctx_generation)": "same_generation",
    "(vdbus_owner_i.owner_op_seq==done_owner.owner_op_seq)": "same_sequence",
    "(vdbus_owner_i.subop_id==done_owner.subop_id)": "same_subop",
    "(vdbus_addr_i==done_addr)": "same_address",
    "(vdbus_write_i==done_write)": "same_direction",
  }
  for atom, pin in atoms.items():
    if expression.count(atom) != 1:
      raise ValueError(f"missing, repeated or narrowed bridge comparison: {atom}")
    expression = expression.replace(atom, pin)
  interface = json.loads(Path(__file__).with_name("iface.json").read_bytes())
  if list(atoms.values()) != [p["name"] for p in interface["inputs"]]:
    raise ValueError("bridge predicate does not match frozen pins")
  inputs = ", ".join(atoms.values())
  return (
    "`default_nettype none\n"
    f"module cu_bridge_ready(input wire {inputs}, output wire ready);\n"
    f"  assign ready = {expression};\n"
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
