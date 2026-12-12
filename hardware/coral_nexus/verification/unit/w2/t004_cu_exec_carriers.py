"""Render CU execution carrier constants (v1 SV and Scala, separate v2 Scala selector).

The six v1 ``nexus.cu.*`` CSR addresses and the two
enabled reference matrix modes reach the RTL only through artifacts rendered here:

* ``protocol/generated/cu_exec_carriers.svh`` — module-scope ``localparam`` include
  (``CU_CSR_*`` addresses for the SV issue path, ``CU_FP32_*``/``CU_BF16_TK2_*`` mtype
  and vtype words for the approved-mode settlement check).
* ``rtl/scalar/CuExecCarrierParams.scala`` — the Chisel-side decode constants
  (addresses, per-carrier legal form, kind order) plus provenance digests.
* ``rtl/scalar/CuExecSelectorParams.scala`` — the separate T002 r3 extension.
  The allocator and literal vector audit must agree before rendering this file;
  neither of the two v1 consumers gains an address.

Nothing is typed by hand. Addresses come from ``scripts/lib/cu_carriers.py``
(``allocate`` over the legacy prefix + ``cu_declared``), the checked-in known-vector
corpus pins the allocation (every positive word must be reproduced bit-exactly by the
encoder below; address drift fails closed instead of being re-encoded), and the mode
words use exactly T003's enabled-mode selection rule (``cu_progress._reference_modes``).
``check`` re-renders the artifacts and compares byte-for-byte; any drift is a
regeneration event, never a silent edit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

W2 = Path(__file__).resolve().parent
H = W2.parents[2]  # hardware/coral_nexus

sys.path.insert(0, str(H / "scripts" / "lib"))
import cu_carriers  # noqa: E402

MODE_TABLES = H / "protocol/w3_vme_mode_tables_v1.json"
SVH = H / "protocol/generated/cu_exec_carriers.svh"
SCALA = H / "rtl/scalar/CuExecCarrierParams.scala"
SELECTOR = H / "rtl/scalar/CuExecSelectorParams.scala"

# The parent's SV consumer (cu_tile_issue.sv) names the module-scope localparams.
SVH_CSR_NAMES = {
    "nexus.cu.action.submit": "CU_CSR_ACTION_SUBMIT",
    "nexus.cu.param.l2_offset": "CU_CSR_PARAM_L2_OFFSET",
    "nexus.cu.param.frame_offset": "CU_CSR_PARAM_FRAME_OFFSET",
    "nexus.cu.param.length": "CU_CSR_PARAM_LENGTH",
    "nexus.cu.param.token": "CU_CSR_PARAM_TOKEN",
    "nexus.cu.chain.end": "CU_CSR_CHAIN_END",
}
# Declaration order of cu_carriers.yaml cu_declared == the allocation row order.
EXPECTED_ORDER = (
    "nexus.cu.action.submit",
    "nexus.cu.param.l2_offset",
    "nexus.cu.param.frame_offset",
    "nexus.cu.param.length",
    "nexus.cu.param.token",
    "nexus.cu.chain.end",
)
CSRRWI_FUNCT3 = 0b101
CSRRW_FUNCT3 = 0b001
MODE_NAMES = ("FP32-MAC", "BF16-MAC-TK2")


class RenderError(Exception):
  """Raised with a coded reason so tests can tell failure classes apart."""


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def carrier_allocation() -> list[dict]:
  """The six CU rows from the allocator, cross-checked against three witnesses."""
  rows, prefix_rows = cu_carriers.allocate()
  carriers = rows[len(prefix_rows):]
  names = tuple(row["name"] for row in carriers)
  if names != EXPECTED_ORDER:
    raise RenderError(
      "CU_DECLARATION_ORDER", f"allocated {names} != declared {EXPECTED_ORDER}"
    )
  alloc = {row["name"]: int(row["address"]) for row in carriers}
  vectors = cu_carriers.load_vectors()
  expected = {k: int(v, 16) for k, v in vectors["expected_addresses"].items()}
  if alloc != expected:
    raise RenderError(
      "VECTOR_ALLOCATION_DRIFT", f"allocator {alloc} != corpus pin {expected}"
    )
  # The module encoder must reproduce every positive corpus word bit-exactly.
  for vec in vectors["vectors"]:
    if vec["kind"] != "positive":
      continue
    fields = cu_carriers.decode(int(vec["word"], 16))
    if fields["opcode"] != cu_carriers.SYSTEM_OPCODE or fields["rd"] != 0:
      raise RenderError("POSITIVE_FORM", vec["id"])
    want_funct3 = (
      CSRRWI_FUNCT3
      if vec["csr_name"] in ("nexus.cu.action.submit", "nexus.cu.chain.end")
      else CSRRW_FUNCT3
    )
    if fields["funct3"] != want_funct3:
      raise RenderError("POSITIVE_FORM", vec["id"])
    if alloc[vec["csr_name"]] != fields["csr"]:
      raise RenderError("VECTOR_ALLOCATION_DRIFT", vec["id"])
    word = cu_carriers.encode(fields["csr"], fields["funct3"], fields["src"], 0)
    if f"{word:#010x}" != vec["word"]:
      raise RenderError("POSITIVE_WORD_MISMATCH", f"{vec['id']}: {word:#x}")
  return carriers


def reference_modes() -> dict[str, tuple[int, int]]:
  """T003's rule, mirrored: enabled reference modes by name (mtype, vtype)."""
  modes = {
    row["name"]: (int(row["mtype"]), int(row["vtype"]), bool(row["enabled"]))
    for row in json.loads(MODE_TABLES.read_bytes())["reference"]["modes"]
  }
  out: dict[str, tuple[int, int]] = {}
  for name in MODE_NAMES:
    if name not in modes:
      raise RenderError("MODE_MISSING", name)
    mtype, vtype, enabled = modes[name]
    if not enabled:
      raise RenderError("MODE_DISABLED", f"{name} is not an enabled reference mode")
    out[name] = (mtype, vtype)
  return out


