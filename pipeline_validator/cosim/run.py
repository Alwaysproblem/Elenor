"""Cosim run harness (C040e / W1-05): one real Group, external RTL Tiles, byte-exact verdict.

``run_cosim`` drives the production ``TileGroup`` with ``RtlTileBackend`` boundary ports over the
eight-entry CN C ABI, the production ``AdmissionCoordinator``/``RetirementCoordinator`` and
``NativeTileServices`` MEMORY/PROGRAM adapters, Loader-verified trusted program setups, and a real
``ByteStore``.  Nothing is emulated on the Tile side: the RTL library owns execution; the harness
owns time (P4), admission/retirement, services, and the golden comparison.

Exit codes (W1 plan section 15, C040):

- 0  PASS       -- controlled completion, closure holds, golden bytes/retire count exact
- 1  non-PASS   -- controlled FAIL/FAULT, or an explicitly ungraded CU input-only capture
- 2  INCOMPLETE -- crash, timeout, or closure violation; ``incomplete.json`` is the only verdict file
- 3  error      -- invalid inputs/configuration, or an uncaught Python exception

``manifest.json``, ``report.json`` and the ``run_end.json`` seal are written only on controlled
completion.  An INCOMPLETE run writes ``incomplete.json`` (``cn_cosim_incomplete/v1``) and never
receives a seal; a missing or invalid seal is itself proof the run is not PASS evidence.

Negative scenarios (``expect.outcome: fault_or_incomplete``) exercise the fail-stop path: a
controlled FAULT completion is additionally reset through the explicit ``TileGroup.reset`` and the
post-reset residual set is recorded; the acceptance requirement is that this set is empty.  A PASS
verdict under a negative expectation is impossible by construction and reported as FAIL.
"""

from __future__ import annotations

import hashlib
import json
import sys
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig, _StrictHwYamlLoader
from ..execution_ir import ExecTileGroupTask, launch_descriptors
from ..loader import load_program
from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package import LoadedPackage
from ..tile_group import TileGroup
from ..workload_ir import load_workload_ir
from . import abi as cn_abi
from .incomplete import build_incomplete_document, write_incomplete
from .program_prepare import load_program_release, prepare_program_release
from .program_service import TrustedVmeProgramSetup
from .rtl_backend import RtlTileBackend
from .w3_trace_capture import CosimTraceSession, probe_env, trace_summary

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIO_SCHEMA = "cn_one_tile_scalar_smoke/v1"
REPORT_SCHEMA = "cn_cosim_report/v1"
MANIFEST_SCHEMA = "cn_cosim_manifest/v1"
RUN_END_SCHEMA = "cn_cosim_run_end/v1"
VME_TRANSPORT_REFUSAL = "VME_POLICY_TRANSPORT_UNAVAILABLE: C ABI v2 carries no VME policy"

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2
EXIT_ERROR = 3

# The library path a bare `cn cosim` falls back to when --cosim-library is not given. The RTL
# build slice (C040e top/Bazel integration) owns what lands here; a missing file is a validation
# refusal, never a skipped check.
DEFAULT_LIBRARY = Path("out/coral_nexus/build/libcn_cosim.so")

OUTCOME_PASS = "pass"
OUTCOME_FAULT_OR_INCOMPLETE = "fault_or_incomplete"


class CosimInputError(ValueError):
  """A refused cosim input: scenario, config, mask, library or package root. Exit code 3."""


# ---------------------------------------------------------------------------
# scenario schema validation
# ---------------------------------------------------------------------------

_SCENARIO_KEYS = {
  "schema",
  "name",
  "kernel_mlir",
  "release_scenario",
  "package_root",
  "launch",
  "input",
  "output",
  "expect",
  "budget",
  "inject",
}


@dataclass(frozen=True)
class SmokeScenario:
  """One validated ``cn_one_tile_scalar_smoke/v1`` contract; every value cross-checked."""

  name: str
  kernel_mlir: str  # repo-relative path of the ELENOR control-plane module
  release_scenario: str  # repo-relative path of the cn_program_scenario/v1 release contract
  package_root: str  # repo-relative path of the `cn package` output directory
  launch_slot: str
  input_binding: str
  input_bytes: bytes
  input_sha256: str
  output_binding: str
  output_bytes: bytes  # the golden expectation, never observed data
  output_sha256: str
  expect_outcome: str
  expect_retire_records: int | None  # None under a negative outcome: execution never legally starts
  expect_sequencer_faulted: bool
  expect_fault_ring_writes: int | None
  inject_program_byte_offset: int | None  # deterministic HBM corruption of the uploaded text
  suppress_retire_authorization: bool  # disconnect the coordinator's RETIRE grant: closure never completes
  max_cycles: int
  raw: dict[str, Any]

  @property
  def negative(self) -> bool:
    return self.expect_outcome == OUTCOME_FAULT_OR_INCOMPLETE


def _fail(field: str, detail: str) -> CosimInputError:
  return CosimInputError(f"scenario ${field}: {detail}")


def _hex256(value: Any, field: str) -> str:
  if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
    raise _fail(field, f"expected a lowercase sha256 hex string, got {value!r}")
  return value


def _positive_int(value: Any, field: str, *, minimum: int = 0) -> int:
  if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
    raise _fail(field, f"expected an int >= {minimum}, got {value!r}")
  return value


def _pack_i32_le(values: Any, field: str) -> bytes:
  if not isinstance(values, list) or not values:
    raise _fail(field, "expected a non-empty list of i32 values")
  out = bytearray()
  for index, value in enumerate(values):
    if isinstance(value, bool) or not isinstance(value, int) or not -(1 << 31) <= value < (1 << 31):
      raise _fail(f"{field}[{index}]", f"expected an i32, got {value!r}")
    out += value.to_bytes(4, "little", signed=True)
  return bytes(out)


