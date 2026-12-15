"""Select one EEW16 zero extension and the fixed SLL-by-16 data wires.

Both shifter implementations must agree on this path. This is a combinational
projection after operand selection, not a proof of decode, issue or writeback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def project(rvv: Path) -> tuple[str, dict[str, str]]:
  sources: dict[str, str] = {}

  def read(name: str, *anchors: str) -> str:
    data = (rvv / name).read_bytes()
    sources[name] = hashlib.sha256(data).hexdigest()
    body = re.sub(r"\s+", "", re.sub(r"//[^\n]*", "", data.decode()))
    for anchor in anchors:
      if anchor not in body:
        raise ValueError(f"{name}: unrecognized {anchor}")
    return body

  read("inc/rvv_backend_define.svh", "`defineHWORD_WIDTH16", "`defineWORD_WIDTH32")
  ext = read(
    "design/rvv_backend_alu_unit_other.sv",
    "VZEXT_VF2,VSEXT_VF2:beginif(uop_index[0]==1'b0)src2_data={2{vs2_data[0+:`VLEN/2]}};"
    "elsesrc2_data={2{vs2_data[`VLEN/2+:`VLEN/2]}};",
    "result_data=result_data_extend;",
  )
  case = ext.split("begin:EXE_EXTEND", 1)[1].split("VZEXT_VF2:begin", 1)[1].split("endcase", 1)[0]
  (rhs,) = re.findall(r"EEW16:beginresult_data_extend\[j\*`WORD_WIDTH\+:`WORD_WIDTH\]=([^;]+);", case)
  lane = "src2_data[j*`HWORD_WIDTH+:`HWORD_WIDTH]"
  if not re.fullmatch(r"\{16'b[01]+," + re.escape(lane) + r"\}", rhs):
    raise ValueError("not a single-lane extension")
  extension = rhs.replace(lane, "half_i")

  # The conventional barrel is 64 bits with the source in bits 63:32.
  # SLL(16) selects stage 4 only; output [63:32] selects input [47:16].
  read(
    "design/rvv_backend_alu_unit_shift.sv",
    "VSLL:beginshift_mode=SHIFT_SLL;",
    "barrel_shifter#(.DATA_WIDTH(`WORD_WIDTH*2))shifter32(.din({src2_data32[j],`WORD_WIDTH'b0}),"
    ".shift_amount({1'b0,shift_amount32[j]}),.shift_mode(shift_mode),"
    ".dout({product32_tmp[j],round_bits32_tmp[j]}))",
    "product32[i]=product32_tmp[i];",
  )
  read(
    "common/barrel_shifter.sv",
    "localparamSHIFT_AMOUNT=1<<j;",
    "if(shift_amount[j])begincase(shift_mode)SHIFT_SLL:stage[j+1]="
    "{stage[j][DATA_WIDTH-1-SHIFT_AMOUNT:0],{SHIFT_AMOUNT{1'b0}}};",
    "elsebeginstage[j+1]=stage[j];",
  )
  # On the structural path the low two radix-4 selectors are both zero.
  read(
    "design/rvv_backend_alu_shift_datapath.sv",
    "assignshift_is_left=is_vsll;",
    "barrel_shifter_tree#(.DATA_WIDTH(32))u_shf32(.din(src2_data32[k]),"
    ".shift_amount(shift_amount32[k]),.shift_mode(shift_mode),.dout(product32_raw[k]))",
  )
  tree = read("common/barrel_shifter_tree.sv").split("begin:gen_w32", 1)[1].split("begin:gen_w16", 1)[0]
  for path in (
    "2'd0:l_stg0=din;",
    "2'd0:l_stg1=l_stg0;",
    "assigndout=(shift_mode==ShiftSll)?l_stg2:r_stg2;",
  ):
    if path not in tree:
      raise ValueError(f"unexpected structural shifter: {path}")
  (high,) = re.findall(r"if\(shift_amount\[4\]\)beginl_stg2=([^;]+);", tree)
  if high != "{l_stg1[15:0],16'b0}":
    raise ValueError("structural and conventional shifts disagree")
  shifted = high.replace("l_stg1[15:0]", "half_i")
  return (
    "module integer_widen(input wire [15:0] half_i, output wire [31:0] extended_o, "
    "output wire [31:0] wide_o);\n"
    f"  assign extended_o = {extension};\n"
    f"  assign wide_o = {shifted};\n"
    "endmodule\n",
    sources,
  )


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("rvv", type=Path)
  parser.add_argument("out", type=Path)
  args = parser.parse_args()
  text, pins = project(args.rvv)
  with args.out.open("x") as target:
    target.write(text)
  print(json.dumps({"sources": pins, "projected_sha256": hashlib.sha256(text.encode()).hexdigest()}))