def render_svh(carriers: list[dict], modes: dict[str, tuple[int, int]]) -> str:
  lines = [
    "// GENERATED by hardware/coral_nexus/verification/unit/w2/t004_cu_exec_carriers.py",
    "// from scripts/lib/cu_carriers.py (allocator + checked-in known-vector corpus) and",
    "// protocol/w3_vme_mode_tables_v1.json reference.modes (enabled-only, T003's",
    "// _reference_modes rule); do not edit. Module-scope include: localparams only,",
    "// no package, no timescale, no other include dependency.",
f"// provenance: cu_carriers.yaml sha256 {cu_carriers._sha(cu_carriers.CARRIERS_YAML)[:16]}...",
f"//             known vectors sha256 {cu_carriers._sha(cu_carriers.VECTORS_JSON)[:16]}...",
f"//             mode tables sha256 {_sha(MODE_TABLES)[:16]}...",
  ]
  for row in carriers:
    name = row["name"]
    form = "csrrwi rd=x0" if name in ("nexus.cu.action.submit", "nexus.cu.chain.end") else "csrrw rd=x0"
    lines.append(
      f"  localparam logic [11:0] {SVH_CSR_NAMES[name]} = 12'h{row['address']:03x};"
      f"  // {name} ({form}, only form)"
    )
  fp32, bf16 = modes["FP32-MAC"], modes["BF16-MAC-TK2"]
  lines += [
    f"  localparam logic [31:0] CU_FP32_MTYPE      = 32'h{fp32[0]:08x};"
    f"  // reference mode FP32-MAC (seed/drain only)",
    f"  localparam logic [31:0] CU_FP32_VTYPE      = 32'h{fp32[1]:08x};",
    f"  localparam logic [31:0] CU_BF16_TK2_MTYPE  = 32'h{bf16[0]:08x};"
    f"  // reference mode BF16-MAC-TK2 (even-K pair)",
    f"  localparam logic [31:0] CU_BF16_TK2_VTYPE  = 32'h{bf16[1]:08x};",
  ]
  return "\n".join(lines) + "\n"


