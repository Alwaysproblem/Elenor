"""Generate compile-time RV32 and elaboration-time SV checks for the r3 selector.

These consumers test recognition, not an execution-capable library. The address
is allocated from the joined declarations; the vectors are independent pins.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import cu_carriers as carriers
import cu_targets
import yaml

PROTOCOL = Path(__file__).resolve().parents[2] / "protocol"


def emit(doc: dict[str, Any], files: dict[str, str]) -> dict[str, Any] | None:
  if doc["name"] == "cu_c2_n1":
    return None
  name = doc["name"]
  contract = (PROTOCOL / "cu_operation_v2.yaml").read_bytes()
  rules = yaml.safe_load(contract)
  if name == cu_targets.QUAD_TARGET:
    profile = cu_targets.quad_profile()
    if profile["policy"] != rules["policy"]["schema"]:
      raise ValueError("quad extension must use the unchanged operation policy")
  elif name not in rules["compatibility"]["targets"]:
    raise ValueError(f"unapproved operation target: {name}")
  audit = carriers.audit_operation()
  csr = audit["address"]
  corpus = (PROTOCOL / "cu_operation_known_vectors_v2.json").read_bytes()
  cases = json.loads(corpus)["vectors"]
  # All bits except uimm5 are fixed by the allocated write-only Zicsr form.
  mask = 0xFFFFFFFF ^ (31 << 15)
  form = carriers.encode(0, carriers.CSRRWI_FUNCT3, 0)
  c = [
    f"#define CU_SELECT_CSR {csr}u",
    f"#define CU_SELECT_ACCEPT(w,n) ((((w) & {mask:#x}u) == ((CU_SELECT_CSR << 20) | {form:#x}u)) && "
    f"((((w) >> 15) & 31u) < (n)) && ((n) <= CN_{name.upper()}_ACTION_TABLE_ENTRIES))",
  ]
  sv = [
    f"  localparam logic [11:0] CU_SELECT_CSR = 12'd{csr};",
    "  function automatic logic select_ok(input logic [31:0] w, input int n);",
    "    return w[31:20]==CU_SELECT_CSR && w[14:12]==3'b101 && w[11:7]=='0 &&",
    "           w[6:0]==7'b1110011 && int'(w[19:15])<n && n<=ACTION_TABLE_ENTRIES;",
    "  endfunction",
  ]
  for test in cases:
    word = int(test["word"], 16)
    count = test["operation_table_size"]
    expected = int(test["expect"] == "accept")
    c.append(f'_Static_assert(CU_SELECT_ACCEPT({word:#x}u, {count}) == {expected}, "selector");')
    sv.append(f"  if (select_ok(32'h{word:08x}, {count}) != 1'b{expected}) $error(\"selector\");")
  files[f"{name}_cu_consumer.c"] += "\n".join([*c, ""])
  source = f"{name}_cu_target_consumer.sv"
  head, end = files[source].rsplit("endmodule", 1)
  files[source] = head + "\n".join([*sv, "endmodule"]) + end
  receipt = {
    "policy": rules["policy"]["schema"],
    "csr": csr,
    "vectors": len(cases),
    "contract_sha256": hashlib.sha256(contract).hexdigest(),
    "corpus_sha256": audit["corpus_sha256"],
  }
  if name == cu_targets.QUAD_TARGET:
    receipt["extension_sha256"] = hashlib.sha256(cu_targets.QUAD.read_bytes()).hexdigest()
  return receipt
