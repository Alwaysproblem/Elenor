"""Project the actual combinational SCore flag exports for check_leaf.py.

The only transformations on a driver are alpha-renaming ports and collapsing
whitespace. Refuse new logic, internal nets or non-identical lane projections
rather than proving one selected lane on behalf of a different producer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

FIELDS = {
  "owner_ctx_slot": "ctx_i",
  "rob_tag_rob_slot": "slot_i",
  "rob_tag_slot_generation": "reuse_i",
  "owner_owner_op_seq": "seq_i",
  "owner_ctx_generation": "gen_i",
}


def project(source: Path, interface: dict) -> tuple[str, dict]:
  text = source.read_text()
  (core,) = re.findall(r"^module SCore\((.*?)^endmodule", text, re.M | re.S)
  header, body = core.split(");", 1)
  ports = {}
  direction = ""
  width = 0
  for declaration in header.split(","):
    declaration = declaration.strip()
    m = re.fullmatch(r"(input|output)\s+(?:\[(\d+):0\]\s+)?(\w+)", declaration)
    if m:
      direction, msb, name = m.groups()
      width = int(msb or 0) + 1
    elif direction and declaration.isidentifier():
      name = declaration
    else:
      raise ValueError(f"unsupported SCore port: {declaration}")
    ports[name] = direction, width
  widths = {p["name"]: p["width"] for p in interface["inputs"]}
  drivers = re.findall(r"\bassign\s+(io_ctx_cn(Zvt)?FlagsTag_(\d+))\s*=\s*([^;]+);", body)
  outputs = {f"io_ctx_cn{kind}FlagsTag_{lane}" for kind in ("", "Zvt") for lane in range(4)}
  if {driver[0] for driver in drivers} != outputs or len(drivers) != len(outputs):
    raise ValueError(f"unexpected C2 flag exports in {source.name}")
  equations = set()
  for out, zvt, lane, rhs in drivers:
    if ports[out] != ("output", 64):
      raise ValueError(f"wrong output width: {out}")
    stem = "matrixFlags" if zvt else "nativeFlags"
    names = {f"io_rvvcore_{stem}_{lane}_bits_{k}": v for k, v in FIELDS.items()}
    for name, canonical in names.items():
      if ports[name] != ("input", widths[canonical]):
        raise ValueError(f"wrong input shape: {name}")
    # Only direct concatenation, literal padding and the same lane's inputs.
    tokens = re.sub(r"\s+", "", rhs)
    if not (tokens.startswith("{") and tokens.endswith("}")):
      raise ValueError(f"unsupported flag driver: {out}")
    terms = [t if re.fullmatch(r"\d+'h[0-9a-fA-F]+", t) else names[t] for t in tokens[1:-1].split(",")]
    equations.add("{" + ",".join(terms) + "}")
  (equation,) = equations
  return equation, {"sha256": hashlib.sha256(text.encode()).hexdigest(), "ports": sorted(outputs)}


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("emissions", type=Path)
  parser.add_argument("out", type=Path)
  args = parser.parse_args()
  interface = json.loads(Path(__file__).with_name("iface.json").read_bytes())
  records = {}
  equations = set()
  for flavor in ("native", "cu_exec_n1", "cu_exec_multi"):
    equation, records[flavor] = project(args.emissions / f"{flavor}.sv", interface)
    equations.add(equation)
  (rhs,) = equations
  inputs = [f"input [{p['width'] - 1}:0] {p['name']}" for p in interface["inputs"]]
  ports = ", ".join([*inputs, "output [63:0] tag_o"])
  source = f"module flag_export({ports});\n  assign tag_o = {rhs};\nendmodule\n"
  args.out.write_text(source)
  print(json.dumps({"emissions": records, "projected_sha256": hashlib.sha256(source.encode()).hexdigest()}))


if __name__ == "__main__":
  main()