def validate_scenario(document: Any, *, source: str = "<scenario>") -> SmokeScenario:
  """Strictly validate one parsed ``cn_one_tile_scalar_smoke/v1`` document.

  Exactness rules: input/output bytes are rebuilt from the declared i32 lanes and must reproduce
  the pinned sha256 (double-entry inconsistency is a rejection), lanes must be non-empty, and the
  outcome contract decides which terminal fields are even meaningful.  Binding-level checks
  (existence, size, permissions) run once the referenced release scenario is loaded, because the
  launch binding table is owned by the release contract, never duplicated here.
  """
  if not isinstance(document, dict):
    raise CosimInputError(f"{source}: expected a mapping at the top level")
  unknown = sorted(set(document) - _SCENARIO_KEYS)
  if unknown:
    raise _fail("", f"unknown keys {unknown}")
  if document.get("schema") != SCENARIO_SCHEMA:
    raise _fail(".schema", f"expected {SCENARIO_SCHEMA}, got {document.get('schema')!r}")
  for key in sorted(_SCENARIO_KEYS - {"schema", "inject"}):
    if key not in document:
      raise _fail(f".{key}", "missing required key")
  name = document["name"]
  if not isinstance(name, str) or not name:
    raise _fail(".name", "expected a non-empty string")
  kernel_mlir = document["kernel_mlir"]
  release_scenario = document["release_scenario"]
  package_root = document["package_root"]
  for field, value in (
    (".kernel_mlir", kernel_mlir),
    (".release_scenario", release_scenario),
    (".package_root", package_root),
  ):
    if not isinstance(value, str) or not value or value.startswith("/"):
      raise _fail(field, f"expected a repo-relative path string, got {value!r}")

  launch = document["launch"]
  if not isinstance(launch, dict) or set(launch) != {"slot"}:
    raise _fail(".launch", "expected exactly {slot}")
  launch_slot = launch["slot"]
  if launch_slot not in ("A", "B"):
    raise _fail(".launch.slot", f"must name a pinned freeze slot (A or B), got {launch_slot!r}")

  def golden(side: str) -> tuple[str, bytes, str]:
    section = document[side]
    if not isinstance(section, dict) or set(section) != {"binding", "values_i32", "sha256"}:
      raise _fail(f".{side}", "expected exactly {binding, values_i32, sha256}")
    binding = section["binding"]
    if not isinstance(binding, str) or not binding:
      raise _fail(f".{side}.binding", "expected a launch binding name")
    payload = _pack_i32_le(section["values_i32"], f".{side}.values_i32")
    digest = _hex256(section["sha256"], f".{side}.sha256")
    actual = hashlib.sha256(payload).hexdigest()
    if actual != digest:
      raise _fail(f".{side}.sha256", f"pinned digest does not match the declared lanes ({actual})")
    return binding, payload, digest

  input_binding, input_bytes, input_sha256 = golden("input")
  output_binding, output_bytes, output_sha256 = golden("output")
  if input_binding == output_binding:
    raise _fail(".output.binding", "input and output must be distinct bindings")

  expect = document["expect"]
  if not isinstance(expect, dict) or not set(expect) <= {"outcome", "terminal", "retire_records"}:
    raise _fail(".expect", "unknown keys: expected a subset of {outcome, terminal, retire_records}")
  if "outcome" not in expect or "terminal" not in expect:
    raise _fail(".expect", "missing required keys outcome/terminal")
  outcome = expect["outcome"]
  if outcome not in (OUTCOME_PASS, OUTCOME_FAULT_OR_INCOMPLETE):
    raise _fail(
      ".expect.outcome", f"expected one of {(OUTCOME_PASS, OUTCOME_FAULT_OR_INCOMPLETE)}, got {outcome!r}"
    )
  inject = document.get("inject")
  inject_offset: int | None = None
  suppress_retire = False
  if inject is not None:
    if outcome != OUTCOME_FAULT_OR_INCOMPLETE:
      raise _fail(".inject", "injection is only legal under expect.outcome: fault_or_incomplete")
    if not isinstance(inject, dict) or len(inject) != 1:
      raise _fail(".inject", "expected exactly one injection kind")
    if set(inject) == {"corrupt_program_text_byte"}:
      corruption = inject["corrupt_program_text_byte"]
      if not isinstance(corruption, dict) or set(corruption) != {"offset"}:
        raise _fail(".inject.corrupt_program_text_byte", "expected exactly {offset}")
      inject_offset = _positive_int(corruption["offset"], ".inject.corrupt_program_text_byte.offset")
    elif set(inject) == {"suppress_retire_authorization"}:
      # C040e required negative: the coordinator's RETIRE authorization is disconnected. The
      # kernel executes and retires every instruction natively, but no RETIRE ever reaches the
      # Tile, so the run can never close as PASS -- the budget expires as INCOMPLETE_TIMEOUT.
      if inject["suppress_retire_authorization"] is not True:
        raise _fail(".inject.suppress_retire_authorization", "expected exactly true")
      suppress_retire = True
    else:
      raise _fail(".inject", "expected {corrupt_program_text_byte} or {suppress_retire_authorization}")

  terminal = expect["terminal"]
  if not isinstance(terminal, dict) or set(terminal) != {"sequencer_faulted"} | (
    {"fault_ring_writes"} if outcome == OUTCOME_PASS else set()
  ):
    raise _fail(
      ".expect.terminal",
      "positive outcome expects exactly {sequencer_faulted, fault_ring_writes}; "
      "negative expects exactly {sequencer_faulted}",
    )
  faulted = terminal["sequencer_faulted"]
  if type(faulted) is not bool:
    raise _fail(".expect.terminal.sequencer_faulted", f"expected a bool, got {faulted!r}")
  if outcome == OUTCOME_PASS and faulted:
    raise _fail(
      ".expect.terminal.sequencer_faulted",
      "the golden smoke never faults; fault expectations belong to a negative scenario",
    )
  if outcome == OUTCOME_FAULT_OR_INCOMPLETE:
    if inject_offset is not None and not faulted:
      # bad-digest: the install fault drains through the fail-stop sequencer path
      raise _fail(
        ".expect.terminal.sequencer_faulted",
        "a negative bad-digest scenario must fault the sequencer when the drain completes",
      )
    if suppress_retire and faulted:
      # retire-disconnect: no protocol violation exists; the task just never closes, so the
      # budget must expire with a healthy (never faulted) sequencer
      raise _fail(
        ".expect.terminal.sequencer_faulted",
        "a retire-disconnect scenario times out without any protocol fault; "
        "expect sequencer_faulted: false",
      )
  fault_ring_writes: int | None = None
  if outcome == OUTCOME_PASS:
    fault_ring_writes = _positive_int(terminal["fault_ring_writes"], ".expect.terminal.fault_ring_writes")
  retire_records: int | None = None
  if outcome == OUTCOME_PASS:
    if "retire_records" not in expect:
      raise _fail(".expect.retire_records", "the positive smoke must pin the exact retire count")
    retire_records = _positive_int(expect["retire_records"], ".expect.retire_records", minimum=1)
  elif "retire_records" in expect:
    raise _fail(
      ".expect.retire_records",
      "a negative outcome never authorizes execution, so no exact retire count is meaningful",
    )

  budget = document["budget"]
  if not isinstance(budget, dict) or set(budget) != {"max_cycles"}:
    raise _fail(".budget", "expected exactly {max_cycles}")
  max_cycles = _positive_int(budget["max_cycles"], ".budget.max_cycles", minimum=1)

  return SmokeScenario(
    name=name,
    kernel_mlir=kernel_mlir,
    release_scenario=release_scenario,
    package_root=package_root,
    launch_slot=launch_slot,
    input_binding=input_binding,
    input_bytes=input_bytes,
    input_sha256=input_sha256,
    output_binding=output_binding,
    output_bytes=output_bytes,
    output_sha256=output_sha256,
    expect_outcome=outcome,
    expect_retire_records=retire_records,
    expect_sequencer_faulted=faulted,
    expect_fault_ring_writes=fault_ring_writes,
    inject_program_byte_offset=inject_offset,
    suppress_retire_authorization=suppress_retire,
    max_cycles=max_cycles,
    raw=document,
  )


