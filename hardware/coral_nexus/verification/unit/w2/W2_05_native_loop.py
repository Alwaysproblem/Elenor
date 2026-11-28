"""C041 / W2-05: strict independent-oracle grading of a real oneTile scalar cosim capture.

For every Context launch of a sealed `cn cosim` capture this runner

1. authenticates the actual sealed package through the C037 Loader (`scalar_ctl_run.load_case`);
2. re-executes the published `image.elf` on the pinned C021 Spike reference with the accepted
   owner key, the Frame guest VA and the actual L2 placement taken from the launch specification
   (`cn_native_oracle_launch/v1`). Nothing that forms an expectation is read from the RTL retire
   stream and no key is ever inferred by matching PCs;
3. grades the capture; every component is compared or reported as an explicit non-PASS item:
   the per-Context ordered retire records field by field, the native launch observation against
   the Frame guest VA, and the terminal state (all 32 GPRs, all 32 FPRs, the required CSRs, the
   defined Frame bytes and the Group-L2/HBM bytes) against a genuine architectural dump only.

Record encoding authority: `rtl/top/coral_tile_scalar_top.sv` `g_retire` (`rec[511:0]`, 16
little-endian u32 words exported verbatim as `CN_REC_RETIRE`) and the RetirementBuffer debug
destination `idx` (`RetirementBuffer.scala` dispatch: GPR 0..31, FPR 32 + rd, vector 64 + vd,
store 126, no-write 127; a trapping lane reports no-write and zero data).

Address environment: the DUT launch register `a0` is the Frame window guest VA. Spike is flat,
so the oracle materialises the Frame at exactly that VA: no translation, no exempted register;
`x10` is compared bit-exact against Spike. The guest VA must agree with the per-run manifest
(`manifest.owners[i].frame_guest_va` when present) and with the native launch observation in the
dump, and must share no byte with the image or the L2 ranges. A legacy capture whose Frame sits
under its own text (C040: VA 0 with slot A at 0) is reported as `ADDRESS_ENV_OVERLAP`. Frame bytes
are compared only where the architecture defines them (descriptor ranges plus the declared
private ranges), never the padding Spike seeds for its own diagnostics.

Attestation: a PASS needs the sealed capture trio (`manifest.json`, `report.json`,
`run_end.json`; `retirements.jsonl` sealed by the report), `manifest.owners[]` with the
per-Context golden hashes and L2 placement, the package identity of every owner, and a case
report (`cn_capture_case_report/v1`: `variant` P1|PN, `capture_seal.retirements_sha256`,
`capture_seal.arch_dump_sha256`) sealing the exact capture. A legacy sealed trio alone is not
sufficient.

Paths: absolute as given; `target.config` and `package.*` relative to the repository root;
`run.dir`, `input.file`, `expected_output.file`, `observed.arch_dump.path` and `case.report`
relative to the launch specification's directory; a dump's memory `file` entries relative to
the dump's own directory.

CLI: `W2_05_native_loop.py --launch-spec SPEC --out DIR` writes `oracle_reference.json`,
`oracle_report.json` and one `oracle_self_check_*.json` per owner into the empty directory
`DIR`. Exit codes: 0 PASS, 1 FAIL (a compared value differs or a record is ill-formed),
2 NON_PASS (a required observation, attestation, address environment or the oracle is missing),
3 input refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[2]
ORACLE = H / "verification" / "oracle"
REPO = H.parents[1]
for _p in (str(ORACLE), str(REPO), str(H / "scripts" / "lib")):
  if _p not in sys.path:
    sys.path.insert(0, _p)

import bitwise_scalar as bs  # noqa: E402
import nexus_extend as ne  # noqa: E402
import oracle_main as om  # noqa: E402
import scalar_ctl_run as scr  # noqa: E402
import spike_ref_driver as srd  # noqa: E402

try:  # informational cross-check only: the pinned upstream DTCM origin
  import measure_kernel
except ImportError:  # pragma: no cover
  measure_kernel = None  # type: ignore[assignment]

SCHEMA_LAUNCH = "cn_native_oracle_launch/v1"
SCHEMA_ARCH_DUMP = "cn_native_arch_dump/v1"
SCHEMA_CASE_REPORT = "cn_capture_case_report/v1"
SCHEMA_REFERENCE = "cn_native_oracle_reference/v1"
SCHEMA_REPORT = "cn_native_oracle_report/v1"

EXIT_PASS, EXIT_FAIL, EXIT_NON_PASS, EXIT_INPUT = 0, 1, 2, 3
PASS, FAIL, NON_PASS = "PASS", "FAIL", "NON_PASS"
EXIT_BY_VERDICT = {PASS: EXIT_PASS, FAIL: EXIT_FAIL, NON_PASS: EXIT_NON_PASS}

# The 16 u32 words of one native retirement lane in wire order (g_retire rec[511:0]).
RETIRE_WORDS = (
  "ctx_slot",
  "ctx_generation",
  "op_seq",
  "subop_id",
  "pc",
  "instruction",
  "raw_debug_idx",
  "scalar_data_low32",
  "trap",
  "flags_valid",
  "fflags",
  "vxsat",
  "replace_fflags",
  "replace_vxsat",
  "commits_frm",
  "frm_value",
)
RECORD_FIELDS = RETIRE_WORDS[2:]  # compared field by field once the owner key grouped a record
WORD_FIELDS = ("pc", "instruction", "scalar_data_low32")
FLAG_FIELDS = ("flags_valid", "fflags", "vxsat", "replace_fflags", "replace_vxsat")
WORD_BITS = 32

# RetirementBuffer.scala debug destination idx (retirementBufferIdxWidth = log2Ceil(32+32+32+2) = 7).
IDX_WIDTH = 7
IDX_NO_WRITE = (1 << IDX_WIDTH) - 1  # ~0: no destination, or a trapping lane
IDX_STORE = IDX_NO_WRITE - 1  # scalar/FP store: a lane that never carries data
IDX_FPR_BASE = 32  # Parameters.scala floatRegfileBaseAddr
IDX_VPR_BASE = 64  # Parameters.scala rvvRegfileBaseAddr; no RVV in the G2 scalar variant
REGISTERS = 32
LANES_PER_CONTEXT = 8  # RETIRE_LANES: lane = ctx_slot * 8 + lane
GEN_BITS, SUBOP_BITS = 16, 8  # {16'd0, gen}, {24'd0, subop}; a parent instruction retires with subop 0
LAUNCH_REGISTER = 10  # the sealed launch ABI: a0 carries the Frame guest VA

CSR_FFLAGS, CSR_FRM, CSR_FCSR, CSR_VXSAT = 0x001, 0x002, 0x003, 0x009
FLAG_CSRS = (CSR_FFLAGS, CSR_FRM, CSR_FCSR)
IMMEDIATE_CSR_OPS = ("csrrwi", "csrrsi", "csrrci")

OP_SEQ_EXACT = "exact"
OP_SEQ_MONOTONIC = "monotonic_after_trap"
DEFAULT_CSRS = ("fflags", "frm", "fcsr")
DEFAULT_MAX_STEPS = 4096
MEMORY_KINDS = ("l2", "hbm")  # Group L2 before handle release, HBM final bytes
L2_LABELS = {"frame_to_l2": "l2_output", "l2_to_frame": "l2_input"}
DEFAULT_REQUIRED_MEMORY = {"l2_output": ("l2", "hbm"), "l2_input": ("l2",)}
TERMINAL_COMPONENTS = ("launch", "gpr", "fpr", "csr", "memory")
CASE_VARIANTS = ("P1", "PN")
MAX_RECORD_DIFFS = 64

# Retire-record quantities with no independent reference: listed in every report, never compared.
FIELDS_NOT_COMPARED = (
  {
    "field": "rob_tag",
    "reason": (
      "the native record exports no physical ROB tag and the oracle's rob_tag is the driver's "
      "synthetic lane index (spike_ref_driver.py)"
    ),
  },
  {
    "field": "order",
    "reason": (
      "the native stream carries retire order as (edge_ordinal, lane); program order is graded "
      "through owner_op_seq pairing and strict (edge_ordinal, lane) monotonicity"
    ),
  },
  {
    "field": "x_wdata/f_wdata full banks",
    "reason": (
      "the native record carries the single destination (raw_debug_idx) and its low 32 bits; an "
      "RV32 instruction has at most one destination and the complete banks are compared in the "
      "terminal state"
    ),
  },
)

# The driver-shaped oracle record (spike_ref_driver.py `_execute_trace_in_process`).
ORACLE_RECORD_FIELDS = (
  "ctx_slot",
  "ctx_generation",
  "owner_op_seq",
  "flags_delta",
  "valid",
  "order",
  "insn",
  "trap",
  "pc_rdata",
  "x_wb",
  "x_rd",
  "x_rd_val",
  "f_wb",
  "f_rd",
  "f_rd_val",
  "source",
)

# One owner's loaded architectural dump: entry, loader diffs, path/hash info, base directory.
DumpEntry = tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any], Path | None]
OwnerKey = tuple[int, int, int]


class NativeLoopError(Exception):
  """An input the runner refuses (exit 3): malformed launch spec, unsealed package, used out dir."""

  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _hex(value: int) -> str:
  return f"0x{value & 0xFFFFFFFF:08x}"


def _fail(kind: str, **detail: Any) -> dict[str, Any]:
  return {"grade": FAIL, "kind": kind, **detail}


def _blocked(kind: str, **detail: Any) -> dict[str, Any]:
  return {"grade": NON_PASS, "kind": kind, **detail}


def _status(diffs: Sequence[dict[str, Any]]) -> str:
  if any(diff["grade"] == FAIL for diff in diffs):
    return FAIL
  return NON_PASS if diffs else PASS


def _uint(value: Any, where: str) -> int:
  """A non-negative integer given as `int` or a `0x` string; never a bool or a float."""
  if isinstance(value, bool) or value is None:
    raise NativeLoopError("FIELD_TYPE", f"{where}: expected an integer, got {value!r}")
  number = -1
  if isinstance(value, int):
    number = value
  elif isinstance(value, str) and value.strip().lower().startswith("0x"):
    try:
      number = int(value.strip(), 16)
    except ValueError:
      number = -1
  else:
    raise NativeLoopError("FIELD_TYPE", f"{where}: expected an integer or a 0x string, got {value!r}")
  if number < 0:
    raise NativeLoopError("FIELD_RANGE", f"{where}: negative value {value!r}")
  return number


def _check_keys(doc: dict[str, Any], allowed: set[str], where: str) -> None:
  unknown = sorted(set(doc) - allowed)
  if unknown:
    raise NativeLoopError("SPEC_UNKNOWN_KEY", f"{where}: unknown keys {unknown}; allowed {sorted(allowed)}")


def _mapping(value: Any, where: str) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise NativeLoopError("SPEC_FIELD_TYPE", f"{where}: expected a mapping, got {type(value).__name__}")
  return value


def _required(doc: dict[str, Any], key: str, where: str) -> Any:
  if doc.get(key) is None:
    raise NativeLoopError("SPEC_FIELD_MISSING", f"{where}.{key} is required")
  return doc[key]


def _repo_path(value: Any, where: str) -> Path:
  """Absolute as given, else relative to the repository root (package, binding, config)."""
  if not isinstance(value, str) or not value.strip():
    raise NativeLoopError("FIELD_TYPE", f"{where}: expected a path string")
  path = Path(value)
  return path if path.is_absolute() else REPO / path


def _relative_path(value: Any, where: str, base: Path) -> Path:
  """Absolute as given, else relative to `base` (run, evidence, case and dump files)."""
  if not isinstance(value, str) or not value.strip():
    raise NativeLoopError("FIELD_TYPE", f"{where}: expected a path string")
  path = Path(value)
  return path if path.is_absolute() else base / path


def _read(path: Path, where: str) -> bytes:
  try:
    return path.read_bytes()
  except OSError as exc:
    raise NativeLoopError("FILE_UNREADABLE", f"{where}: {path}: {exc}") from exc


def _load_document(data: bytes) -> Any:
  """JSON first (strict), YAML otherwise."""
  try:
    return json.loads(data)
  except ValueError:
    return yaml.safe_load(data)


def _int_or_none(raw: Any) -> int | None:
  return None if isinstance(raw, bool) else _try_int(raw)


def _try_int(raw: Any) -> int | None:
  try:
    return int(raw)
  except (TypeError, ValueError):
    return None


def _owner_where(owner: OwnerSpec) -> dict[str, Any]:
  return {
    "owner": owner.label,
    "tile": owner.tile,
    "ctx_slot": owner.ctx_slot,
    "ctx_generation": owner.ctx_generation,
  }


def _is_store(insn: int) -> bool:
  """RetirementBuffer.dispatch store rule: opcode 0x23, or the 0x27 opcode with a scalar/FP width."""
  opcode = insn & 0x7F
  return opcode == 0x23 or (opcode == 0x27 and ((insn >> 12) & 0x7) in (1, 2, 3, 4))


def _csr_is_write(mnemonic: str, rs1_field: int) -> bool:
  """CSRRW/CSRRWI always write; the other forms only through a non-zero operand (Csr.scala)."""
  return mnemonic in ("csrrw", "csrrwi") or rs1_field != 0


def _merged_ranges(covered: Sequence[bool]) -> list[list[int]]:
  ranges: list[list[int]] = []
  start: int | None = None
  for index, flag in enumerate([*covered, False]):
    if flag and start is None:
      start = index
    elif not flag and start is not None:
      ranges.append([start, index])
      start = None
  return ranges


# ---------------------------------------------------------------------------
# Launch specification (`cn_native_oracle_launch/v1`).
# ---------------------------------------------------------------------------


@dataclass
class OwnerSpec:
  """One accepted Context launch: its owner key, its sealed package and its address environment."""

  tile: int
  ctx_slot: int
  ctx_generation: int
  first_owner_op_seq: int
  op_seq_policy: str
  package: dict[str, Any]
  address_env: dict[str, Any]
  l2: dict[str, dict[str, int]]
  input_bytes: bytes
  expected_output: bytes
  observed: dict[str, Any]

  @property
  def key(self) -> OwnerKey:
    return (self.tile, self.ctx_slot, self.ctx_generation)

  @property
  def label(self) -> str:
    return f"ctx{self.ctx_slot}_gen{self.ctx_generation}"


@dataclass
class LaunchSpec:
  path: Path
  sha256: str
  run_dir: Path
  config_path: Path
  max_steps: int
  case: dict[str, Any] | None
  owners: list[OwnerSpec]


def _load_bytes_section(section: Any, where: str, base: Path) -> bytes:
  section = _mapping(section, where)
  _check_keys(section, {"file", "sha256"}, where)
  path = _relative_path(_required(section, "file", where), f"{where}.file", base)
  data = _read(path, where)
  if section.get("sha256") not in (None, _sha256(data)):
    raise NativeLoopError("SPEC_HASH_MISMATCH", f"{where}.sha256 does not match {path}")
  return data


def _load_observed(raw: Any, where: str, base: Path) -> dict[str, Any]:
  observed = _mapping(raw or {}, where)
  _check_keys(observed, {"arch_dump", "required_csrs", "compared_csrs", "required_memory"}, where)
  required = [str(name) for name in (observed.get("required_csrs") or DEFAULT_CSRS)]
  compared = [str(name) for name in (observed.get("compared_csrs") or required)]
  if not required or not set(required) <= set(compared):
    message = f"{where}: required_csrs must be a non-empty subset of compared_csrs"
    raise NativeLoopError("SPEC_CSR_SET", message)
  required_memory = {label: list(kinds) for label, kinds in DEFAULT_REQUIRED_MEMORY.items()}
  for label, kinds in (observed.get("required_memory") or {}).items():
    legal = label in required_memory and isinstance(kinds, list) and set(kinds) <= set(MEMORY_KINDS)
    if not legal:
      raise NativeLoopError("SPEC_MEMORY_KINDS", f"{where}.required_memory: {label!r} -> {kinds!r}")
    required_memory[str(label)] = [str(kind) for kind in kinds]
  dump = None
  if observed.get("arch_dump") is not None:
    item = _mapping(observed["arch_dump"], f"{where}.arch_dump")
    _check_keys(item, {"path", "sha256"}, f"{where}.arch_dump")
    dump = {
      "path": _relative_path(_required(item, "path", f"{where}.arch_dump"), "arch_dump.path", base),
      "sha256": item.get("sha256"),
    }
  return {
    "arch_dump": dump,
    "required_csrs": required,
    "compared_csrs": compared,
    "required_memory": required_memory,
  }


def _load_owner(index: int, raw: Any, base: Path) -> OwnerSpec:
  where = f"owners[{index}]"
  doc = _mapping(raw, where)
  _check_keys(doc, set(OWNER_KEYS), where)
  package = _mapping(_required(doc, "package", where), f"{where}.package")
  _check_keys(package, {"binding", "package_dir", "freeze", "slot"}, f"{where}.package")
  if ("package_dir" in package) == ("freeze" in package):
    message = f"{where}.package: give exactly one of package_dir or freeze"
    raise NativeLoopError("SPEC_PACKAGE_SOURCE", message)
  slot = str(_required(package, "slot", f"{where}.package"))
  if slot not in ("A", "B"):
    raise NativeLoopError("SPEC_SLOT", f"{where}.package.slot must be A or B, got {slot!r}")
  source = "package_dir" if "package_dir" in package else "freeze"
  env = _mapping(_required(doc, "address_env", where), f"{where}.address_env")
  _check_keys(env, {"frame_guest_va", "frame_bytes", "defined_frame_ranges"}, f"{where}.address_env")
  env_where = f"{where}.address_env"
  guest_va = _uint(_required(env, "frame_guest_va", env_where), f"{env_where}.frame_guest_va")
  frame_bytes = _uint(_required(env, "frame_bytes", env_where), f"{env_where}.frame_bytes")
  if frame_bytes == 0 or guest_va >= 1 << WORD_BITS:
    raise NativeLoopError("SPEC_FIELD_RANGE", f"{env_where}: frame_bytes must be positive, VA 32-bit")
  ranges: list[list[int]] = []
  for item in env.get("defined_frame_ranges") or []:
    if not isinstance(item, list) or len(item) != 2:
      raise NativeLoopError("SPEC_FIELD_TYPE", f"{env_where}.defined_frame_ranges: [start, end] pairs")
    start, end = int(_uint(item[0], where)), int(_uint(item[1], where))
    if not 0 <= start < end <= frame_bytes:
      raise NativeLoopError("SPEC_FIELD_RANGE", f"{env_where}.defined_frame_ranges: [{start}, {end})")
    ranges.append([start, end])
  l2: dict[str, dict[str, int]] = {}
  l2_raw = _mapping(_required(doc, "l2", where), f"{where}.l2")
  if not l2_raw:
    raise NativeLoopError("SPEC_FIELD_RANGE", f"{where}.l2 must name every launch descriptor handle")
  for handle, rng in l2_raw.items():
    item = _mapping(rng, f"{where}.l2.{handle}")
    _check_keys(item, {"address", "length"}, f"{where}.l2.{handle}")
    length = _uint(item["length"], f"{where}.l2.{handle}.length") if "length" in item else 0
    l2[str(handle)] = {
      "address": _uint(_required(item, "address", f"{where}.l2.{handle}"), f"{where}.l2.{handle}.address"),
      "length": length,
    }
  policy = str(doc.get("op_seq_policy") or OP_SEQ_EXACT)
  if policy not in (OP_SEQ_EXACT, OP_SEQ_MONOTONIC):
    message = f"{where}.op_seq_policy must be exact or monotonic_after_trap"
    raise NativeLoopError("SPEC_OP_SEQ_POLICY", message)
  return OwnerSpec(
    tile=_uint(_required(doc, "tile", where), f"{where}.tile"),
    ctx_slot=_uint(_required(doc, "ctx_slot", where), f"{where}.ctx_slot"),
    ctx_generation=_uint(_required(doc, "ctx_generation", where), f"{where}.ctx_generation"),
    first_owner_op_seq=_uint(_required(doc, "first_owner_op_seq", where), f"{where}.first_owner_op_seq"),
    op_seq_policy=policy,
    package={
      "binding": _repo_path(_required(package, "binding", f"{where}.package"), f"{where}.package.binding"),
      "slot": slot,
      source: _repo_path(package[source], f"{where}.package.{source}"),
    },
    address_env={"frame_guest_va": guest_va, "frame_bytes": frame_bytes, "defined_frame_ranges": ranges},
    l2=l2,
    input_bytes=_load_bytes_section(_required(doc, "input", where), f"{where}.input", base),
    expected_output=_load_bytes_section(
      _required(doc, "expected_output", where), f"{where}.expected_output", base
    ),
    observed=_load_observed(doc.get("observed"), f"{where}.observed", base),
  )


OWNER_KEYS = (
  "tile",
  "ctx_slot",
  "ctx_generation",
  "first_owner_op_seq",
  "op_seq_policy",
  "package",
  "address_env",
  "l2",
  "input",
  "expected_output",
  "observed",
)


def _load_case_section(raw: Any, base: Path) -> dict[str, Any] | None:
  """`case`: the capture-case report that states the actually run variant and seals the capture."""
  if raw is None:
    return None
  doc = _mapping(raw, "case")
  _check_keys(doc, {"report", "sha256", "variant"}, "case")
  variant = str(_required(doc, "variant", "case"))
  if variant not in CASE_VARIANTS:
    message = f"case.variant must be one of {CASE_VARIANTS}, got {variant!r}"
    raise NativeLoopError("SPEC_CASE_VARIANT", message)
  return {
    "path": _relative_path(_required(doc, "report", "case"), "case.report", base),
    "sha256": doc.get("sha256"),
    "variant": variant,
  }


def load_launch_spec(path: Path) -> LaunchSpec:
  """Load and validate `cn_native_oracle_launch/v1`. Every refusal is a `NativeLoopError`."""
  path = Path(path)
  if not path.is_file():
    raise NativeLoopError("SPEC_MISSING", str(path))
  raw = _read(path, "launch spec")
  try:
    doc = _load_document(raw)
  except yaml.YAMLError as exc:
    raise NativeLoopError("SPEC_INVALID", f"{path}: {exc}") from exc
  doc = _mapping(doc, "launch spec")
  _check_keys(doc, {"schema", "run", "target", "oracle", "owners", "case"}, "launch spec")
  if doc.get("schema") != SCHEMA_LAUNCH:
    raise NativeLoopError("SPEC_SCHEMA", f"launch spec schema must be {SCHEMA_LAUNCH}")
  base = path.resolve().parent
  run = _mapping(_required(doc, "run", "launch spec"), "run")
  _check_keys(run, {"dir"}, "run")
  target = _mapping(_required(doc, "target", "launch spec"), "target")
  _check_keys(target, {"config"}, "target")
  oracle = _mapping(doc.get("oracle") or {}, "oracle")
  _check_keys(oracle, {"max_steps"}, "oracle")
  max_steps = int(_uint(oracle.get("max_steps", DEFAULT_MAX_STEPS), "oracle.max_steps"))
  owners_raw = _required(doc, "owners", "launch spec")
  if max_steps == 0 or not isinstance(owners_raw, list) or not owners_raw:
    raise NativeLoopError("SPEC_FIELD_RANGE", "owners must be a non-empty list and max_steps positive")
  owners = [_load_owner(index, item, base) for index, item in enumerate(owners_raw)]
  if len({owner.key for owner in owners}) != len(owners):
    raise NativeLoopError("SPEC_DUPLICATE_OWNER", "two owners share a (tile, ctx_slot, ctx_generation) key")
  config_path = _repo_path(_required(target, "config", "target"), "target.config")
  if not config_path.is_file():
    raise NativeLoopError("SPEC_CONFIG_MISSING", f"target.config {config_path} is not a file")
  return LaunchSpec(
    path=path,
    sha256=_sha256(raw),
    run_dir=_relative_path(_required(run, "dir", "run"), "run.dir", base),
    config_path=config_path,
    max_steps=max_steps,
    case=_load_case_section(doc.get("case"), base),
    owners=owners,
  )


# ---------------------------------------------------------------------------
# Native retire stream: decoding and structure.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RtlRecord:
  """One decoded line of `retirements.jsonl` exactly as `cn cosim` writes it."""

  line: int
  tile: int
  lane: int
  edge_ordinal: int
  words: tuple[int, ...]

  def field(self, name: str) -> int:
    return self.words[RETIRE_WORDS.index(name)]

  @property
  def key(self) -> OwnerKey:
    return (self.tile, self.field("ctx_slot"), self.field("ctx_generation"))


def parse_retirements(text: str) -> tuple[list[RtlRecord], list[dict[str, Any]]]:
  """Decode the JSON lines; any deviation from the four-key, 16-word shape is a FAIL."""
  records: list[RtlRecord] = []
  diffs: list[dict[str, Any]] = []
  for number, line in enumerate(text.splitlines(), start=1):
    where = {"line": number}
    try:
      doc = json.loads(line)
    except ValueError:
      doc = None
    shape = isinstance(doc, dict) and set(doc) == {"tile", "lane", "edge_ordinal", "words"}
    words = doc.get("words") if shape else None
    if (
      not isinstance(words, list)
      or len(words) != len(RETIRE_WORDS)
      or any(type(w) is not int or w >> WORD_BITS for w in words)
    ):
      message = f"keys must be tile, lane, edge_ordinal, words; words {len(RETIRE_WORDS)} u32"
      diffs.append(_fail("RETIREMENT_MALFORMED", **where, detail=message))
      continue
    try:
      tile = _uint(doc["tile"], f"line {number}.tile")
      lane = _uint(doc["lane"], f"line {number}.lane")
      edge = _uint(doc["edge_ordinal"], f"line {number}.edge_ordinal")
    except NativeLoopError as exc:
      diffs.append(_fail("RETIREMENT_MALFORMED", **where, detail=exc.detail))
      continue
    records.append(RtlRecord(number, tile, lane, edge, tuple(words)))
  return records, diffs


def structural_diffs(record: RtlRecord, context_count: int) -> list[dict[str, Any]]:
  """DUT-side well-formedness of one record, independent of any oracle record.

  Each diff lists in `fields` the record fields it already explains, so the field comparison does
  not report the same defect twice.
  """
  where = {"line": record.line, "lane": record.lane, "edge_ordinal": record.edge_ordinal}
  diffs: list[dict[str, Any]] = []
  if record.lane >= context_count * LANES_PER_CONTEXT:
    diffs.append(_fail("LANE_OUT_OF_RANGE", **where, context_count=context_count, fields=[]))
  elif record.lane // LANES_PER_CONTEXT != record.field("ctx_slot"):
    slot = record.field("ctx_slot")
    diffs.append(_fail("LANE_OWNER_MISMATCH", **where, ctx_slot=slot, fields=[]))
  bounds = (
    ("ctx_generation", 1 << GEN_BITS),
    ("subop_id", 1 << SUBOP_BITS),
    ("raw_debug_idx", 1 << IDX_WIDTH),
    ("trap", 2),
    ("flags_valid", 2),
    ("fflags", 1 << 5),
    ("vxsat", 2),
    ("replace_fflags", 2),
    ("replace_vxsat", 2),
    ("commits_frm", 2),
    ("frm_value", 8),
  )
  for name, bound in bounds:
    if record.field(name) >= bound:
      diffs.append(
        _fail(
          "RECORD_FIELD_RANGE", **where, field=name, observed=record.field(name), limit=bound, fields=[name]
        )
      )
  idx, data = record.field("raw_debug_idx"), record.field("scalar_data_low32")
  trap, valid = record.field("trap"), record.field("flags_valid")
  flag_words = tuple(
    record.field(name) for name in ("fflags", "vxsat", "replace_fflags", "replace_vxsat", "commits_frm")
  )
  # Vector destinations are 64 + vd; the store (126) and no-write (127) sentinels are not
  # destinations at all and must not be flagged as vector writes.
  if IDX_VPR_BASE <= idx < IDX_STORE:
    diffs.append(_fail("IDX_NOT_SCALAR", **where, raw_debug_idx=idx, fields=["raw_debug_idx"]))
  if trap == 1 and (idx != IDX_NO_WRITE or data != 0 or valid != 0):
    diffs.append(
      _fail(
        "INACTIVE_WRITEBACK",
        **where,
        detail="a trapping lane must report no-write, zero data and no flags",
        raw_debug_idx=idx,
        scalar_data_low32=_hex(data),
        flags_valid=valid,
        fields=["raw_debug_idx", "scalar_data_low32", *FLAG_FIELDS],
      )
    )
  elif idx in (IDX_STORE, IDX_NO_WRITE) and data != 0:
    diffs.append(
      _fail(
        "INACTIVE_WRITEBACK",
        **where,
        detail="a store or no-write lane carries data",
        raw_debug_idx=idx,
        scalar_data_low32=_hex(data),
        fields=["scalar_data_low32"],
      )
    )
  if valid == 0 and any(flag_words):
    diffs.append(_fail("FLAGS_WITHOUT_VALID", **where, fields=["flags_valid", *FLAG_FIELDS]))
  return diffs


# ---------------------------------------------------------------------------
# Oracle reference.
# ---------------------------------------------------------------------------


@dataclass
class OwnerReference:
  """Everything the independent oracle expects from one Context launch."""

  spec: OwnerSpec
  address_env: dict[str, Any]
  env_diffs: list[dict[str, Any]] = field(default_factory=list)
  case: Any = None
  self_check: dict[str, Any] | None = None
  records: list[dict[str, Any]] | None = None
  record_diffs: list[dict[str, Any]] = field(default_factory=list)
  final: dict[str, Any] | None = None
  final_diffs: list[dict[str, Any]] = field(default_factory=list)
  trace_summary: dict[str, Any] = field(default_factory=dict)
  unavailable: str | None = None

  @classmethod
  def unavailable_for(cls, spec: OwnerSpec, reason: str) -> OwnerReference:
    return cls(spec=spec, address_env=dict(spec.address_env), unavailable=reason)


def _load_scalar_case(owner: OwnerSpec, config_path: Path) -> Any:
  """`scalar_ctl_run.load_case`: the sealed C037 Loader is the only package authentication."""
  package = owner.package
  overrides: dict[str, int] = {}
  for handle, rng in owner.l2.items():
    overrides[handle] = rng["address"]
    if rng["length"]:
      overrides[f"{handle}:length"] = rng["length"]
  return scr.load_case(
    binding_path=package["binding"],
    package_dir=package.get("package_dir"),
    freeze_path=package.get("freeze"),
    slot=package["slot"],
    config_path=config_path,
    frame_base=int(owner.address_env["frame_guest_va"]),
    frame_length=int(owner.address_env["frame_bytes"]),
    l2_overrides=overrides,
    input_bytes=owner.input_bytes,
    expect_hex=owner.expected_output,
    max_steps=DEFAULT_MAX_STEPS,
  )


def address_environment(owner: OwnerSpec, case: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Resolve the Frame guest VA of one launch and validate the flat Spike placement."""
  env = dict(owner.address_env)
  guest_va, frame_bytes = int(env["frame_guest_va"]), int(env["frame_bytes"])
  diffs: list[dict[str, Any]] = []
  freeze = getattr(case, "freeze", None)
  frame = (freeze.get("frame") or {}) if isinstance(freeze, dict) else {}
  reservation = frame.get("reservation_bytes_per_context")
  if reservation is not None and int(reservation) != frame_bytes:
    diffs.append(
      _blocked(
        "FRAME_BYTES_MISMATCH",
        expected=int(reservation),
        observed=frame_bytes,
        detail="address_env.frame_bytes must equal the sealed frame reservation",
      )
    )
  live = frame.get("live_bytes_per_context")
  for start, end in env["defined_frame_ranges"]:
    if live is not None and end > int(live):
      diffs.append(
        _blocked(
          "DEFINED_RANGE_OUTSIDE_LIVE_FRAME",
          range=[start, end],
          live_bytes=int(live),
          detail="a declared private range lies outside the sealed live Frame envelope",
        )
      )
  spans: list[tuple[str, int, int]] = []
  layout = ((getattr(case, "package", None) or {}).get("image") or {}).get("link_layout") or {}
  regions = (("text", "text_base", "text_bytes"), ("data", "data_base", "data_bytes"))
  for label, base_key, len_key in regions:
    if int(layout.get(len_key) or 0) > 0:
      spans.append((label, int(layout[base_key]), int(layout[len_key])))
  for handle, rng in getattr(case, "bindings", {}).items():
    spans.append((f"l2:{handle}", int(rng["base"]), max(int(rng["length"]), 1)))
  for label, base, span in spans:
    if base < guest_va + frame_bytes and guest_va < base + span:
      diffs.append(
        _blocked(
          "ADDRESS_ENV_OVERLAP",
          region=label,
          region_base=_hex(base),
          region_bytes=span,
          frame_guest_va=_hex(guest_va),
          frame_bytes=frame_bytes,
          detail="flat Spike memory cannot hold the Frame guest VA and this region at one address",
        )
      )
  origin = getattr(measure_kernel, "DTCM_ORIGIN", None)
  env.update(
    spike_frame_base=guest_va,
    spike_placement_ok=not any(diff["kind"] == "ADDRESS_ENV_OVERLAP" for diff in diffs),
    dtcm_origin=_hex(origin) if isinstance(origin, int) else None,
    frame_guest_va_is_dtcm_origin=(guest_va == origin) if isinstance(origin, int) else None,
  )
  return env, diffs


