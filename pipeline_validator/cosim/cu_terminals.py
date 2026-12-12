"""W6 closure stimuli around a frozen CU schedule, never a new oneTile injection kind."""

from __future__ import annotations

from pathlib import Path

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import fail

from ..config import _StrictHwYamlLoader
from ..package.cu_operand import operand_moves
from ..package.cu_progress import _form
from . import abi, wire
from .cu_abi import canonical_bytes, sha256_hex
from .cu_capture import file_sha256
from .cu_plan import MODE_PINS, resolve_plan
from .rtl_backend import TickObservation
from .run import REPO_ROOT, CosimInputError

W6 = REPO_ROOT / "hardware/coral_nexus/verification/scenarios/w6"
CASES = {
  "U4-a": W6 / "u4a_multi_instance_failstop.yaml",
  "U4-b": W6 / "u4b_late_obligation_scope.yaml",
  "U4-c": W6 / "u4c_generation_barrier.yaml",
  "U4-d": W6 / "u4d_cancel_reuse.yaml",
}
# The W6 RTL bench consumes only the U4 catalog. Q4 runs two independent
# native launches of the same dual plan, varying the first CANCEL_TASK owner.
NATIVE_CASES = CASES | {f"Q4-{ctx}": W6 / f"q4_ctx{ctx}_cancel.yaml" for ctx in MODE_PINS["dual"]}


def _document(data: bytes) -> dict:
  try:
    doc = yaml.load(data, Loader=_StrictHwYamlLoader)
  except (ValueError, yaml.YAMLError) as exc:
    raise CosimInputError(f"invalid W6 input: {exc}") from exc
  if not isinstance(doc, dict):
    raise CosimInputError("expected W6 mapping")
  return doc


def _validate_case(case: dict) -> None:
  # The checked-in W6 stimulus is the authority. Only the location of the
  # independently rebuilt, byte-identical two-slot release may change.
  name, inject = case.get("case"), case.get("inject")
  if not isinstance(name, str) or name not in NATIVE_CASES or not isinstance(inject, dict):
    raise CosimInputError("unknown W6 terminal case")
  root = inject.get("package_root")
  if not isinstance(root, str) or not root:
    raise CosimInputError("invalid W6 package root")
  reference = _document(NATIVE_CASES[name].read_bytes())
  reference["inject"]["package_root"] = root
  try:
    matches = canonical_bytes(reference) == canonical_bytes(case)
  except (TypeError, ValueError) as exc:
    raise CosimInputError(f"invalid W6 fields: {exc}") from exc
  if not matches:
    raise CosimInputError(f"{name}: W6 stimulus or expectations differ from the declared case")


def load_case(scenario: Path) -> dict:
  """Shared by the W6 unit bench and offline regrade; no library or package required."""
  case = _document(scenario.read_bytes())
  _validate_case(case)
  return case


def resolve_case(case: dict) -> tuple[dict, Path, Path]:
  _validate_case(case)
  inject = case["inject"]
  plan = (REPO_ROOT / inject["plan"]).resolve()
  if not plan.is_relative_to(W6.parent) or not plan.is_file():
    raise CosimInputError("missing or external W6 oneTile plan")
  data = plan.read_bytes()
  if sha256_hex(data) != inject["plan_sha256"]:
    raise CosimInputError("W6 oneTile plan identity changed")
  doc = _document(data) | {"package_root": inject["package_root"]}
  # Validate the *entire* original plan, including single-pin controls and
  # operand stressors. W6 selects an existing mode, not a partial CU plan.
  root, oracle = resolve_plan(doc)
  if inject["mode"] not in doc["modes"] or inject["ctx"] not in MODE_PINS[inject["mode"]]:
    raise CosimInputError("W6 owner is not scheduled")
  members = ["release.yaml", "slot_freeze.json", "A/cu_progress.json"]
  for slot in ("A", "B"):
    members.extend(f"{slot}/{f}" for f in ("package.json", "compiled_program.json", "image.elf"))
  for name in members:
    member = (root / name).resolve()
    if not member.is_relative_to(root) or not member.is_file():
      raise CosimInputError(f"missing or external W6 release member: {name}")
  if (
    file_sha256(root / "release.yaml") != inject["release_sha256"]
    or file_sha256(oracle) != inject["oracle_sha256"]
  ):
    raise CosimInputError("W6 release or oracle identity changed")
  return doc, root, oracle