# ---------------------------------------------------------------------------
# pure verdict helpers (unit-tested at function boundary)
# ---------------------------------------------------------------------------


def compare_bytes_exact(expected: bytes, actual: bytes | None) -> tuple[str, ...]:
  """Byte-exact golden comparison; returns one entry per mismatch, capped deterministically.

  ``actual=None`` means the bytes never materialized (an uninitialised device read), which is a
  full mismatch, never zero-fill.
  """
  if actual is None:
    return (f"output never materialized: all {len(expected)} bytes uninitialised",)
  failures: list[str] = []
  if len(actual) != len(expected):
    failures.append(f"length mismatch: got {len(actual)} bytes, expected {len(expected)}")
  mismatches = [index for index, (exp, got) in enumerate(zip(expected, actual)) if exp != got]
  shown = mismatches[:16]
  for index in shown:
    failures.append(f"byte {index}: got 0x{actual[index]:02x}, expected 0x{expected[index]:02x}")
  if len(mismatches) > len(shown):
    failures.append(f"... and {len(mismatches) - len(shown)} further byte mismatches")
  return tuple(failures)


def evaluate_verdict(*, faulted: bool, golden_failures: tuple[str, ...], negative: bool) -> str:
  """Completion verdict under the outcome contract.

  A Group-level fault outranks golden mismatches.  Under a negative expectation a PASS is
  impossible by construction: corruption that never surfaces is a harness/RTL failure, reported
  FAIL so the negative case can never be mistaken for evidence of correct installation.
  """
  if faulted:
    return "FAULT"
  if golden_failures:
    return "FAIL"
  if negative:
    return "FAIL"
  return "PASS"


def classify_run(
  *,
  run_error_kind: str | None,
  run_error: BaseException | None,
  fatal_latched: bool,
  done: bool,
  credit_closed: bool,
  seq_closed: bool,
  staged_clear: bool,
  unclosed: list[str],
  budget_cycles: int,
) -> tuple[str | None, str]:
  """The INCOMPLETE classification of one run end: pure precedence, no side effects.

  Returns ``(verdict, cause)`` where verdict is None for a controlled completion.  Precedence:
  the in-run exception (fatal or protocol) outranks a latched DUT fatal, which outranks the
  timeout, which outranks broken transport closure, which outranks residual ledger objects.
  """
  if run_error_kind is not None:
    detail = f"{type(run_error).__name__}: {run_error}" if run_error is not None else "unknown"
    verdict = "INCOMPLETE_FATAL" if run_error_kind == "fatal" else "INCOMPLETE_PROTOCOL"
    return verdict, detail
  if fatal_latched:
    return "INCOMPLETE_FATAL", "the DUT latched a fatal the run cannot recover from"
  if not done:
    return "INCOMPLETE_TIMEOUT", f"cycle budget {budget_cycles} exhausted without natural completion"
  if not credit_closed or not seq_closed or not staged_clear:
    broken = []
    if not credit_closed:
      broken.append("credit closure")
    if not seq_closed:
      broken.append("message-sequence closure")
    if not staged_clear:
      broken.append("staged transport")
    return "INCOMPLETE_UNCLOSED", "controlled stop with broken " + "/".join(broken)
  if unclosed:
    return "INCOMPLETE_UNCLOSED", "controlled stop with unclosed ledger objects"
  return None, ""


def evidence_tier(num_tiles: int, rtl_tile_mask: int, backend: str) -> str:
  """The tier a run may claim; mixed configurations are debug evidence only (W1-05)."""
  full_mask = (1 << num_tiles) - 1
  if backend != "rtl":
    return backend
  if rtl_tile_mask == full_mask:
    return "one_tile_rtl" if num_tiles == 1 else "four_tile_rtl"
  return "mixed_debug_only"


# ---------------------------------------------------------------------------
# trusted setup derivation (Loader-verified values only)
# ---------------------------------------------------------------------------


def trusted_setup_for(loaded: Any) -> cn_abi.TrustedProgramSetup:
  """Build the C ABI trusted setup of one Loader-verified package; nothing here is wire data."""
  (kernel,) = loaded.view["binding_manifest"]["kernels"]
  if kernel.get("entry_class") == "cu_frame":
    raise CosimInputError("CU_EXECUTION_UNAVAILABLE: cu_frame cannot be projected to bare v2 launch")
  linked = kernel["linked_slot"]
  text = loaded.text
  return cn_abi.TrustedProgramSetup(
    program_id=int(linked["program_id"]),
    version=int(kernel["kernel_version"]),
    package_hash=bytes.fromhex(loaded.package_hash),
    program_epoch=0,
    slot_address=int(linked["text_base"]),
    text_base=int(linked["text_base"]),
    text_bytes=len(text),
    text_sha256=hashlib.sha256(text).digest(),
    entry_pc=int(loaded.view["image"]["entry"]),
  )


