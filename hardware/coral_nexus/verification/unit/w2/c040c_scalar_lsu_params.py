"""Render C040c's Scala consumer of the sealed LSU credit cap and the C031 transport encoding.

The Nexus scalar LSU port (``rtl/scalar/NexusScalarLsu.scala``) never copies a capacity or a
completion encoding by hand. This module renders
``rtl/scalar/NexusScalarLsuParams.scala`` from artifacts that must agree before anything is
built, all read back under the current joint seal (``protocol/PROTOCOL_FREEZE.json``):

* ``rtl/memory/c031_lsu_pkg.sv`` — the private transport field widths of ``owner_t``,
  ``request_t`` and ``completion_t`` and the ``COMPLETED`` / ``ISOLATED`` / ``FAULTED`` and
  ``ERR_*`` encodings. The widths are asserted to be the exact private C031 transport
  (ctx_slot 32, generation 16, sequence 32, subop 8; pc/address/data 32, rd 5, byte_count 3;
  final_state 2, error 4): a changed package is a regeneration event, never a silent drift.
* ``rtl/memory/c029_params_pkg.sv`` — ``LSU_CREDIT_CAP`` (the per-Context record bound of
  the real LSU) and the sealed ``C1`` / ``C2`` Context counts and fingerprints.
* ``configs/w4_capacity_decisions.yaml`` — the sealed decision
  ``per_ctx_outstanding_credit_cap``; it must equal ``LSU_CREDIT_CAP``.
* ``configs/cs1_c1.yaml`` and ``configs/cs1_c2.yaml`` — the frozen C019 targets the emission
  selects (Context count and constraints fingerprint), cross-checked against the C029
  package and against the existing generated consumer ``rtl/scalar/C028TargetParams.scala``.

``check`` rejects a missing or stale consumer; the C040c runner calls it before materializing
anything. The Scala object is a consumer, not an authority.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

W2 = Path(__file__).resolve().parent
H = W2.parents[2]
sys.path.insert(0, str(H / "protocol"))

import freeze_check as fc  # noqa: E402

OUTPUT = H / "rtl/scalar/NexusScalarLsuParams.scala"
PARAMS_PKG = H / "rtl/memory/c029_params_pkg.sv"
LSU_PKG = H / "rtl/memory/c031_lsu_pkg.sv"
DECISIONS = H / "configs/w4_capacity_decisions.yaml"
TARGETS = (H / "configs/cs1_c1.yaml", H / "configs/cs1_c2.yaml")
TARGET_PARAMS = H / "rtl/scalar/C028TargetParams.scala"
SEAL = H / "protocol/PROTOCOL_FREEZE.json"

# The private C031 transport, stated once here so a changed package fails closed.
OWNER_WIDTHS = {"ctx_slot": 32, "ctx_generation": 16, "owner_op_seq": 32, "subop_id": 8}
REQUEST_WIDTHS = {
  "owner": 88,
  "pc": 32,
  "address": 32,
  "data": 32,
  "rd": 5,
  "byte_count": 3,
  "write": 1,
  "unsigned_load": 1,
  "float_reg": 1,
  "fence": 1,
}
COMPLETION_WIDTHS = {
  "owner": 88,
  "pc": 32,
  "data": 32,
  "rd": 5,
  "write": 1,
  "float_reg": 1,
  "final_state": 2,
  "error": 4,
}
FINAL_STATES = {"COMPLETED": 0, "ISOLATED": 1, "FAULTED": 2}
ERRORS = {
  "ERR_NONE": 0,
  "ERR_OWNER": 1,
  "ERR_RANGE": 2,
  "ERR_PERMISSION": 3,
  "ERR_UNINITIALIZED": 4,
  "ERR_MEMORY": 5,
}

_RE_INT = r"localparam\s+(?:int\s+)?(?:unsigned\s+)?{name}\s*=\s*(\d+)\s*;"
_RE_SHA = r'localparam\s+string\s+{name}\s*=\s*"([0-9a-f]{{64}})"\s*;'
_RE_STRUCT = re.compile(r"typedef struct packed \{(.*?)\} (\w+);", re.S)
_RE_FIELD = re.compile(r"^\s*logic\s*(?:\[(\d+):0\])?\s*([^;]+);")
_RE_FINAL = re.compile(r"\b([A-Z]+)\s*=\s*2'd(\d)\b")
_RE_ERROR = re.compile(r"\b(ERR_[A-Z]+)\s*=\s*4'd(\d)\b")
_RE_TARGET_COUNTS = re.compile(r"val contextCounts: Seq\[Int\] = Seq\(([^)]*)\)")


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _localparam_int(text: str, name: str) -> int:
  match = re.search(_RE_INT.format(name=name), text)
  if not match:
    raise ValueError(f"{name}: no integer localparam")
  return int(match[1])


def _localparam_sha(text: str, name: str) -> str:
  match = re.search(_RE_SHA.format(name=name), text)
  if not match:
    raise ValueError(f"{name}: no sha256 localparam")
  return match[1]


def _struct_widths(text: str, name: str) -> dict[str, int]:
  for body, struct in _RE_STRUCT.findall(text):
    if struct != name:
      continue
    widths: dict[str, int] = {}
    for line in body.splitlines():
      field = _RE_FIELD.match(line)
      if not field:
        continue
      width = int(field[1]) + 1 if field[1] else 1
      for member in field[2].split(","):
        widths[member.strip()] = width
    return widths
  raise ValueError(f"{name}: struct not found")


def _require_exact(got: dict[str, int], want: dict[str, int], what: str) -> None:
  if got != want:
    raise ValueError(f"{what}: transport is {got}, not the private C031 transport {want}")


def parameters() -> dict[str, Any]:
  errors = fc.verify_seal()
  if errors:
    raise ValueError("C040c requires the current sealed protocol: " + "; ".join(errors))
  try:
    lsu_pkg = LSU_PKG.read_text()
    params_pkg = PARAMS_PKG.read_text()
    decisions = yaml.safe_load(DECISIONS.read_text())["decisions"]
    credit = decisions["per_ctx_outstanding_credit_cap"]
    targets = [yaml.safe_load(path.read_text()) for path in TARGETS]
  except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as exc:
    raise ValueError(f"the C040c inputs are unreadable ({exc})") from exc
  owner = _struct_widths(lsu_pkg, "owner_t")
  _require_exact(owner, OWNER_WIDTHS, "c031_lsu_pkg owner_t")
  request = _struct_widths(lsu_pkg, "request_t")
  request["owner"] = sum(owner.values())
  _require_exact(request, REQUEST_WIDTHS, "c031_lsu_pkg request_t")
  completion = _struct_widths(lsu_pkg, "completion_t")
  completion["owner"] = sum(owner.values())
  _require_exact(completion, COMPLETION_WIDTHS, "c031_lsu_pkg completion_t")
  finals = dict(FINAL_STATES)
  found_final = {name: int(value) for name, value in _RE_FINAL.findall(lsu_pkg)}
  found_error = {name: int(value) for name, value in _RE_ERROR.findall(lsu_pkg)}
  if found_final != finals or found_error != ERRORS:
    raise ValueError(
      f"{LSU_PKG}: completion encoding is not the expected {{final: {found_final}, error: {found_error}}}"
    )
  if credit.get("unit") != "entries":
    raise ValueError("per_ctx_outstanding_credit_cap: unit is not entries")
  credit_cap = _localparam_int(params_pkg, "LSU_CREDIT_CAP")
  if isinstance(credit.get("value"), bool) or credit.get("value") != credit_cap:
    raise ValueError(
      f"per_ctx_outstanding_credit_cap={credit.get('value')!r} "
      f"!= c029_params_pkg LSU_CREDIT_CAP={credit_cap}"
    )
  names: list[str] = []
  counts: list[int] = []
  fingerprints: dict[str, str] = {}
  for target in targets:
    name = str(target["name"])
    count = int(target["constraints"]["context_count"])
    if name not in ("cs1_c1", "cs1_c2") or count not in (1, 2) or name != f"cs1_c{count}":
      raise ValueError(f"{name}: not a sealed C019 target with Context count {{1, 2}}")
    if (
      _localparam_int(params_pkg, f"C{count}_CONTEXTS") != count
      or _localparam_sha(params_pkg, f"C{count}_TARGET_SHA256")
      != target["fingerprints"]["constraints_sha256"]
    ):
      raise ValueError(f"{name}: c029_params_pkg does not carry this target")
    names.append(name)
    counts.append(count)
    fingerprints[name] = str(target["fingerprints"]["constraints_sha256"])
  consumer = _RE_TARGET_COUNTS.search(TARGET_PARAMS.read_text())
  if not consumer or [int(value) for value in consumer[1].split(",")] != counts:
    raise ValueError(f"{TARGET_PARAMS}: the generated C019 consumer disagrees with {names}")
  return {
    "owner": owner,
    "request": request,
    "completion": completion,
    "final": finals,
    "errors": ERRORS,
    "credit_cap": credit_cap,
    "target_names": names,
    "context_counts": counts,
    "target_fingerprints": fingerprints,
    "lsu_pkg_sha256": _sha(LSU_PKG),
    "params_pkg_sha256": _sha(PARAMS_PKG),
    "decisions_sha256": _sha(DECISIONS),
    "seal_sha256": _sha(SEAL),
  }


def render() -> str:
  v = parameters()
  owner, request, completion = v["owner"], v["request"], v["completion"]
  names = ", ".join(json.dumps(name) for name in v["target_names"])
  counts = ", ".join(str(count) for count in v["context_counts"])
  fingerprints = ",\n".join(
    f"    {json.dumps(name)} -> {json.dumps(v['target_fingerprints'][name])}"
    for name in v["target_names"]
  )
  return (
    "// GENERATED by hardware/coral_nexus/verification/unit/w2/c040c_scalar_lsu_params.py from\n"
    "// the sealed C019/C020 inputs and the C031 private LSU package; do not edit.\n"
    "// A consumer, not an authority: the C031 transport, the sealed per-Context credit\n"
    "// decision and the C019 targets agreed under the sealed protocol before this file was\n"
    "// rendered. Widths and encodings are the private C031 transport, never a wire ABI.\n"
    "package coralnpu\n\n"
    "object NexusScalarLsuParams {\n"
    "  // c031_lsu_pkg owner_t / request_t / completion_t field widths.\n"
    f"  val ctxSlotBits: Int = {owner['ctx_slot']}\n"
    f"  val ctxGenerationBits: Int = {owner['ctx_generation']}\n"
    f"  val ownerOpSeqBits: Int = {owner['owner_op_seq']}\n"
    f"  val subopIdBits: Int = {owner['subop_id']}\n"
    f"  val pcBits: Int = {request['pc']}\n"
    f"  val addressBits: Int = {request['address']}\n"
    f"  val dataBits: Int = {request['data']}\n"
    f"  val rdBits: Int = {request['rd']}\n"
    f"  val byteCountBits: Int = {request['byte_count']}\n"
    f"  val finalStateBits: Int = {completion['final_state']}\n"
    f"  val errorBits: Int = {completion['error']}\n"
    "  // c031_lsu_pkg completion_t final_state encoding.\n"
    + "".join(f"  val FINAL_{name}: Int = {value}\n" for name, value in v["final"].items())
    + "  // c031_lsu_pkg completion_t error encoding.\n"
    + "".join(f"  val {name}: Int = {value}\n" for name, value in v["errors"].items())
    + "  // Per-Context record table depth: the sealed per_ctx_outstanding_credit_cap, which must\n"
    + "  // equal c029_params_pkg LSU_CREDIT_CAP (the record bound of the real C031 LSU).\n"
    + f"  val creditCap: Int = {v['credit_cap']}\n"
    + "  // Frozen C019 targets the emission selects (also rtl/scalar/C028TargetParams.scala).\n"
    + f"  val targetNames: Seq[String] = Seq({names})\n"
    + f"  val contextCounts: Seq[Int] = Seq({counts})\n"
    + "  val targetFingerprints: Map[String, String] = Map(\n"
    + f"{fingerprints}\n"
    + "  )\n"
    + "  // Provenance of this rendering; drift in any of them is a regeneration event.\n"
    + f"  val lsuPkgSha256: String = {json.dumps(v['lsu_pkg_sha256'])}\n"
    + f"  val paramsPkgSha256: String = {json.dumps(v['params_pkg_sha256'])}\n"
    + f"  val decisionsSha256: String = {json.dumps(v['decisions_sha256'])}\n"
    + f"  val sealSha256: String = {json.dumps(v['seal_sha256'])}\n"
    + "}\n"
  )


def check() -> None:
  expected = render()
  if not OUTPUT.is_file() or OUTPUT.read_text() != expected:
    raise ValueError(
      f"{OUTPUT}: missing or stale C031 LSU consumer; regenerate before building C040c"
    )


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--check", action="store_true")
  args = parser.parse_args()
  try:
    if args.check:
      check()
    else:
      OUTPUT.write_text(render())
  except ValueError as exc:
    parser.exit(1, f"c040c_scalar_lsu_params: {exc}\n")
  print("c040c_scalar_lsu_params: ok")


if __name__ == "__main__":
  main()