def expected_records(
  trace: dict[str, Any], *, owner: OwnerSpec, env: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  """The oracle retire stream expressed in the native record encoding.

  Values come from the pinned Spike reference (`retire_stream`) and, for software writes of the
  flag CSRs whose native record carries replace semantics, from `bitwise_scalar
  .csr_step_expectation` fed with the oracle's own register and flag state.
  """
  diffs: list[dict[str, Any]] = []
  retire = trace.get("retire_stream") or []
  initial = trace.get("initial_csr") or {}
  stream = trace.get("arch_fflags_stream")
  if not {"fflags", "frm"} <= set(initial) or not isinstance(stream, list) or len(stream) != len(retire):
    return [], [_blocked("ORACLE_EVIDENCE_MISSING", owner=owner.label, records=len(retire))]
  x_state = [0] * REGISTERS
  x_state[LAUNCH_REGISTER] = int(env["spike_frame_base"])
  fflags, frm = int(initial["fflags"]) & bs.FFLAGS_MASK, int(initial["frm"]) & 7
  records: list[dict[str, Any]] = []
  for i, rec in enumerate(retire):
    where = {"record": i, "owner": owner.label}
    source = rec.get("source")
    missing = [name for name in ORACLE_RECORD_FIELDS if name not in rec]
    if missing or source not in (scr.ISA_SOURCE, scr.HELPER_SOURCE) or int(rec["valid"]) != 1:
      diffs.append(_blocked("ORACLE_RECORD_INVALID", **where, missing=missing, source=source))
      break
    pc, insn, trap = int(rec["pc_rdata"]), int(rec["insn"]), int(rec["trap"])
    delta = int(rec.get("flags_delta") or 0)
    x_wb, f_wb = int(rec["x_wb"]), int(rec["f_wb"])
    many = (x_wb >> 1) & x_wb or f_wb & (f_wb - 1) or (x_wb and f_wb)
    if x_wb & 1 or many or (trap and (x_wb or f_wb)):
      diffs.append(_blocked("ORACLE_WRITEBACK_AMBIGUOUS", **where, x_wb=_hex(x_wb), f_wb=_hex(f_wb)))
      break
    flags: dict[str, int] = dict.fromkeys((*FLAG_FIELDS, "commits_frm", "frm_value"), 0)
    writeback: dict[str, Any] = {"class": "none", "register": None}
    if trap:
      idx, data = IDX_NO_WRITE, 0
      writeback["class"] = "trap"
    elif f_wb:
      idx, data = IDX_FPR_BASE + int(rec["f_rd"]), int(rec["f_rd_val"])
      writeback = {"class": "fpr", "register": f"f{int(rec['f_rd'])}"}
    elif x_wb:
      idx, data = int(rec["x_rd"]), int(rec["x_rd_val"])
      writeback = {"class": "gpr", "register": f"x{int(rec['x_rd'])}"}
    else:
      idx = IDX_STORE if _is_store(insn) else IDX_NO_WRITE
      data = 0
      writeback["class"] = "store" if idx == IDX_STORE else "none"
    if not trap:
      zicsr = ne.NexusContextAdapter.decode_zicsr(insn) if source == scr.ISA_SOURCE else None
      write = zicsr if zicsr is not None and _csr_is_write(zicsr[0], zicsr[2]) else None
      if write is not None and write[3] == CSR_VXSAT:
        diffs.append(
          _blocked(
            "FLAGS_SOFTWARE_VXSAT_WRITE_UNMODELED",
            **where,
            detail="the scalar variant has no vxsat park; no independent expectation exists",
          )
        )
      if write is None or write[3] not in FLAG_CSRS:
        flags["fflags"] = delta & bs.FFLAGS_MASK
        flags["vxsat"] = (delta >> bs.VXSAT_SHIFT) & 1
        fflags |= flags["fflags"]
      else:
        mnemonic, _rd, rs1_field, csr, _funct3 = write
        operand = rs1_field if mnemonic in IMMEDIATE_CSR_OPS else x_state[rs1_field]
        old = {CSR_FFLAGS: fflags, CSR_FRM: frm, CSR_FCSR: (frm << 5) | fflags}[csr]
        step = bs.csr_step_expectation(csr, mnemonic, old, operand, rs1_is_x0=rs1_field == 0)
        if csr in (CSR_FFLAGS, CSR_FCSR):
          flags["replace_fflags"] = 1
          flags["fflags"] = step.new_value & bs.FFLAGS_MASK
          fflags = flags["fflags"]
        if csr in (CSR_FRM, CSR_FCSR):
          flags["commits_frm"] = 1
          flags["frm_value"] = (step.new_value >> 5) if csr == CSR_FCSR else step.new_value & 7
          frm = flags["frm_value"]
        rd, rd_value = rec["x_rd"], rec["x_rd_val"]
        if rd is not None and int(rd) != 0 and int(rd_value) != step.rd_value:
          diffs.append(_blocked("ORACLE_CSR_READBACK", **where, csr=_hex(csr), modeled=_hex(step.rd_value)))
      flags["flags_valid"] = int(any(flags[name] for name in (*FLAG_FIELDS, "commits_frm")))
      if (int(stream[i]) & bs.FFLAGS_MASK) != fflags:
        diffs.append(
          _blocked(
            "ORACLE_FLAG_STATE",
            **where,
            spike_fflags=int(stream[i]) & bs.FFLAGS_MASK,
            modeled_fflags=fflags,
          )
        )
    if x_wb:
      x_state[int(rec["x_rd"])] = int(rec["x_rd_val"]) & 0xFFFFFFFF
    records.append(
      {
        "record": i,
        "ctx_slot": owner.ctx_slot,
        "ctx_generation": owner.ctx_generation,
        "op_seq": owner.first_owner_op_seq + int(rec["owner_op_seq"]),
        "subop_id": 0,
        "pc": pc,
        "instruction": insn,
        "raw_debug_idx": idx,
        "scalar_data_low32": data,
        "trap": trap,
        **flags,
        "writeback": writeback,
        "source": source,
        "oracle_flags_delta": delta,
      }
    )
  return records, diffs


def expected_final_state(
  trace: dict[str, Any], *, owner: OwnerSpec, case: Any, env: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
  """The oracle's terminal architectural state of one launch, as the DUT must show it."""
  diffs: list[dict[str, Any]] = []
  gpr_raw, fpr_raw = trace.get("final_gpr") or {}, trace.get("final_fpr") or {}
  x_names = [f"x{i}" for i in range(REGISTERS)]
  f_names = [f"f{i}" for i in range(REGISTERS)]
  # Bank names are register numbers, not text: x10/x11 sorts before x2 lexicographically,
  # so completeness is a set comparison against the numeric x0..x31 / f0..f31 names.
  if set(gpr_raw) != set(x_names) or set(fpr_raw) != set(f_names):
    incomplete = _blocked("ORACLE_FINAL_STATE", owner=owner.label, detail="final_gpr/final_fpr incomplete")
    return None, [incomplete]
  guest_va, frame_bytes = int(env["frame_guest_va"]), int(env["frame_bytes"])
  launch_name = f"x{LAUNCH_REGISTER}"
  if int(gpr_raw[launch_name]) != int(env["spike_frame_base"]):
    diffs.append(
      _blocked(
        "ORACLE_LAUNCH_REGISTER",
        owner=owner.label,
        x10=_hex(int(gpr_raw[launch_name])),
        frame_guest_va=_hex(int(env["spike_frame_base"])),
      )
    )
  dumps = trace.get("memory_bytes") or {}

  def _range(address: int, length: int, label: str) -> bytes | None:
    key = f"0x{address:08x}:{length}"
    text = dumps.get(key)
    if text is None:
      diffs.append(_blocked("ORACLE_MEMORY_MISSING", owner=owner.label, range=key, region=label))
      return None
    return bytes.fromhex(text)

  frame = _range(guest_va, frame_bytes, "frame")
  covered = [False] * frame_bytes
  descriptors = getattr(case, "descriptors", []) or []
  for descriptor in descriptors:
    start = int(descriptor["frame_offset"])
    for offset in range(max(0, start), min(start + int(descriptor["bytes"]), frame_bytes)):
      covered[offset] = True
  for start, end in env["defined_frame_ranges"]:
    for offset in range(start, min(end, frame_bytes)):
      covered[offset] = True
  memory: dict[str, Any] = {
    "frame": {
      "cpu_base": guest_va,
      "length": frame_bytes,
      "hex": frame.hex() if frame is not None else None,
      "compared_ranges": _merged_ranges(covered),
    },
    "l2": [],
  }
  for descriptor in descriptors:
    label = L2_LABELS.get(str(descriptor["direction"]))
    if label is None:
      diffs.append(
        _blocked("ORACLE_DESCRIPTOR_DIRECTION", owner=owner.label, direction=descriptor["direction"])
      )
      continue
    handle = str(descriptor["handle"])
    base = int(case.bindings[handle]["base"]) + int(descriptor["slot_offset"])
    length = int(descriptor["bytes"])
    data = _range(base, length, label)
    memory["l2"].append(
      {
        "label": label,
        "index": int(descriptor["index"]),
        "handle": handle,
        "address": base,
        "length": length,
        "hex": data.hex() if data is not None else None,
      }
    )
  return {
    "address_env": {name: env[name] for name in ("frame_guest_va", "frame_bytes")},
    "gpr": {name: _hex(int(gpr_raw[name])) for name in x_names},
    "fpr": {name: _hex(int(fpr_raw[name])) for name in f_names},
    "csrs": {str(name): _hex(int(value)) for name, value in (trace.get("final_csr") or {}).items()},
    "memory": memory,
  }, diffs


def reference_from_trace(
  owner: OwnerSpec, case: Any, trace: dict[str, Any], *, self_check: dict[str, Any] | None = None
) -> OwnerReference:
  """Build the full reference of one launch from an executed oracle trace."""
  env, env_diffs = address_environment(owner, case)
  if not env["spike_placement_ok"]:
    return OwnerReference(
      spec=owner, address_env=env, env_diffs=env_diffs, case=case, self_check=self_check
    )
  records, record_diffs = expected_records(trace, owner=owner, env=env)
  final, final_diffs = expected_final_state(trace, owner=owner, case=case, env=env)
  retire = trace.get("retire_stream") or []
  helpers = (trace.get("scalar_helpers") or {}).get("helpers") or []
  return OwnerReference(
    spec=owner,
    address_env=env,
    env_diffs=env_diffs,
    case=case,
    self_check=self_check,
    records=records,
    record_diffs=record_diffs,
    final=final,
    final_diffs=final_diffs,
    trace_summary={
      "steps_executed": trace.get("steps_executed"),
      "retire_records": len(retire),
      "helper_records": sum(1 for rec in retire if rec.get("source") == scr.HELPER_SOURCE),
      "helper_kinds": [str(helper.get("kind")) for helper in helpers],
      "task_exit": trace.get("task_exit"),
      "build_meta": trace.get("build_meta"),
    },
  )


def execute_oracle(spec: LaunchSpec, owner: OwnerSpec, *, cache_dir: Path | None = None) -> OwnerReference:
  """Authenticate the package, re-run it on the pinned Spike reference, build the reference."""
  case = _load_scalar_case(owner, spec.config_path)
  env, _env_diffs = address_environment(owner, case)
  if not env["spike_placement_ok"]:
    return reference_from_trace(owner, case, {})
  request = scr.build_request(
    case, ctx_slot=owner.ctx_slot, ctx_generation=owner.ctx_generation, max_steps=spec.max_steps
  )
  trace = srd.run_trace_request(request, cache_dir=cache_dir or srd.DEFAULT_CACHE_DIR)
  self_check = scr.evaluate(case, trace, ctx=(owner.ctx_slot, owner.ctx_generation))
  return reference_from_trace(owner, case, trace, self_check=self_check)


# ---------------------------------------------------------------------------
# Retire-stream comparison.
# ---------------------------------------------------------------------------


def _format(name: str, value: int) -> str:
  return _hex(value) if name in WORD_FIELDS else str(value)


def _compare_record(
  expected: dict[str, Any], observed: RtlRecord, index: int, covered: set[str]
) -> list[dict[str, Any]]:
  diffs: list[dict[str, Any]] = []
  for name in RECORD_FIELDS:
    if name in covered or expected[name] == observed.field(name):
      continue
    where = {
      "record": index,
      "op_seq": expected["op_seq"],
      "pc": _hex(expected["pc"]),
      "field": name,
      "expected": _format(name, expected[name]),
      "observed": _format(name, observed.field(name)),
      "line": observed.line,
    }
    if name in ("raw_debug_idx", "scalar_data_low32"):
      where["writeback"] = expected["writeback"]
    if name in ("commits_frm", "frm_value") and expected["commits_frm"] == 1:
      diffs.append(
        _blocked(
          "FLAG_COMMIT_NOT_OBSERVABLE",
          **where,
          detail="coral_tile_scalar_top.sv g_retire ties commits_frm and frm_value to zero",
        )
      )
      continue
    width = WORD_BITS if name in WORD_FIELDS else 32
    bit_diff = om.first_diff_bit(observed.field(name), expected[name], width)
    diffs.append(_fail("RECORD_FIELD_MISMATCH", **where, bit_diff=bit_diff))
  return diffs


def compare_owner_stream(
  expected: Sequence[dict[str, Any]], rtl: Sequence[RtlRecord], *, policy: str, context_count: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Grade one Context's ordered retire stream against the oracle, record by record."""
  diffs: list[dict[str, Any]] = []
  covered: dict[int, set[str]] = {}
  for record in rtl:
    found = structural_diffs(record, context_count)
    diffs.extend(found)
    covered[id(record)] = {name for diff in found for name in diff["fields"]}
  for before, after in pairwise(rtl):
    ordered = (after.edge_ordinal, after.lane) > (before.edge_ordinal, before.lane)
    # An equal op_seq is the duplicate's own finding; a regression is an ordering defect.
    if not ordered or after.field("op_seq") < before.field("op_seq"):
      diffs.append(
        _fail(
          "RECORD_ORDER",
          lines=[before.line, after.line],
          op_seq=[before.field("op_seq"), after.field("op_seq")],
          detail="retire order must be strictly increasing",
        )
      )
      break
  by_seq: dict[int, list[RtlRecord]] = {}
  for record in rtl:
    by_seq.setdefault(record.field("op_seq"), []).append(record)
  first_trap = next((index for index, rec in enumerate(expected) if rec["trap"]), None)
  exact_limit = len(expected) if policy == OP_SEQ_EXACT or first_trap is None else first_trap + 1
  matched: set[int] = set()
  accounting: list[dict[str, Any]] = []
  field_diffs: list[dict[str, Any]] = []
  for index, exp in enumerate(expected):
    if index < exact_limit:
      candidates = by_seq.get(exp["op_seq"], [])
      if not candidates:
        diffs.append(
          _fail(
            "MISSING_RTL_RECORD",
            record=index,
            op_seq=exp["op_seq"],
            pc=_hex(exp["pc"]),
            instruction=_hex(exp["instruction"]),
          )
        )
        continue
      first = next((candidate for candidate in candidates if id(candidate) not in matched), None)
      observed = candidates[0] if first is None else first
    else:
      remaining = [record for record in rtl if id(record) not in matched]
      if not remaining:
        diffs.append(_fail("MISSING_RTL_RECORD", record=index, op_seq=exp["op_seq"], pc=_hex(exp["pc"])))
        continue
      observed = remaining[0]
      accounting.append({"record": index, "op_seq": observed.field("op_seq")})
    matched.add(id(observed))
    field_diffs.extend(_compare_record(exp, observed, index, covered.get(id(observed), set())))
  leftovers = [record for record in rtl if id(record) not in matched]
  duplicate_lines = {
    seq: [record.line for record in copies] for seq, copies in by_seq.items() if len(copies) > 1
  }
  # A duplicated op_seq is reported as DUPLICATE only when duplication fully explains the stream
  # surplus; a foreign op_seq or count shortfall makes every leftover record UNEXPECTED instead.
  surplus_is_duplication = len(leftovers) == sum(
    len(copies) - 1 for copies in by_seq.values() if len(copies) > 1
  )
  for record in leftovers:
    op_seq = record.field("op_seq")
    if op_seq in duplicate_lines and surplus_is_duplication:
      continue
    diffs.append(
      _fail("UNEXPECTED_RTL_RECORD", op_seq=op_seq, pc=_hex(record.field("pc")), line=record.line)
    )
  if leftovers and surplus_is_duplication:
    for op_seq, lines in sorted(duplicate_lines.items()):
      if sum(1 for record in leftovers if record.field("op_seq") == op_seq):
        diffs.append(_fail("DUPLICATE_RTL_RECORD", op_seq=op_seq, lines=lines))
  diffs.extend(field_diffs[:MAX_RECORD_DIFFS])
  if len(field_diffs) > MAX_RECORD_DIFFS:
    diffs.append(_fail("RECORD_FIELD_MISMATCH_MORE", count=len(field_diffs) - MAX_RECORD_DIFFS))
  return {
    "records_expected": len(expected),
    "records_observed": len(rtl),
    "records_compared": len(matched),
    "op_seq_policy": policy,
    "op_seq_after_trap": accounting,
    "fields_not_compared": list(FIELDS_NOT_COMPARED),
  }, diffs


# ---------------------------------------------------------------------------
# Terminal-state comparison against the architectural dump (`cn_native_arch_dump/v1`).
# ---------------------------------------------------------------------------


def load_arch_dump(owner: OwnerSpec) -> DumpEntry:
  """Load the genuine architectural dump and select this owner's entry."""
  where = {"owner": owner.label}
  reference = owner.observed.get("arch_dump")
  if not reference:
    return None, [_blocked("OBSERVATION_MISSING", component="arch_dump", **where)], {}, None
  path = Path(reference["path"])
  info: dict[str, Any] = {"path": str(path)}
  if not path.is_file():
    detail = f"{path} is not a file"
    missing = _blocked("OBSERVATION_MISSING", component="arch_dump", detail=detail, **where)
    return None, [missing], info, None
  try:
    data = _read(path, "arch_dump")
    doc = _load_document(data)
  except (NativeLoopError, yaml.YAMLError) as exc:
    return None, [_fail("DUMP_INVALID", detail=str(exc), **where)], info, path.parent
  info["sha256"] = _sha256(data)
  if reference.get("sha256") not in (None, info["sha256"]):
    expected, observed = reference["sha256"], info["sha256"]
    mismatch = _blocked("DUMP_HASH_MISMATCH", expected=expected, observed=observed, **where)
    return None, [mismatch], info, path.parent
  if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_ARCH_DUMP:
    schema = doc.get("schema") if isinstance(doc, dict) else None
    wrong = _blocked("DUMP_SCHEMA", expected=SCHEMA_ARCH_DUMP, observed=schema, **where)
    return None, [wrong], info, path.parent
  for entry in doc.get("owners") or []:
    if not isinstance(entry, dict):
      continue
    try:
      entry_key = (
        _uint(entry.get("tile"), "arch_dump.owners.tile"),
        _uint(entry.get("ctx_slot"), "arch_dump.owners.ctx_slot"),
        _uint(entry.get("ctx_generation"), "arch_dump.owners.ctx_generation"),
      )
    except NativeLoopError:
      continue
    if entry_key == owner.key:
      info["provenance"] = entry.get("provenance")
      return entry, [], info, path.parent
  detail = "no dump entry carries this owner's (tile, ctx_slot, ctx_generation) key"
  missing = _blocked("OBSERVATION_MISSING", component="arch_dump owner entry", detail=detail, **where)
  return None, [missing], info, path.parent


def compare_terminal(
  expected: dict[str, Any] | None,
  entry: dict[str, Any] | None,
  *,
  owner: OwnerSpec,
  last_edge: int | None,
  dump_base: Path | None,
) -> tuple[dict[str, str], list[dict[str, Any]], dict[str, Any]]:
  """Grade the observed terminal state of one launch against the oracle's final state."""
  where = {"owner": owner.label}
  components = dict.fromkeys(TERMINAL_COMPONENTS, PASS)
  detail: dict[str, Any] = {}
  diffs: list[dict[str, Any]] = []
  if expected is None:
    diffs.append(_blocked("ORACLE_UNAVAILABLE", component="terminal", **where))
    return dict.fromkeys(components, NON_PASS), diffs, detail
  if entry is None:
    diffs.append(_blocked("OBSERVATION_MISSING", component="arch_dump", **where))
    return dict.fromkeys(components, NON_PASS), diffs, detail

  def _mark(name: str, diff: dict[str, Any]) -> None:
    diffs.append(diff)
    if components[name] == PASS or diff["grade"] == FAIL:
      components[name] = diff["grade"]

  def _value(raw: Any, name: str, section: str) -> int | None:
    try:
      return _uint(raw, name)
    except NativeLoopError as exc:
      _mark(section, _fail("DUMP_INVALID", field=name, detail=exc.detail, **where))
      return None

  guest_va = int(expected["address_env"]["frame_guest_va"])
  sampled = _value(entry.get("sampled_edge_ordinal"), "sampled_edge_ordinal", "gpr")
  if sampled is None:
    fields = ["sampled_edge_ordinal"]
    _mark("gpr", _blocked("DUMP_FIELD_MISSING", component="arch_dump", fields=fields, **where))
    return dict.fromkeys(components, NON_PASS), diffs, detail
  if last_edge is not None and sampled < last_edge:
    diffs.append(
      _fail(
        "DUMP_STALE",
        sampled_edge_ordinal=sampled,
        last_retire_edge_ordinal=last_edge,
        detail="the dump predates this owner's last retire record; it is not the terminal state",
        **where,
      )
    )
    return dict.fromkeys(components, FAIL), diffs, detail
  detail["sampled_edge_ordinal"] = sampled

  launch = entry.get("launch")
  if not isinstance(launch, dict):
    _mark("launch", _blocked("OBSERVATION_MISSING", component="launch", **where))
  else:
    a0 = _value(launch.get("a0"), "launch.a0", "launch")
    window = _value(launch.get("window_base"), "launch.window_base", "launch")
    if a0 is None or window is None:
      fields = ["a0", "window_base"]
      _mark("launch", _blocked("DUMP_FIELD_MISSING", component="launch", fields=fields, **where))
    else:
      detail["launch"] = {
        "a0": _hex(a0),
        "window_base": _hex(window),
        "sampled_edge_ordinal": launch.get("sampled_edge_ordinal"),
      }
      if a0 != guest_va or window != guest_va:
        _mark(
          "launch",
          _fail(
            "LAUNCH_OBSERVATION_MISMATCH",
            a0=_hex(a0),
            window_base=_hex(window),
            frame_guest_va=_hex(guest_va),
            **where,
          ),
        )

  for section, prefix in (("gpr", "x"), ("fpr", "f")):
    raw = entry.get(section)
    if raw is None:
      _mark(section, _blocked("OBSERVATION_MISSING", component=section, **where))
      continue
    if not isinstance(raw, dict):
      _mark(section, _fail("DUMP_INVALID", field=section, detail="expected a register mapping", **where))
      continue
    names = [f"{prefix}{i}" for i in range(REGISTERS)]
    missing = [name for name in names if name not in raw]
    if missing:
      _mark(section, _blocked("DUMP_FIELD_MISSING", component=section, fields=missing, **where))
    for name in names:
      if name not in raw:
        continue
      got = _value(raw[name], f"{section}.{name}", section)
      if got is None:
        continue
      want = int(expected[section][name], 16)
      if got != want:
        bit_diff = om.first_diff_bit(got, want, WORD_BITS)
        _mark(
          section,
          _fail(
            f"{section.upper()}_MISMATCH",
            register=name,
            expected=_hex(want),
            observed=_hex(got),
            bit_diff=bit_diff,
            **where,
          ),
        )

  csrs = entry.get("csrs")
  if csrs is None:
    _mark("csr", _blocked("OBSERVATION_MISSING", component="csrs", **where))
  elif not isinstance(csrs, dict):
    _mark("csr", _fail("DUMP_INVALID", field="csrs", detail="expected a CSR mapping", **where))
  else:
    required, compared = owner.observed["required_csrs"], owner.observed["compared_csrs"]
    absent = [name for name in dict.fromkeys([*required, *compared]) if name not in csrs]
    if absent:
      _mark("csr", _blocked("DUMP_FIELD_MISSING", component="csrs", fields=absent, **where))
    detail["uncompared_csrs"] = sorted(str(name) for name in csrs if name not in compared)
    for name in compared:
      if name not in csrs:
        continue
      if name not in expected["csrs"]:
        _mark("csr", _blocked("CSR_NOT_IN_ORACLE", csr=name, **where))
        continue
      got = _value(csrs[name], f"csrs.{name}", "csr")
      if got is None:
        continue
      want = int(expected["csrs"][name], 16)
      if got != want:
        bit_diff = om.first_diff_bit(got, want, WORD_BITS)
        _mark(
          "csr",
          _fail(
            "CSR_MISMATCH", csr=name, expected=_hex(want), observed=_hex(got), bit_diff=bit_diff, **where
          ),
        )

  ranges = entry.get("memory")
  if ranges is None:
    _mark("memory", _blocked("OBSERVATION_MISSING", component="memory", **where))
  elif not isinstance(ranges, list):
    _mark("memory", _fail("DUMP_INVALID", field="memory", detail="expected a list of ranges", **where))
  else:
    _compare_memory(expected["memory"], ranges, owner, guest_va, dump_base, _value, _mark, detail, where)
  return components, diffs, detail


def _compare_memory(
  memory: dict[str, Any],
  ranges: list[Any],
  owner: OwnerSpec,
  guest_va: int,
  dump_base: Path | None,
  value_of: Any,
  mark: Any,
  detail: dict[str, Any],
  where: dict[str, Any],
) -> None:
  """The dump's memory ranges against the oracle: L2/HBM bytes exactly, the defined Frame bytes."""
  items: list[dict[str, Any]] = []
  for position, raw in enumerate(ranges):
    if not isinstance(raw, dict):
      name = f"memory[{position}]"
      mark("memory", _fail("DUMP_INVALID", field=name, detail="expected a mapping", **where))
      continue
    kind = str(raw.get("kind"))
    base_field = "cpu_base" if kind == "frame" else "address"
    length_raw = raw["length"] if "length" in raw else raw.get("bytes")
    items.append(
      {
        "raw": raw,
        "kind": kind,
        "base": value_of(raw.get(base_field), f"memory[{position}].{base_field}", "memory"),
        "length": value_of(length_raw, f"memory[{position}].length", "memory"),
      }
    )

  def _bytes(item: dict[str, Any], label: str) -> bytes | None:
    raw = item["raw"]
    if "hex" in raw:
      try:
        return bytes.fromhex(str(raw["hex"]))
      except ValueError:
        mark("memory", _fail("DUMP_INVALID", field=f"{label}.hex", detail="not hexadecimal", **where))
        return None
    if "file" not in raw:
      return None
    try:
      path = _relative_path(raw["file"], f"{label}.file", dump_base or Path("."))
      data = _read(path, label)
    except NativeLoopError as exc:
      mark("memory", _fail("DUMP_UNREADABLE", field=f"{label}.file", detail=exc.detail, **where))
      return None
    if raw.get("sha256") not in (None, _sha256(data)):
      mark("memory", _fail("DUMP_HASH_MISMATCH", field=f"{label}.file", path=str(path), **where))
      return None
    return data

  def _compare(
    label: str, item: dict[str, Any], want: bytes, offsets: Sequence[int], digest_ok: bool
  ) -> None:
    key = f"0x{item['base']:08x}:{len(want)}"
    data = _bytes(item, f"memory.{label}")
    if data is None:
      digest = item["raw"].get("sha256")
      if digest is None or not digest_ok:
        fields = ["hex | file | sha256"] if digest_ok else ["hex | file"]
        mark("memory", _blocked("DUMP_FIELD_MISSING", component=f"memory.{label}", fields=fields, **where))
        return
      if digest != _sha256(want):
        mark(
          "memory",
          _fail("MEMORY_SHA256_MISMATCH", range=key, expected=_sha256(want), observed=digest, **where),
        )
      detail.setdefault("compared_by", {})[label] = "sha256"
      return
    if len(data) != len(want):
      mark(
        "memory",
        _fail("MEMORY_LENGTH_MISMATCH", range=key, expected=len(want), observed=len(data), **where),
      )
      return
    bad = [offset for offset in offsets if data[offset] != want[offset]]
    if bad:
      first = bad[0]
      mark(
        "memory",
        _fail(
          "MEMORY_MISMATCH",
          range=key,
          byte_offset=first,
          expected=f"0x{want[first]:02x}",
          observed=f"0x{data[first]:02x}",
          differing_bytes=len(bad),
          bit_diff=om.first_diff_bit(data[first], want[first], 8),
          **where,
        ),
      )
    detail.setdefault("compared_by", {})[label] = "bytes"

  identity: dict[str, Any] = {}
  for want in memory["l2"]:
    if want["hex"] is None:
      continue
    label, want_bytes = want["label"], bytes.fromhex(want["hex"])
    wanted = [item for item in items if item["kind"] in MEMORY_KINDS and item["base"] == want["address"]]
    matching = [item for item in wanted if item["length"] == len(want_bytes)]
    present = {item["kind"] for item in matching}
    absent = [kind for kind in owner.observed["required_memory"].get(label, []) if kind not in present]
    if absent:
      mark(
        "memory",
        _blocked(
          "OBSERVATION_MISSING",
          component=f"memory.{label}",
          kinds=absent,
          range=f"0x{want['address']:08x}:{len(want_bytes)}",
          **where,
        ),
      )
    for item in matching:
      raw, name = item["raw"], f"{label}:{item['kind']}"
      keys = ("binding", "handle", "owner", "generation", "offset")
      identity[name] = {key: raw[key] for key in keys if key in raw}
      if "handle" in raw and str(raw["handle"]) != str(want["handle"]):
        mark(
          "memory",
          _fail(
            "DUMP_HANDLE_MISMATCH",
            component=f"memory.{name}",
            observed=raw["handle"],
            expected=want["handle"],
            **where,
          ),
        )
        continue
      _compare(name, item, want_bytes, range(len(want_bytes)), digest_ok=True)
  if identity:
    detail["memory_identity"] = identity

  frame = memory["frame"]
  if frame["hex"] is None:
    return
  frame_bytes = int(frame["length"])
  hit = next((item for item in items if item["kind"] == "frame" and item["base"] == guest_va), None)
  if hit is None:
    range_key = f"0x{guest_va:08x}:{frame_bytes}"
    mark("memory", _blocked("OBSERVATION_MISSING", component="memory.frame", range=range_key, **where))
    return
  if hit["length"] != frame_bytes:
    length_diff = _fail(
      "DUMP_LENGTH_MISMATCH",
      component="memory.frame",
      expected=frame_bytes,
      observed=hit["length"],
      **where,
    )
    mark("memory", length_diff)
    return
  defined = [False] * frame_bytes
  for start, end in frame["compared_ranges"]:
    for offset in range(start, end):
      defined[offset] = True
  # Bytes the producer could not architecturally persist (never written, or
  # already invalidated at the sample edge) are holes: they are never evidence.
  # A hole inside a compared range is the absence of required evidence, reported
  # NON_PASS, never FAIL and never PASS. Two honest producer shapes carry the
  # hole facts: a dense hex container with an `architectural_validity` map, or
  # the probe's sparse `observed` map of window offsets to real data+validity —
  # offsets absent from the map are unobserved, never zero.
  sparse = hit["raw"].get("observed") if isinstance(hit.get("raw"), dict) else None
  holes: set[int] = set()
  if isinstance(sparse, dict):
    persisted: dict[int, int] = {}
    for raw_off, rec in sparse.items():
      if not isinstance(rec, dict):
        continue
      try:
        off, data, valid = int(raw_off), int(rec["data"]), int(rec["valid"])
      except (KeyError, TypeError, ValueError):
        continue
      if 0 <= off < frame_bytes and valid == 1 and 0 <= data <= 0xFF:
        persisted[off] = data
      elif 0 <= off < frame_bytes:
        holes.add(off)
    holes.update(offset for offset in range(frame_bytes) if offset not in persisted and offset not in holes)
    want = bytes.fromhex(frame["hex"])
    compared = sorted(offset for offset in range(frame_bytes) if defined[offset])
    holes_compared = [offset for offset in compared if offset in holes]
    if holes_compared:
      mark(
        "memory",
        _blocked(
          "OBSERVATION_MISSING",
          component="memory.frame",
          detail="unpersisted frame bytes inside a compared range",
          holes=len(holes_compared),
          first_hole=holes_compared[0],
          **where,
        ),
      )
    solid = [offset for offset in compared if offset not in holes]
    bad = [offset for offset in solid if persisted[offset] != want[offset]]
    if bad:
      first = bad[0]
      mark(
        "memory",
        _fail(
          "MEMORY_MISMATCH",
          range=f"0x{hit['base']:08x}:{len(want)}",
          byte_offset=first,
          expected=f"0x{want[first]:02x}",
          observed=f"0x{persisted[first]:02x}",
          differing_bytes=len(bad),
          bit_diff=om.first_diff_bit(persisted[first], want[first], 8),
          **where,
        ),
      )
    if not bad:
      detail.setdefault("compared_by", {})["frame"] = "bytes"
    detail["frame_compared_bytes"] = len(solid)
    detail["frame_uncompared_bytes"] = frame_bytes - len(solid) - len(holes_compared)
    if holes_compared:
      detail["frame_hole_bytes"] = len(holes_compared)
    return
  validity = hit.get("architectural_validity")
  if isinstance(validity, dict):
    for raw_off, rec in validity.items():
      if not isinstance(rec, dict) or rec.get("valid") == 1:
        continue
      try:
        holes.add(int(raw_off))
      except (TypeError, ValueError):
        continue
  offsets = [offset for offset in range(frame_bytes) if defined[offset] and offset not in holes]
  holes_compared = sorted(offset for offset in holes if 0 <= offset < frame_bytes and defined[offset])
  if holes_compared:
    mark(
      "memory",
      _blocked(
        "OBSERVATION_MISSING",
        component="memory.frame",
        detail="unpersisted frame bytes inside a compared range",
        holes=len(holes_compared),
        first_hole=holes_compared[0],
        **where,
      ),
    )
  _compare("frame", hit, bytes.fromhex(frame["hex"]), offsets, digest_ok=False)
  if "frame" in detail.get("compared_by", {}):
    detail["frame_compared_bytes"] = len(offsets)
    detail["frame_uncompared_bytes"] = frame_bytes - len(offsets) - len(holes_compared)
    if holes_compared:
      detail["frame_hole_bytes"] = len(holes_compared)


# ---------------------------------------------------------------------------
# Run attestation.
# ---------------------------------------------------------------------------


def _manifest_owner_entry(entries: Any, owner: OwnerSpec) -> dict[str, Any] | None:
  if not isinstance(entries, list):
    return None
  for entry in entries:
    if not isinstance(entry, dict) or _try_int(entry.get("ctx_slot")) != owner.ctx_slot:
      continue
    wanted = (("ctx_generation", owner.ctx_generation), ("tile", owner.tile))
    same = all(_try_int(entry.get(name)) in (None, want) for name, want in wanted)
    if same:
      return entry
  return None


def _attest_case_report(
  case: dict[str, Any] | None,
  retirements_sha256: str | None,
  dump_digests: dict[str, str | None],
  diffs: list[dict[str, Any]],
) -> dict[str, Any]:
  """The case report must state the actually run variant and seal the exact capture being graded."""
  info: dict[str, Any] = {}
  if case is None:
    detail = (
      "a case report stating the actually run P1/PN and sealing the capture is required; "
      "a legacy sealed trio is not sufficient"
    )
    diffs.append(_blocked("CASE_REPORT_MISSING", detail=detail))
    return info
  path = Path(case["path"])
  info["path"] = str(path)
  if not path.is_file():
    diffs.append(_blocked("CASE_REPORT_MISSING", file=str(path)))
    return info
  try:
    data = _read(path, "case.report")
    doc = _load_document(data)
  except (NativeLoopError, yaml.YAMLError) as exc:
    diffs.append(_blocked("CASE_REPORT_INVALID", detail=str(exc)))
    return info
  info["sha256"] = _sha256(data)
  if case.get("sha256") not in (None, info["sha256"]):
    diffs.append(_blocked("CASE_REPORT_HASH", expected=case["sha256"], observed=info["sha256"]))
    return info
  if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_CASE_REPORT:
    schema = doc.get("schema") if isinstance(doc, dict) else None
    diffs.append(_blocked("CASE_REPORT_SCHEMA", expected=SCHEMA_CASE_REPORT, observed=schema))
    return info
  info["variant"] = doc.get("variant")
  if doc.get("variant") != case["variant"]:
    diffs.append(_blocked("CASE_VARIANT_MISMATCH", report=doc.get("variant"), spec=case["variant"]))
  seal = doc.get("capture_seal")
  if not isinstance(seal, dict):
    diffs.append(_blocked("CAPTURE_SEAL_MISSING", detail="the case report carries no capture_seal"))
    return info
  sealed_retire = seal.get("retirements_sha256")
  if retirements_sha256 is not None and sealed_retire != retirements_sha256:
    diffs.append(
      _blocked(
        "CAPTURE_SEAL_MISMATCH", field="retirements_sha256", seal=sealed_retire, observed=retirements_sha256
      )
    )
  sealed = seal.get("arch_dump_sha256")
  sealed_list = [] if isinstance(sealed, str) else sealed or []
  digests = [sealed] if isinstance(sealed, str) else [item for item in sealed_list if isinstance(item, str)]
  for label, digest in dump_digests.items():
    if digest is not None and digest not in digests:
      diffs.append(
        _blocked("CAPTURE_SEAL_MISMATCH", field="arch_dump_sha256", owner=label, observed=digest)
      )
  return info


def _attest_manifest_owner(
  owner: OwnerSpec, entry: dict[str, Any], packages: dict[str, Any], ref: OwnerReference | None
) -> list[dict[str, Any]]:
  """One `manifest.owners[i]` against the launch specification and the Loader-verified package."""
  diffs: list[dict[str, Any]] = []
  ow = {"owner": owner.label}
  if "slot" in entry and str(entry["slot"]) != str(owner.package["slot"]):
    diffs.append(_blocked("MANIFEST_OWNER_SLOT", manifest=entry["slot"], spec=owner.package["slot"], **ow))
  loaded = getattr(getattr(ref, "case", None), "package", None) or {}
  case = getattr(ref, "case", None)
  descriptors = getattr(case, "descriptors", None)
  sides = (("input", owner.input_bytes, "l2_to_frame"), ("output", owner.expected_output, "frame_to_l2"))
  for side, want_bytes, direction in sides:
    raw_side = entry.get(side)
    part = raw_side if isinstance(raw_side, dict) else {}
    digest = _sha256(want_bytes)
    if part.get("sha256") != digest:
      observed = part.get("sha256")
      diffs.append(_blocked("MANIFEST_GOLDEN_HASH", side=side, expected=digest, observed=observed, **ow))
    base = _int_or_none(part.get("base_iova"))
    if case is None or descriptors is None or base is None:
      continue
    for descriptor in descriptors:
      if descriptor["direction"] != direction:
        continue
      want = int(case.bindings[descriptor["handle"]]["base"])
      if base != want:
        diffs.append(
          _blocked(
            "MANIFEST_L2_PLACEMENT",
            side=side,
            handle=descriptor["handle"],
            manifest=_hex(base),
            spec=_hex(want),
            **ow,
          )
        )
  slot = str(owner.package["slot"])
  pkg = packages.get(slot)
  if not isinstance(pkg, dict):
    diffs.append(_blocked("MANIFEST_PACKAGE_MISSING", slot=slot, **ow))
  else:
    expected_identity = {
      "package_hash": loaded.get("package_hash"),
      "image_sha256": (loaded.get("image") or {}).get("bytes_sha256"),
    }
    got = {"package_hash": pkg.get("package_hash"), "image_sha256": pkg.get("image_sha256")}
    if got != expected_identity:
      diffs.append(_blocked("MANIFEST_PACKAGE_IDENTITY", manifest=got, spec=expected_identity, **ow))
    for name in ("package_hash", "image_sha256"):
      if name in entry and str(entry[name]) != str(pkg.get(name)):
        diffs.append(_blocked("MANIFEST_PACKAGE_FIELD", field=name, owner_entry=entry[name], **ow))
  if "frame_guest_va" in entry:
    manifest_va = _int_or_none(entry["frame_guest_va"])
    if manifest_va != int(owner.address_env["frame_guest_va"]):
      va = None if manifest_va is None else _hex(manifest_va)
      spec_va = _hex(int(owner.address_env["frame_guest_va"]))
      diffs.append(_blocked("MANIFEST_FRAME_GUEST_VA", manifest=va, spec=spec_va, **ow))
  if "first_owner_op_seq" in entry and entry["first_owner_op_seq"] != owner.first_owner_op_seq:
    diffs.append(
      _blocked(
        "MANIFEST_FIRST_OP_SEQ", manifest=entry["first_owner_op_seq"], spec=owner.first_owner_op_seq, **ow
      )
    )
  return diffs


def attest_run(
  spec: LaunchSpec, references: Sequence[OwnerReference], dumps: dict[OwnerKey, DumpEntry]
) -> dict[str, Any]:
  """Tie the retire stream to its sealed run, the run to the packages and the capture to its case."""
  run = spec.run_dir
  diffs: list[dict[str, Any]] = []
  info: dict[str, Any] = {"dir": str(run)}

  def _sealed(name: str) -> bytes | None:
    path = run / name
    if not path.is_file():
      diffs.append(_blocked("RUN_FILE_MISSING", file=str(path)))
      return None
    data = path.read_bytes()
    info[path.stem] = {"path": str(path), "sha256": _sha256(data)}
    return data

  def _json(data: bytes | None, name: str) -> dict[str, Any] | None:
    if data is None:
      return None
    try:
      doc = json.loads(data)
    except json.JSONDecodeError as exc:
      diffs.append(_blocked("RUN_FILE_INVALID", file=name, detail=str(exc)))
      return None
    if not isinstance(doc, dict):
      diffs.append(_blocked("RUN_FILE_INVALID", file=name, detail="not a JSON object"))
      return None
    return doc

  manifest = _json(_sealed("manifest.json"), "manifest.json")
  report = _json(_sealed("report.json"), "report.json")
  run_end = _json(_sealed("run_end.json"), "run_end.json")
  retire_b = _sealed("retirements.jsonl")
  if manifest is not None and run_end is not None:
    if run_end.get("manifest_sha256") != info["manifest"]["sha256"]:
      detail = "run_end.manifest_sha256 differs"
      diffs.append(_blocked("RUN_SEAL_MISMATCH", file="manifest.json", detail=detail))
  if report is not None and run_end is not None:
    if run_end.get("report_sha256") != info["report"]["sha256"]:
      detail = "run_end.report_sha256 differs"
      diffs.append(_blocked("RUN_SEAL_MISMATCH", file="report.json", detail=detail))
  lines = len([line for line in retire_b.splitlines() if line.strip()]) if retire_b is not None else None
  if report is not None and retire_b is not None:
    sealed = report.get("retire_records") or {}
    if sealed.get("sha256") != info["retirements"]["sha256"]:
      diffs.append(_blocked("RUN_RETIREMENTS_UNSEALED", detail="report.retire_records.sha256 differs"))
    if sealed.get("count") != lines:
      diffs.append(_blocked("RUN_RETIRE_COUNT_MISMATCH", report=sealed.get("count"), file=lines))
  context_count: int | None = None
  if manifest is not None:
    machine = manifest.get("machine") or {}
    if machine.get("backend") != "rtl" or machine.get("evidence_tier") != "one_tile_rtl":
      diffs.append(_blocked("RUN_NOT_RTL", machine=machine))
    config_sha256 = _sha256(_read(spec.config_path, "target.config"))
    manifest_sha = (manifest.get("config") or {}).get("sha256")
    if manifest_sha != config_sha256:
      diffs.append(_blocked("RUN_CONFIG_MISMATCH", manifest=manifest_sha, spec=config_sha256))
    info["verdict"] = report.get("verdict") if report is not None else None
    info["evidence_tier"] = machine.get("evidence_tier")
    count = machine.get("context_count")
    if isinstance(count, int) and not isinstance(count, bool):
      context_count = int(count)
    _attest_manifest_owners(spec, manifest, references, context_count, diffs)
  empty: DumpEntry = (None, [], {}, None)
  dump_digests = {owner.label: dumps.get(owner.key, empty)[2].get("sha256") for owner in spec.owners}
  retire_sha = info.get("retirements", {}).get("sha256")
  info["case"] = _attest_case_report(spec.case, retire_sha, dump_digests, diffs)
  return {
    "ok": not diffs,
    "diffs": diffs,
    "info": info,
    "context_count": context_count,
    "retirements": retire_b.decode("utf-8", errors="replace") if retire_b is not None else None,
  }


def _attest_manifest_owners(
  spec: LaunchSpec,
  manifest: dict[str, Any],
  references: Sequence[OwnerReference],
  context_count: int | None,
  diffs: list[dict[str, Any]],
) -> None:
  owners_out = manifest.get("owners")
  if not isinstance(owners_out, list):
    detail = "manifest.owners[] carries the per-Context golden hashes and L2 placement"
    diffs.append(_blocked("MANIFEST_OWNERS_MISSING", detail=detail))
  packages = manifest.get("packages") or {}
  refs = {ref.spec.key: ref for ref in references}
  for owner in spec.owners:
    entry = _manifest_owner_entry(owners_out, owner)
    if entry is None:
      diffs.append(_blocked("MANIFEST_OWNER_MISSING", ctx_slot=owner.ctx_slot, owner=owner.label))
    else:
      diffs.extend(_attest_manifest_owner(owner, entry, packages, refs.get(owner.key)))
    if context_count is not None and owner.ctx_slot >= context_count:
      where = {"ctx_slot": owner.ctx_slot, "context_count": context_count, "owner": owner.label}
      diffs.append(_blocked("CONTEXT_COUNT_MISMATCH", **where))


# ---------------------------------------------------------------------------
# Grading and CLI.
# ---------------------------------------------------------------------------


def grade(
  spec: LaunchSpec,
  references: Sequence[OwnerReference],
  attestation: dict[str, Any],
  dumps: dict[OwnerKey, DumpEntry],
) -> dict[str, Any]:
  """Grade everything that is observed; the verdict is FAIL > NON_PASS > PASS."""
  owner_by_key = {owner.key: owner for owner in spec.owners}
  refs_by_key = {ref.spec.key: ref for ref in references}
  diffs: list[dict[str, Any]] = list(attestation["diffs"])
  components: dict[str, str] = {"run_attestation": _status(attestation["diffs"])}
  context_count = attestation.get("context_count")
  if not isinstance(context_count, int) or isinstance(context_count, bool):
    context_count = 1 + max(owner.ctx_slot for owner in spec.owners)
  rtl: list[RtlRecord] | None = None
  by_owner: dict[OwnerKey, list[RtlRecord]] = {}
  stream_intact = False
  if attestation.get("retirements") is None:
    diffs.append(_blocked("RETIREMENTS_UNAVAILABLE"))
  else:
    rtl, parse_diffs = parse_retirements(attestation["retirements"])
    stream_intact = not parse_diffs
    diffs.extend(parse_diffs)
    unexpected: list[RtlRecord] = []
    for record in rtl:
      if record.key in owner_by_key:
        by_owner.setdefault(record.key, []).append(record)
      else:
        unexpected.append(record)
    if unexpected:
      # Structural well-formedness is owner-independent: a foreign-owner record is still graded
      # for range, lane geometry and inactive-writeback defects before the owner summary lands.
      for record in unexpected:
        diffs.extend(structural_diffs(record, context_count))
      first = unexpected[0]
      diffs.append(
        _fail(
          "UNEXPECTED_OWNER",
          count=len(unexpected),
          first={"line": first.line, "key": list(first.key), "pc": _hex(first.field("pc"))},
        )
      )
  owners_report: list[dict[str, Any]] = []
  for owner in spec.owners:
    missing = _blocked("OBSERVATION_MISSING", component="arch_dump", owner=owner.label)
    entry, load_diffs, dump_info, dump_base = dumps.get(owner.key, (None, [missing], {}, None))
    ref = refs_by_key.get(owner.key)
    owner_diffs: list[dict[str, Any]] = list(load_diffs)
    stream: list[RtlRecord] | None = None if rtl is None else by_owner.get(owner.key, [])
    available = ref is not None and ref.unavailable is None and ref.records is not None
    owner_out: dict[str, Any] = {
      "owner": _owner_where(owner),
      "oracle": {"available": available},
      "observed_arch_dump": dump_info,
    }
    if ref is None or ref.records is None:
      owner_diffs.extend(ref.env_diffs if ref is not None else [])
      reason = ref.unavailable if ref is not None else "no reference was built"
      if reason:
        owner_diffs.append(_blocked("ORACLE_UNAVAILABLE", owner=owner.label, detail=reason))
      owner_out["retire"] = {"status": NON_PASS, "records_observed": len(stream or [])}
      components_none = dict.fromkeys(TERMINAL_COMPONENTS, NON_PASS)
      owner_out["terminal"] = {"status": NON_PASS, "components": components_none}
    else:
      owner_diffs.extend([*ref.env_diffs, *ref.record_diffs, *ref.final_diffs])
      self_check = ref.self_check or {}
      if self_check and self_check.get("verdict") != PASS:
        owner_diffs.append(
          _blocked("ORACLE_SELF_CHECK", owner=owner.label, diffs=self_check.get("diffs", [])[:8])
        )
      if stream is None:
        owner_out["retire"] = {"status": NON_PASS}
      elif not stream_intact:
        # A malformed line breaks the stream's pairing authority entirely: the parse FAIL is the
        # verdict and no record-level diagnoses are emitted for a stream that cannot be trusted.
        owner_out["retire"] = {"status": FAIL, "records_observed": len(stream)}
        components[f"retire.{owner.label}"] = FAIL
      else:
        stream_report, stream_diffs = compare_owner_stream(
          ref.records, stream, policy=owner.op_seq_policy, context_count=context_count
        )
        owner_diffs.extend(stream_diffs)
        stream_report["status"] = _status(stream_diffs)
        owner_out["retire"] = stream_report
        components[f"retire.{owner.label}"] = stream_report["status"]
      last_edge = max((record.edge_ordinal for record in stream), default=None) if stream else None
      terminal_components, terminal_diffs, terminal_detail = compare_terminal(
        ref.final, entry, owner=owner, last_edge=last_edge, dump_base=dump_base
      )
      owner_diffs.extend(terminal_diffs)
      owner_out["terminal"] = {
        "status": _status(terminal_diffs),
        "components": terminal_components,
        **terminal_detail,
      }
      for name, status in terminal_components.items():
        components[f"terminal_{name}.{owner.label}"] = status
      owner_out["address_env"] = ref.address_env
    for diff in owner_diffs:
      diff.setdefault("owner", owner.label)
    diffs.extend(owner_diffs)
    owner_out["status"] = _status(owner_diffs)
    owners_report.append(owner_out)
  verdict = FAIL if any(diff["grade"] == FAIL for diff in diffs) else NON_PASS if diffs else PASS
  return {
    "schema": SCHEMA_REPORT,
    "verdict": verdict,
    "exit_code": EXIT_BY_VERDICT[verdict],
    "launch_spec": {"path": str(spec.path), "sha256": spec.sha256},
    "run": attestation["info"],
    "observed": {
      "retirements": attestation["info"].get("retirements"),
      "arch_dumps": {item["owner"]["owner"]: item["observed_arch_dump"] for item in owners_report},
    },
    "owners": owners_report,
    "components": components,
    "diffs": diffs,
    "blocked": [diff for diff in diffs if diff["grade"] == NON_PASS],
    "fields_not_compared": list(FIELDS_NOT_COMPARED),
  }


def reference_document(spec: LaunchSpec, references: Sequence[OwnerReference]) -> dict[str, Any]:
  """The expected side as an artifact: records and terminal state per owner, with provenance."""
  owners: list[dict[str, Any]] = []
  for ref in references:
    package = getattr(getattr(ref, "case", None), "package", None) or {}
    owners.append(
      {
        "owner": _owner_where(ref.spec),
        "package": {
          "slot": ref.spec.package["slot"],
          "package_hash": package.get("package_hash"),
          "image_sha256": (package.get("image") or {}).get("bytes_sha256"),
        },
        "address_env": ref.address_env,
        "oracle": ref.trace_summary,
        "self_check": {
          "verdict": (ref.self_check or {}).get("verdict"),
          "diffs": (ref.self_check or {}).get("diffs", []),
        },
        "unavailable": ref.unavailable,
        "records": ref.records,
        "final_state": ref.final,
        "diffs": [*ref.env_diffs, *ref.record_diffs, *ref.final_diffs],
      }
    )
  return {"schema": SCHEMA_REFERENCE, "launch_spec_sha256": spec.sha256, "owners": owners}


def run(launch_spec: Path, out_dir: Path, *, cache_dir: Path | None = None) -> int:
  """Grade one launch specification end to end and write the evidence."""
  evidence = Path(out_dir)
  if evidence.exists() and (not evidence.is_dir() or any(evidence.iterdir())):
    detail = f"{evidence}: evidence directories are single-attempt, use a fresh directory"
    raise NativeLoopError("OUT_NOT_EMPTY", detail)
  spec = load_launch_spec(Path(launch_spec))
  references: list[OwnerReference] = []
  for owner in spec.owners:
    try:
      references.append(execute_oracle(spec, owner, cache_dir=cache_dir))
    except scr.ScalarCaseError as exc:
      raise NativeLoopError(exc.code, exc.detail) from exc
    except (srd.SpikeRefError, OSError) as exc:
      references.append(OwnerReference.unavailable_for(owner, f"{type(exc).__name__}: {exc}"))
  dumps = {owner.key: load_arch_dump(owner) for owner in spec.owners}
  attestation = attest_run(spec, references, dumps)
  report = grade(spec, references, attestation, dumps)
  evidence.mkdir(parents=True, exist_ok=True)
  reference_path = evidence / "oracle_reference.json"
  reference_bytes = om.canonical_json(reference_document(spec, references)).encode()
  reference_path.write_bytes(reference_bytes)
  report["expected"] = {
    "path": str(reference_path),
    "sha256": _sha256(reference_bytes),
    "schema": SCHEMA_REFERENCE,
  }
  for item, ref in zip(report["owners"], references):
    if ref.self_check is not None:
      self_check_path = evidence / f"oracle_self_check_{ref.spec.label}.json"
      self_check_bytes = om.canonical_json(ref.self_check).encode()
      self_check_path.write_bytes(self_check_bytes)
      item["oracle"]["self_check"] = {"path": str(self_check_path), "sha256": _sha256(self_check_bytes)}
  report_path = evidence / "oracle_report.json"
  report_path.write_bytes(om.canonical_json(report).encode())
  print(
    json.dumps(
      {
        "verdict": report["verdict"],
        "exit_code": report["exit_code"],
        "report": str(report_path),
        "fail": sum(1 for diff in report["diffs"] if diff["grade"] == FAIL),
        "non_pass": len(report["blocked"]),
      },
      sort_keys=True,
    )
  )
  return int(report["exit_code"])


def main(argv: Sequence[str] | None = None) -> int:
  """CLI adapter: 0 PASS, 1 FAIL, 2 NON_PASS, 3 input refused (usage errors included)."""
  description = "C041 / W2-05 independent-oracle grading of a oneTile capture"
  parser = argparse.ArgumentParser(description=description)
  parser.add_argument("--launch-spec", required=True, type=Path, help="cn_native_oracle_launch/v1 document")
  parser.add_argument("--out", required=True, type=Path, help="empty evidence directory for the report")
  parser.add_argument("--spike-cache-dir", type=Path, default=None, help="spike_ref_driver cache directory")
  try:
    args = parser.parse_args(argv)
  except SystemExit as exc:
    return EXIT_INPUT if exc.code not in (None, 0) else EXIT_PASS
  try:
    return run(args.launch_spec, args.out, cache_dir=args.spike_cache_dir)
  except NativeLoopError as exc:
    summary = {"verdict": "REFUSED", "exit_code": EXIT_INPUT, "code": exc.code, "detail": exc.detail}
    print(json.dumps(summary), file=sys.stderr)
    return EXIT_INPUT


if __name__ == "__main__":
  sys.exit(main())