def scalar_launch_setup_for(loaded: LoadedPackage) -> cn_abi.TrustedProgramSetup:
  """The v2 scalar backend cannot install the policy that authorizes a VME launch."""
  if loaded.vme_policy.is_vme:
    raise CosimInputError(VME_TRANSPORT_REFUSAL)
  return trusted_setup_for(loaded)


def trusted_vme_setup_for(
  loaded: Any, *, program_epoch: int = 0, program_id: int | None = None, slot_address: int | None = None
) -> TrustedVmeProgramSetup:
  """Build the reusable trusted C039 + C045 setup adapter payload for one Loader-verified package."""
  (kernel,) = loaded.view["binding_manifest"]["kernels"]
  # Native placement and block membership are part of the Loader-verified
  # image, not caller-selectable setup parameters.
  native = kernel.get("native_entry")
  if native is not None:
    pinned_pid = kernel["slot_pin"]["program_id"]
    pinned_slot = loaded.view["image"]["link_layout"]["text_base"]
    if program_id not in (None, pinned_pid) or slot_address not in (None, pinned_slot):
      raise ValueError("native VME setup disagrees with sealed slot identity")
    program_id = pinned_pid
  if "linked_slot" in kernel:
    base = trusted_setup_for(loaded)
    use_pid = base.program_id if program_id is None else program_id
    use_slot = base.slot_address if slot_address is None else slot_address
    text_base = base.text_base
    text_bytes = base.text_bytes
    text_sha256 = base.text_sha256
    entry_pc = base.entry_pc
    version = base.version
    pkg_hash = base.package_hash
  else:
    if program_id is None:
      raise ValueError(
        "program_id is required for a package without binding_manifest.kernels[0].linked_slot"
      )
    text = loaded.text
    text_base = int(loaded.view["image"]["link_layout"]["text_base"])
    use_pid = int(program_id)
    use_slot = text_base if slot_address is None else int(slot_address)
    text_bytes = len(text)
    text_sha256 = hashlib.sha256(text).digest()
    entry_pc = int(loaded.view["image"]["entry"])
    version = int(kernel["kernel_version"])
    pkg_hash = bytes.fromhex(loaded.package_hash)
  policy_words = loaded.vme_policy.to_setup_words()
  return TrustedVmeProgramSetup(
    program_id=use_pid,
    version=version,
    package_hash=pkg_hash,
    program_epoch=program_epoch,
    slot_address=use_slot,
    text_base=text_base,
    text_bytes=text_bytes,
    text_sha256=text_sha256,
    entry_pc=entry_pc,
    vme_policy_words=policy_words,
    asm_ranges=tuple(tuple(r) for r in native["asm_ranges"]) if native is not None else (),
  )


# ---------------------------------------------------------------------------
# target config
# ---------------------------------------------------------------------------


def load_cs1_target(config_path: Path) -> dict[str, Any]:
  """Read and validate the cs1 target config the cosim machine is built from."""
  try:
    document = yaml.safe_load(Path(config_path).read_text())
  except OSError as exc:
    raise CosimInputError(f"config {config_path}: {exc}") from exc
  if not isinstance(document, dict) or document.get("kind") != "cs1_target":
    raise CosimInputError(f"config {config_path}: expected a cs1_target, got kind {document.get('kind')!r}")
  constraints = document.get("constraints")
  if not isinstance(constraints, dict):
    raise CosimInputError(f"config {config_path}: missing constraints")
  for field in ("context_count", "tile_count", "program_slots", "itcm_bytes", "dtcm_bytes"):
    value = constraints.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
      raise CosimInputError(f"config {config_path}: constraints.{field} must be a positive int")
  return document