def render_scala(carriers: list[dict], modes: dict[str, tuple[int, int]]) -> str:
  names = [row["name"] for row in carriers]
  addrs = [int(row["address"]) for row in carriers]
  csrrwi_only = [
    name in ("nexus.cu.action.submit", "nexus.cu.chain.end") for name in names
  ]
  fp32, bf16 = modes["FP32-MAC"], modes["BF16-MAC-TK2"]
  prov = {
    "cu_carriers_py": _sha(Path(cu_carriers.__file__)),
    "cu_carriers_yaml": cu_carriers._sha(cu_carriers.CARRIERS_YAML),
    "known_vectors": cu_carriers._sha(cu_carriers.VECTORS_JSON),
    "csr_name_map": cu_carriers._sha(cu_carriers.CSR_MAP),
    "cn_layout": cu_carriers._sha(cu_carriers.LAYOUT),
    "mode_tables": _sha(MODE_TABLES),
    "cu_exec_carriers_svh": _sha(SVH),
  }
  body = [
    "// GENERATED by hardware/coral_nexus/verification/unit/w2/t004_cu_exec_carriers.py;",
    "// do not edit. A consumer, never an authority: the six nexus.cu.* CSR addresses",
    "// come from scripts/lib/cu_carriers.py allocate() (legacy prefix + cu_declared,",
    "// pinned by the checked-in known-vector corpus) and the reference matrix-mode words",
    "// from protocol/w3_vme_mode_tables_v1.json enabled reference.modes (T003's rule).",
    "package coralnpu",
    "",
    "object CuExecCarrierParams {",
    "  // Carrier order == the cu_carriers.yaml cu_declared order; also the decode",
    "  // kind index. The two index carriers are CSRRWI-only; the four params CSRRW-only.",
    "  val count: Int = 6",
    f"  val csrNames: Seq[String] = Seq({', '.join(json.dumps(n) for n in names)})",
    f"  val csrAddresses: Seq[Int] = Seq({', '.join(f'0x{a:03x}' for a in addrs)})",
    f"  val csrrwiOnly: Seq[Boolean] = Seq({', '.join(str(b).lower() for b in csrrwi_only)})",
    "  // Decode kind indices (stable across regeneration because the order is pinned).",
    "  val KIND_ACTION_SUBMIT: Int = 0",
    "  val KIND_CHAIN_END: Int = 5",
    "  val KIND_PARAM_L2_OFFSET: Int = 1",
    "  val KIND_PARAM_FRAME_OFFSET: Int = 2",
    "  val KIND_PARAM_LENGTH: Int = 3",
    "  val KIND_PARAM_TOKEN: Int = 4",
    "  // Reference matrix-mode words of the approved settle check (same source as the",
    "  // CU_FP32_* / CU_BF16_TK2_* localparams of cu_exec_carriers.svh).",
    f"  val fp32Mtype: Int = 0x{fp32[0]:08x}",
    f"  val fp32Vtype: Int = 0x{fp32[1]:08x}",
    f"  val bf16Tk2Mtype: Int = 0x{bf16[0]:08x}",
    f"  val bf16Tk2Vtype: Int = 0x{bf16[1]:08x}",
    "  // Provenance of this rendering; drift in any of them is a regeneration event.",
  ]
  camel = {
    "cu_carriers_py": "cuCarriersPy",
    "cu_carriers_yaml": "cuCarriersYaml",
    "known_vectors": "knownVectors",
    "csr_name_map": "csrNameMap",
    "cn_layout": "cnLayout",
    "mode_tables": "modeTables",
    "cu_exec_carriers_svh": "cuExecCarriersSvh",
  }
  for key, digest in prov.items():
    body.append(f'  val {camel[key]}Sha256: String = "{digest}"')
  body += [
    "  require(csrNames.length == count && csrAddresses.length == count)",
    "  require(csrNames(KIND_ACTION_SUBMIT) == \"nexus.cu.action.submit\")",
    "  require(csrNames(KIND_CHAIN_END) == \"nexus.cu.chain.end\")",
    "  require(!csrrwiOnly(KIND_PARAM_L2_OFFSET) && csrrwiOnly(KIND_CHAIN_END))",
    "}",
    "",
  ]
  return "\n".join(body)


def render_selector() -> str:
  report = cu_carriers.audit_operation()
  return f"""// GENERATED by hardware/coral_nexus/verification/unit/w2/t004_cu_exec_carriers.py;
// T002 r3, {report["csr"]}. Only the multi emission appends this kind.
package coralnpu

object CuExecSelectorParams {{
  val csrAddress: Int = 0x{report["address"]:03x}
  val kind: Int = CuExecCarrierParams.count
  val knownVectorsSha256: String = "{report["corpus_sha256"]}"
  require(kind < 8 && !CuExecCarrierParams.csrAddresses.contains(csrAddress))
}}
"""


def write_all() -> None:
  carriers = carrier_allocation()
  modes = reference_modes()
  SVH.parent.mkdir(parents=True, exist_ok=True)
  SVH.write_text(render_svh(carriers, modes))
  SCALA.write_text(render_scala(carriers, modes))
  SELECTOR.write_text(render_selector())


def check_all() -> list[str]:
  carriers = carrier_allocation()
  modes = reference_modes()
  errors = []
  for path, want in (
    (SVH, render_svh(carriers, modes)),
    (SCALA, render_scala(carriers, modes)),
    (SELECTOR, render_selector()),
  ):
    if not path.exists():
      errors.append(f"{path.name}: missing")
    elif path.read_text() != want:
      errors.append(f"{path.name}: stale (inputs changed or hand-edited)")
  return errors


def main() -> int:
  ap = argparse.ArgumentParser(description=__doc__)
  ap.add_argument("mode", choices=["write", "check"])
  args = ap.parse_args()
  if args.mode == "write":
    write_all()
    print(f"wrote {SVH}")
    print(f"wrote {SCALA}")
    print(f"wrote {SELECTOR}")
    return 0
  errors = check_all()
  for err in errors:
    print(f"error: {err}", file=sys.stderr)
  return 1 if errors else 0


if __name__ == "__main__":
  raise SystemExit(main())