def stimulus(case: dict, kernel: dict) -> dict:
  inject = case["inject"]
  if inject["trigger"] == "stale_a2":
    # Follow the last A dependency, not its action-table position.
    action = operand_moves(kernel["setup_policy"])[-1][0]
    return inject | {"action": action}
  return inject


class TerminalJournal:
  """Observe every accepted link beat; request cancellation only *after* a genuine retirement."""

  def __init__(self, inject: dict, slots):
    self._channels = {s["slot_id"]: s["channel"] for s in slots}
    self._ctx = inject["ctx"]
    self._pins = MODE_PINS[inject["mode"]]
    self._form = {
      "first_vtmv": "vtmv.v.t",
      "dual_mac": "vtfmm.alt.tvv",
      "first_mac": "vtfmm.alt.tvv",
      "stale_a2": None,
    }[inject["trigger"]]
    self._seen: dict[int, int] = {}
    self.trigger: dict | None = None
    self.issued_cycle: int | None = None
    self.accepted: list[dict] = []
    self.link: list[dict] = []

  def observe(self, tick: TickObservation) -> None:
    # G2T collect receipts carry no data. The backend retains the exact
    # matched pin bytes in receipt order; body beats must NOT be decoded.
    accepted = iter(tick.g2t_accepted)
    for index, rec in enumerate(tick.records):
      if rec.kind == abi.CN_REC_G2T_ACCEPT:
        beat = next(accepted)
        direction, data, body = "G2T", beat.beat, beat.beat_index != 0
        if not body and beat.message_type == "CANCEL_TASK":
          self.accepted.append(
            {"cycle": tick.cycle, "edge": tick.posedge, "fields": wire.unpack(data).values}
          )
      elif rec.kind == abi.CN_REC_T2G_BEAT:
        direction, data, body = "T2G", rec.data, index in tick.t2g_body
      else:
        continue
      self.link.append(
        {
          "cycle": tick.cycle,
          "edge": tick.posedge,
          "direction": direction,
          "channel": self._channels[rec.slot_id],
          "body": body,
          "hex": data.hex(),
        }
      )

  def retired(self, record: abi.NativeRetirement) -> None:
    if self._form is None or self.trigger is not None:
      return
    ctx = record.field("ctx_slot")
    if ctx not in self._pins or ctx in self._seen or record.field("trap"):
      return
    if _form(record.field("instruction"), multi=True) != self._form:
      return
    self._seen[ctx] = record.field("ctx_generation")
    if len(self._seen) == len(self._pins):
      self.trigger = {
        "tile": 0,
        "lane": record.lane,
        "edge_ordinal": record.edge_ordinal,
        "words": list(record.words),
      }

  def after_step(self, cycle: int, machine, admissions: dict) -> None:
    if self.trigger is None or self.issued_cycle is not None:
      return
    if any(owner not in admissions for owner in self._seen.items()):
      fail("W6 trigger outside admitted generations")
    owner = admissions[self._ctx, self._seen[self._ctx]]["owner"]
    for ticket in machine.admission.tickets.values():
      if (
        ticket.accepted
        and ticket.tile_id == owner["tile_id"]
        and ticket.ctx_slot == self._ctx
        and ticket.ctx_generation == owner["ctx_generation"]
        and ticket.key.to_wire_fields() == owner["task_key"]
      ):
        machine.admission.cancel(ticket.tile_id, ticket.key, cycle)
        self.issued_cycle = cycle
        return
    fail("W6 trigger without its live admission ticket")

  def services(self, group, port, window) -> dict:
    return {
      "cancel": {"trigger": self.trigger, "issued_cycle": self.issued_cycle, "accepted": self.accepted},
      "link": self.link,
      "status": window.status,
      "credits": port.credits.snapshot(),
      "credit_closed": window.credit_closed,
      "seq_closed": window.seq_closed,
      "staged_clear": window.staged_clear,
      "t2g_seq_gap_seen": port.t2g_seq_gap_seen,
      "native_services": group.native_services.snapshot(),
      "retirement": group.retirement.snapshot(),
      "admission_stats": dict(group.admission.stats),
      "group_faulted": group.sequencer.faulted,
      "reset_done": group.reset_domain.is_done,
      "poisoned_reason": group.poisoned_reason,
    }