# ---------------------------------------------------------------------------
# the harness
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write_json(path: Path, document: Mapping[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _bp_status(ports: Mapping[int, RtlTileBackend]) -> dict[str, dict[str, Any]]:
  """Final non-blocking status snapshot of every link; unreadable links say so in-band."""
  out: dict[str, dict[str, Any]] = {}
  for tile_id, port in sorted(ports.items()):
    try:
      st = port.abi.status()
      out[str(tile_id)] = {
        "fatal_code": int(st.fatal_code),
        "proto_err": int(st.proto_err),
        "message_seq_gap_seen": int(st.message_seq_gap_seen),
        "accepted_but_unreturned_credit": int(st.accepted_but_unreturned_credit),
        "tick_count": int(st.tick_count),
        "posedge_count": int(st.posedge_count),
        "staged_pending": int(st.staged_pending),
        "setup_total": int(st.setup_total),
        "setup_committed": int(st.setup_committed),
        "retire_records": int(st.retire_records),
      }
    except Exception as exc:  # a dead library must not erase the rest of the diagnosis
      out[str(tile_id)] = {"error": f"{type(exc).__name__}: {exc}"}
  return out


def _residual_pending(group: TileGroup, ports: Mapping[int, RtlTileBackend]) -> list[dict[str, Any]]:
  """The honest residual pending set: live tickets, owed service state, unreturned transport."""
  pending: list[dict[str, Any]] = []
  for ticket in group.admission.tickets.values():
    pending.append(
      {
        "state": "admission_ticket",
        "tile_id": ticket.tile_id,
        "txn_id": ticket.txn_id,
        "ticket_state": ticket.state.name,
        "ctx_slot": ticket.ctx_slot,
      }
    )
  for entry in group.native_services.snapshot()["deferred"]:
    pending.append(
      {
        "state": "deferred_mem_req",
        "tile_id": entry["tile_id"],
        "txn_id": entry["txn_id"],
        "slice_id": entry["slice_id"],
      }
    )
  for item in group.native_services.execution_unclosed():
    pending.append({"state": "memory_reference", "detail": item})
  for tile_id, port in sorted(ports.items()):
    snapshot = port.snapshot()
    for link, pool in sorted(snapshot["credits"].items()):
      # ChannelCreditLedger keys are flat "CHANNEL.DIRECTION" pairs, not nested maps.
      channel, _, direction = link.rpartition(".")
      if pool["in_flight"] or pool["occupancy"]:
        pending.append(
          {
            "state": "g2t_outbox" if direction == "G2T" else "memory_reference",
            "tile_id": tile_id,
            "channel": channel,
            "direction": direction,
            "in_flight": pool["in_flight"],
            "occupancy": pool["occupancy"],
          }
        )
    if snapshot.get("staged_pending"):
      pending.append(
        {
          "state": "g2t_outbox",
          "tile_id": tile_id,
          "channel": "staged",
          "count": int(snapshot["staged_pending"]),
        }
      )
  return pending


def _fault_records(group: TileGroup) -> list[dict[str, Any]]:
  """Record only faults accepted by the Group from real FAULT_REPORT messages."""
  return [
    {
      "code": rec.code.name,
      "severity": rec.severity,
      "source": rec.source,
      "engine_id": rec.engine_id,
      "tile_id": rec.tile_id,
      "context_id": rec.context_id,
      "offending_addr": rec.offending_addr,
      "aux0": rec.aux0,
      "aux1": rec.aux1,
    }
    for rec in (group.fault_ring.read(slot) for slot in range(group.fault_ring.write_count))
    if rec is not None
  ]


def _post_reset_closure(group: TileGroup) -> dict[str, Any]:
  """Explicit quiescent recovery after a completed fail-stop drain, then the residual measurement.

  The negative-scenario acceptance reads ``residual_after_reset``: it must be empty.  A reset
  refusal is evidence, never an exception out of the harness.
  """
  result: dict[str, Any] = {"reset_completed": False, "reset_error": None, "residual_after_reset": None}
  try:
    group.reset()
    result["reset_completed"] = True
  except MemoryInvariantError as exc:
    result["reset_error"] = f"{type(exc).__name__}: {exc}"
    return result
  residual = sorted(set(group.unclosed_l2_objects()) | set(group.native_services.execution_unclosed()))
  tickets = [f"txn={ticket.txn_id}:{ticket.state.name}" for ticket in group.admission.tickets.values()]
  result["residual_after_reset"] = sorted(residual + tickets)
  return result


@dataclass
class ExecutionWindow:
  end_cycle: int
  retirements: list[tuple[int, cn_abi.NativeRetirement]]
  status: dict[str, dict[str, Any]]
  credit_closed: bool
  seq_closed: bool
  staged_clear: bool
  unclosed: list[str]
  incomplete: dict[str, Any] | None

  def retire_bytes(self) -> bytes:
    rows = (
      {"tile": tile, "lane": r.lane, "edge_ordinal": r.edge_ordinal, "words": list(r.words)}
      for tile, r in self.retirements
    )
    return b"".join((json.dumps(row, sort_keys=True) + "\n").encode() for row in rows)


def drive_group(
  group: TileGroup,
  ports: Mapping[int, RtlTileBackend],
  cycle: int,
  max_cycles: int,
  *,
  before_step: Callable[[int], None] | None = None,
  after_step: Callable[[int, TileGroup], None] | None = None,
  closure_pending: Callable[[], bool] | None = None,
) -> ExecutionWindow:
  """One clock authority for the scalar smoke and the observed native loop."""
  ordered_ports = sorted(ports.items())
  retirements: list[tuple[int, cn_abi.NativeRetirement]] = []

  def collect_retirements() -> None:
    for tile, port in ordered_ports:
      while port.poll_retirement():
        record = port.pop_retirement()
        if record is not None:
          retirements.append((tile, record))

  end = cycle + max_cycles
  done = False
  run_error: tuple[str, BaseException] | None = None
  while not done and cycle < end:
    if before_step is not None:
      before_step(cycle)
    try:
      done = group.step(cycle)
    except cn_abi.CnAbiError as exc:
      run_error = ("fatal", exc)
      break
    except MemoryInvariantError as exc:
      run_error = ("protocol", exc)
      break
    if done and group.sequencer.faulted and not group.reset_domain.is_done:
      # TileGroup.step reports task completion, not completion of the fail-stop reset FSM.
      done = False
    if done and closure_pending is not None:
      # Group completion can precede the final Tile-local credit. Keep the
      # same clock, observers and original deadline through that receipt.
      done = not closure_pending()
    collect_retirements()
    if after_step is not None:
      after_step(cycle, group)
    cycle += 1
  collect_retirements()

  status = _bp_status(ports)
  fatal = {str(t): p.fatal_incomplete for t, p in ordered_ports if p.fatal_incomplete is not None}
  credit_closed = group.credit_invariants_hold() and all(
    s.get("accepted_but_unreturned_credit") == 0 for s in status.values()
  )
  seq_closed = all(s.get("message_seq_gap_seen") == 0 and s.get("fatal_code") == 0 for s in status.values())
  staged_clear = all(s.get("staged_pending") == 0 for s in status.values())
  unclosed = sorted(set(group.unclosed_l2_objects()) | set(group.native_services.execution_unclosed()))
  verdict, cause = classify_run(
    run_error_kind=run_error[0] if run_error else None,
    run_error=run_error[1] if run_error else None,
    fatal_latched=bool(fatal),
    done=done,
    credit_closed=credit_closed,
    seq_closed=seq_closed,
    staged_clear=staged_clear,
    unclosed=unclosed,
    budget_cycles=max_cycles,
  )
  incomplete = None
  if verdict is not None:
    incomplete = build_incomplete_document(
      verdict=verdict,
      cause=cause,
      cycle=cycle,
      budget_cycles=max_cycles,
      timed_out=verdict == "INCOMPLETE_TIMEOUT",
      credit_closed=credit_closed,
      seq_closed=seq_closed,
      bp_status=status,
      unclosed=unclosed,
      residual_pending=_residual_pending(group, ports),
      retire_records_collected=len(retirements),
      fatal_details=fatal or None,
    )
  return ExecutionWindow(
    cycle, retirements, status, credit_closed, seq_closed, staged_clear, unclosed, incomplete
  )


def run_cosim(
  scenario: Path, backend: str, rtl_tile_mask: int, config: Path, out: Path, library: Path | None = None
) -> int:
  """Run one cosim scenario to its verdict; exit codes per the module docstring.

  Input/configuration refusals raise nothing here: they print a precise error and return 3, as
  do uncaught exceptions.  INCOMPLETE outcomes return 2 with ``incomplete.json`` as the only
  verdict artifact.
  """
  try:
    return _run_cosim_impl(scenario, backend, rtl_tile_mask, config, out, library)
  except CosimInputError as exc:
    print(f"cosim: {exc}", file=sys.stderr)
    return EXIT_ERROR
  except Exception:
    traceback.print_exc()
    return EXIT_ERROR


def _run_cosim_impl(
  scenario_path: Path,
  backend: str,
  rtl_tile_mask: int,
  config_path: Path,
  out_dir: Path,
  library: Path | None,
) -> int:
  scenario_path = Path(scenario_path)
  config_path = Path(config_path)
  out_dir = Path(out_dir)
  # An evidence directory holds exactly one run. A rerun into a used directory could leave the
  # previous run's PASS seal beside this run's INCOMPLETE diagnosis, or keep a stale PASS seal
  # when the rerun fails before writing one -- refused here, before anything is written.
  if out_dir.is_dir() and any(out_dir.iterdir()):
    present = sorted(p.name for p in out_dir.iterdir())
    raise CosimInputError(
      f"out directory {out_dir} already holds {present[:8]}: evidence directories are "
      "single-attempt, use a fresh directory"
    )

  # ---- validation (exit 3 on any refusal; nothing is executed, nothing is written) ----------
  if backend != "rtl":
    raise CosimInputError(f"backend must be 'rtl' (the only non-stub cosim backend), got {backend!r}")
  if isinstance(rtl_tile_mask, bool) or not isinstance(rtl_tile_mask, int) or rtl_tile_mask < 1:
    raise CosimInputError(f"rtl tile mask must be a positive int, got {rtl_tile_mask!r}")
  try:
    document = yaml.load(scenario_path.read_text(), Loader=_StrictHwYamlLoader)
  except (OSError, ValueError, yaml.YAMLError) as exc:
    raise CosimInputError(f"scenario {scenario_path}: {exc}") from exc
  if isinstance(document, dict) and document.get("schema") == "cn_cu_v4_onetile/v1":
    from .native_cu import run_v4_scenario

    return run_v4_scenario(document, scenario_path, config_path, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") == "cn_cu_inputs/v1":
    from .native_cu import run_inputs

    return run_inputs(document, scenario_path, config_path, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") == "cn_cu_asymmetric_onetile/v1":
    from .cu_asymmetric import run_plan as run_asymmetric

    return run_asymmetric(document, scenario_path, config_path, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") == "cn_cu_onetile/v1":
    from .native_cu import run_plan as run_cu

    return run_cu(document, scenario_path, config_path, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and "schema" not in document and isinstance(document.get("case"), str):
    from .cu_terminals import NATIVE_CASES

    if document["case"] in NATIVE_CASES:
      from .native_cu import run_plan as run_cu

      return run_cu(document, scenario_path, config_path, library, rtl_tile_mask, out_dir)
  target = load_cs1_target(config_path)
  constraints = target["constraints"]
  num_tiles = int(constraints["tile_count"])
  context_count = int(constraints["context_count"])
  full_mask = (1 << num_tiles) - 1
  if rtl_tile_mask & ~full_mask:
    raise CosimInputError(
      f"rtl tile mask {rtl_tile_mask:#x} names tiles outside the {num_tiles}-tile target {target['name']}"
    )
  if isinstance(document, dict) and document.get("schema") in (
    "cn_vme_onetile/v1",
    "cn_w5_vme_kernel_smoke/v1",
  ):
    from .native_vme import run_plan

    return run_plan(document, scenario_path, config_path, target, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") == "cn_vme_dual_onetile/v1":
    from .native_vme_dual import run_plan as run_dual_plan

    return run_dual_plan(document, scenario_path, config_path, target, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") in (
    "cn_w5_rvv_kernel_smoke/v1",
    "cn_rvv_onetile/v1",
    "cn_w5_softmax_kernel_smoke/v1",
    "cn_softmax_onetile/v1",
    "cn_w5_recurrence_kernel_smoke/v1",
    "cn_recurrence_onetile/v1",
  ):
    from .native_rvv import run_plan as run_rvv_plan

    return run_rvv_plan(document, scenario_path, config_path, target, library, rtl_tile_mask, out_dir)
  if isinstance(document, dict) and document.get("schema") == "cn_w3_vme_e2e/v1":
    from .native_vme_w3 import run_plan as run_w3_vme_plan

    return run_w3_vme_plan(document, scenario_path, config_path, target, library, rtl_tile_mask, out_dir)
  scen = validate_scenario(document, source=str(scenario_path))

  library_path = Path(library) if library is not None else (REPO_ROOT / DEFAULT_LIBRARY)
  if not library_path.is_file():
    raise CosimInputError(
      f"RTL cosim library not found at {library_path}; pass --cosim-library after `cn build` produces it"
    )
  # The library is built per cs1 variant (cs1_c1/cs1_c2 differ in context count); a library built
  # for a different target is a wiring error, not an execution failure. The `cn build` evidence
  # ships build_meta.json beside the library; when it is absent (foreign library) the harness
  # cannot prove the match, so it records nothing and proceeds.
  build_meta_path = library_path.parent / "build_meta.json"
  if build_meta_path.is_file():
    try:
      build_meta = json.loads(build_meta_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
      raise CosimInputError(f"build meta {build_meta_path} unreadable: {exc}") from exc
    meta_target = build_meta.get("target")
    meta_contexts = build_meta.get("context_count")
    if meta_target != target["name"] or meta_contexts != context_count:
      raise CosimInputError(
        f"library {library_path} was built for target {meta_target!r} (context_count {meta_contexts!r}) "
        f"but this run targets {target['name']} (context_count {context_count}); "
        "rebuild with `cn build --config <the cosim config>`"
      )
    library_sha256 = hashlib.sha256(library_path.read_bytes()).hexdigest()
    if build_meta.get("library_sha256") not in (None, library_sha256):
      raise CosimInputError(
        f"library {library_path} sha256 {library_sha256} does not match build_meta.json "
        f"{build_meta['library_sha256']}; the library was replaced after the build evidence"
      )
  mlir_path = (REPO_ROOT / scen.kernel_mlir).resolve()
  if not mlir_path.is_file():
    raise CosimInputError(f"kernel control-plane module not found: {mlir_path}")
  release_path = (REPO_ROOT / scen.release_scenario).resolve()
  if not release_path.is_file():
    raise CosimInputError(f"release scenario not found: {release_path}")
  package_root = (REPO_ROOT / scen.package_root).resolve()
  if not package_root.is_dir():
    raise CosimInputError(
      f"package root {package_root} missing; build the release with "
      "`cn package --binding hardware/coral_nexus/kernels/bindings/scalar_ctl_v1.yaml --config <cfg>`"
    )
  rtl_tiles = [tile for tile in range(num_tiles) if rtl_tile_mask & (1 << tile)]
  if len(rtl_tiles) > 1:
    raise CosimInputError(
      "multi-tile rtl masks are refused for now: ProgramResidencyManager.attach forbids sharing "
      "one ProgramService across tiles and ProgramService cannot share one HBMRegion (the image "
      "upload would double-bind); the per-tile service/HBM split is an open production gap"
    )

  # ---- Loader-verified release and trusted setups (unchanged production machinery) ------------
  release = load_program_release(release_path, package_root, config_path=config_path)
  launched = release.packages[scen.launch_slot]
  setup = scalar_launch_setup_for(launched)

  # ---- cross-checks against the release-owned launch binding table ---------------------------
  bindings = release.bindings
  for side, name, permission in (("input", scen.input_binding, "r"), ("output", scen.output_binding, "w")):
    binding = bindings.get(name)
    if binding is None:
      raise CosimInputError(f"scenario $.{side}.binding {name!r} is not a release launch binding")
    size = len(scen.input_bytes) if side == "input" else len(scen.output_bytes)
    if binding.size_bytes != size:
      raise CosimInputError(
        f"scenario $.{side}: {size} bytes do not fill binding {name} ({binding.size_bytes} bytes)"
      )
    if permission not in binding.permissions:
      raise CosimInputError(f"scenario $.{side}.binding {name} lacks {permission!r} permission")
  input_range = bindings[scen.input_binding]
  output_range = bindings[scen.output_binding]
  if (
    input_range.base_iova < output_range.base_iova + output_range.size_bytes
    and output_range.base_iova < input_range.base_iova + input_range.size_bytes
  ):
    raise CosimInputError("scenario input and output bindings overlap")

  # ---- validator control plane: compiled fresh for THIS machine's target ---------------------
  hw = HardwareConfig().with_overrides(num_tiles=num_tiles)
  sim = SimConfig(fidelity="full_memory", context_count=context_count)
  module = load_workload_ir(str(mlir_path))
  program = compile_program(module, hw, sim, binding_assumptions=bindings, source_name=scen.kernel_mlir)
  loaded = load_program(program, hw, sim, actual_bindings=bindings)
  if not isinstance(loaded.compiled.entry, ExecTileGroupTask):
    raise CosimInputError(
      f"control plane {scen.kernel_mlir} compiled to a model entry; "
      "the smoke requires a standalone group task"
    )
  entry: ExecTileGroupTask = loaded.compiled.entry

  # ---- machine construction ------------------------------------------------------------------
  store = ByteStore()
  probe_dir = out_dir / "probe"
  inject_ref = (
    "bad_digest"
    if scen.inject_program_byte_offset is not None
    else ("suppress_retire" if scen.suppress_retire_authorization else "none")
  )
  trace = CosimTraceSession(
    out_dir=out_dir / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"scalar_{scen.name}",
    window_id="w0",
    scenario_id=scen.name,
    t_id="T-05",
    config_refs={"inject_plan_ref": inject_ref},
    notes=f"scalar_smoke {scen.name} slot={scen.launch_slot}",
  )
  tier = evidence_tier(num_tiles, rtl_tile_mask, backend)
  reset_evidence: dict[str, Any] | None = None
  with probe_env(probe_dir):
    ports = {
      tile: RtlTileBackend(
        tile, library=library_path, is_unit_stub=False, setups=(setup,), incomplete_out_dir=out_dir
      )
      for tile in rtl_tiles
    }
    try:
      group = TileGroup(
        hw,
        tracer=trace.tracer,
        fidelity=sim.fidelity,
        context_count=context_count,
        memory_trace=True,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
      )
      trace.bind(ports)

      cycle = 0
      init_limit = 10000
      while not group.profile_controller.initialized:
        if cycle >= init_limit:
          raise CosimInputError("the Group profile controller never initialized")
        group.profile_controller.step(cycle)
        cycle += 1

      group.begin_launch(program, bindings)

      prepared = prepare_program_release(release, hbm=group.hbm)
      manager = group.program_table
      identities = {}
      for tile in rtl_tiles:
        identities = prepared.attach(manager, tile)
      identity = identities[scen.launch_slot]
      for role_id, role in sorted(entry.role_bindings.items()):
        group.admission.register_launch(
          entry.binding_id, role_id=role_id, identity=identity, descriptors=tuple(launch_descriptors(role))
        )

      # ---- deterministic corruption (negative scenarios only, before any execution) ---------------
      if scen.inject_program_byte_offset is not None:
        if scen.inject_program_byte_offset >= len(launched.text):
          raise CosimInputError(
            f"inject offset {scen.inject_program_byte_offset} is outside the {len(launched.text)}-byte text"
          )
        source_iova = int(release.scenario["slots"][scen.launch_slot]["hbm_iova"])
        address = source_iova + scen.inject_program_byte_offset
        original = store.read_hbm(address, 1)
        store.seed_hbm(address, bytes([original[0] ^ 0xFF]))

      input_binding = bindings[scen.input_binding]
      store.seed_hbm(input_binding.base_iova, scen.input_bytes)
      output_binding = bindings[scen.output_binding]
      store.validate_seed_coverage()

      group.load_task(entry, input_bindings=bindings)

      # ---- execution -----------------------------------------------------------------------------
      # Negative injection: the RETIRE authorization wire is disconnected. The RTL retires every
      # instruction natively and RETIRE_READY may still bind, but the coordinator's advance() grants
      # nothing, so the admission ticket never closes and the budget must expire as INCOMPLETE.
      if scen.suppress_retire_authorization:
        group.retirement.suppress_authorization = True
      observed = drive_group(group, ports, cycle, scen.max_cycles, after_step=trace.step)
      cycle, retirements, status = observed.end_cycle, observed.retirements, observed.status
      credit_closed, seq_closed = observed.credit_closed, observed.seq_closed
      staged_clear, unclosed = observed.staged_clear, observed.unclosed
    finally:
      for port in ports.values():
        port.close()

  if observed.incomplete is not None:
    trace.finish(end_cycle=cycle, fault_segment=True, run_checkers=True)
    doc = observed.incomplete
    path = write_incomplete(out_dir, doc)
    suffix = "; negative outcome satisfied" if scen.negative else ""
    print(f"cosim: {doc['verdict']}: {doc['cause']} ({path}){suffix}", file=sys.stderr)
    return EXIT_INCOMPLETE

  # ---- controlled completion: golden comparison, then the sealed evidence trio ---------------
  try:
    output_actual: bytes | None = store.read_hbm(output_binding.base_iova, len(scen.output_bytes))
  except MemoryInvariantError:
    output_actual = None
  trace_res = trace.finish(
    end_cycle=cycle,
    fault_segment=(scen.negative or bool(group.sequencer.faulted)),
    final_memory=output_actual,
    run_checkers=True,
  )
  byte_failures = compare_bytes_exact(scen.output_bytes, output_actual)
  golden_failures = list(byte_failures)
  if scen.expect_retire_records is not None and len(retirements) != scen.expect_retire_records:
    golden_failures.append(f"retire records: got {len(retirements)}, expected {scen.expect_retire_records}")
  sequencer_faulted = bool(group.sequencer.faulted)
  if sequencer_faulted != scen.expect_sequencer_faulted:
    golden_failures.append(
      f"sequencer faulted: got {sequencer_faulted}, expected {scen.expect_sequencer_faulted}"
    )
  fault_ring_writes = int(group.fault_ring.write_count)
  if scen.expect_fault_ring_writes is not None and fault_ring_writes != scen.expect_fault_ring_writes:
    golden_failures.append(
      f"fault ring writes: got {fault_ring_writes}, expected {scen.expect_fault_ring_writes}"
    )
  fault_records_evidence = _fault_records(group)
  verdict = evaluate_verdict(
    faulted=sequencer_faulted, golden_failures=tuple(golden_failures), negative=scen.negative
  )

  retire_bytes = observed.retire_bytes()
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "retirements.jsonl").write_bytes(retire_bytes)

  if scen.negative:
    reset_evidence = _post_reset_closure(group)

  actual_output_sha256 = hashlib.sha256(output_actual).hexdigest() if output_actual is not None else None
  manifest = {
    "schema": MANIFEST_SCHEMA,
    "scenario": {"path": str(scenario_path), "sha256": _sha256_file(scenario_path), "name": scen.name},
    "release_scenario": {"path": scen.release_scenario, "sha256": _sha256_file(release_path)},
    "config": {"path": str(config_path), "sha256": _sha256_file(config_path), "target": target["name"]},
    "library": {"path": str(library_path), "sha256": _sha256_file(library_path)},
    "kernel_mlir": {"path": scen.kernel_mlir, "sha256": _sha256_file(mlir_path)},
    "control_plane": {"artifact_hash": program.artifact_hash, "source_hash": program.source_hash},
    "packages": {
      slot: {
        "package_hash": pkg.package_hash,
        "image_sha256": pkg.view["image"]["bytes_sha256"],
        "text_sha256": hashlib.sha256(pkg.text).hexdigest(),
      }
      for slot, pkg in sorted(release.packages.items())
    },
    "golden": {
      "input_sha256": scen.input_sha256,
      "output_sha256": scen.output_sha256,
      "retire_records": scen.expect_retire_records,
    },
    "injection": (
      None
      if scen.inject_program_byte_offset is None
      else {
        "kind": "corrupt_program_text_byte",
        "slot": scen.launch_slot,
        "offset": scen.inject_program_byte_offset,
      }
    ),
    "machine": {
      "backend": backend,
      "rtl_tile_mask": rtl_tile_mask,
      "num_tiles": num_tiles,
      "context_count": context_count,
      "evidence_tier": tier,
    },
    "launch": {"slot": scen.launch_slot, "program_identity": repr(identity)},
  }
  _write_json(out_dir / "manifest.json", manifest)

  # outcome_satisfied is exact, not a heuristic: positive requires PASS. Negative requires the
  # controlled fault path AND the explicit post-drain reset succeeding AND an empty residual set:
  # a FAULT sealed while the reset recovery failed or left residue is real evidence of the fault
  # but is NOT the accepted negative outcome (INCOMPLETE outcomes never reach this report).
  negative_satisfied = (
    verdict == "FAULT"
    and reset_evidence is not None
    and reset_evidence["reset_completed"]
    and reset_evidence["residual_after_reset"] == []
  )
  outcome_satisfied = verdict == "PASS" if not scen.negative else negative_satisfied
  report = {
    "schema": REPORT_SCHEMA,
    "verdict": verdict,
    "expect_outcome": scen.expect_outcome,
    "outcome_satisfied": outcome_satisfied,
    "evidence_tier": tier,
    "cycles": cycle,
    "budget_cycles": scen.max_cycles,
    "drained": True,
    "drain_reason": "natural_completion",
    "bp_status": status,
    "credit_ok": credit_closed,
    "message_seq_complete": seq_closed,
    "staged_clear": staged_clear,
    "unclosed": unclosed,
    "l2_closed": not unclosed,
    "sequencer": {"done": bool(group.sequencer.done), "faulted": sequencer_faulted},
    "fault_ring_writes": fault_ring_writes,
    "fault_records": fault_records_evidence,
    "retire_records": {
      "count": len(retirements),
      "expected": scen.expect_retire_records,
      "sha256": hashlib.sha256(retire_bytes).hexdigest(),
    },
    "golden": {
      "output_sha256_expected": scen.output_sha256,
      "output_sha256_actual": actual_output_sha256,
      "bytes_equal": not byte_failures,
      "failures": golden_failures,
    },
    "reset_closure": reset_evidence,
    "trace": trace_summary(trace_res),
    "native_services": group.native_services.snapshot()["stats"],
  }
  _write_json(out_dir / "report.json", report)

  run_end = {
    "schema": RUN_END_SCHEMA,
    "verdict": verdict,
    "controlled_completion": True,
    "cycles": cycle,
    "manifest_sha256": _sha256_file(out_dir / "manifest.json"),
    "report_sha256": _sha256_file(out_dir / "report.json"),
  }
  _write_json(out_dir / "run_end.json", run_end)

  print(f"cosim: {verdict} ({tier}) in {cycle} cycles; evidence {out_dir}", file=sys.stderr)
  return EXIT_PASS if verdict == "PASS" else EXIT_FAIL
