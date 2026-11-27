"""Group-side RESOURCE_UPDATE stimuli, not RTL or execution evidence.

A real C029 owner allocates the Arena generation at COMMIT, not HOLD. Transport
acceptance still gates every report transition; a queued FINAL is not authority.
"""

from __future__ import annotations

import pytest

from pipeline_validator.cosim.admission import AdmissionProtocolError, AdmissionState
from pipeline_validator.cosim.tile_port import BoundaryMessage, TileProtocolStub
from pipeline_validator.tests.w1_lifecycle import start


class ObservedControlPort(TileProtocolStub):
  def __init__(self) -> None:
    super().__init__(0)
    self.sent: list[BoundaryMessage] = []

  def send(self, msg: BoundaryMessage) -> bytes:
    blob = super().send(msg)
    self.sent.append(BoundaryMessage.from_wire(blob))
    return blob


def held():
  port = ObservedControlPort()
  run = start(reads=False, ports={0: port})
  run.until(lambda: any(t.state is AdmissionState.HOLD_REQ for t in run.group.admission.tickets.values()))
  (ticket,) = run.group.admission.tickets.values()
  run.until(lambda: port.g2t_accepted_seq("CTRL") >= ticket.stage_seq["TASK_COMMIT"])
  ack(run, ticket, "TASK_COMMIT", "HOLD_READY")
  return run, port, ticket


def ack(run, ticket, stage: str, outcome: str) -> None:
  run.group.admission.handle(
    0,
    BoundaryMessage(
      "ACK",
      "CTRL",
      "T2G",
      {
        "txn_id": ticket.txn_id,
        "ack_for_message_type": stage,
        "op_seq": 0,
        "outcome": outcome,
        "wait_reason": None,
      },
    ),
    run.cycle,
  )


def report(run, ticket, version: int, arena: int) -> None:
  run.group.admission.handle(
    0,
    BoundaryMessage(
      "RESOURCE_UPDATE",
      "EVENT",
      "T2G",
      {
        "tile_id": 0,
        "ctx_slot": ticket.ctx_slot,
        "ctx_generation": ticket.ctx_generation,
        "version": version,
        "arena_alloc_gen": arena,
      },
    ),
    run.cycle,
  )


def test_provisional_hold_cannot_authorize_retire_and_final_report_requires_acceptance() -> None:
  run, port, ticket = held()
  report(run, ticket, 1, 0)
  assert ticket.arena_alloc_gen is None
  with pytest.raises(AdmissionProtocolError, match="conflicting resource report"):
    report(run, ticket, 2, 7)
  run.until(lambda: "TASK_BIND" in ticket.stage_seq)
  run.until(lambda: port.g2t_accepted_seq("CTRL") >= ticket.stage_seq["TASK_BIND"])
  ack(run, ticket, "TASK_BIND", "ACCEPTED")
  run.until(lambda: "TASK_COMMIT_FINAL" in ticket.stage_seq)
  assert port.g2t_accepted_seq("CTRL") < ticket.stage_seq["TASK_COMMIT_FINAL"]
  with pytest.raises(AdmissionProtocolError, match="conflicting resource report"):
    report(run, ticket, 2, 7)
  run.until(lambda: port.g2t_accepted_seq("CTRL") >= ticket.stage_seq["TASK_COMMIT_FINAL"])
  ack(run, ticket, "TASK_COMMIT_FINAL", "ACCEPTED")
  run.group.retirement.handle(
    0,
    BoundaryMessage(
      "RETIRE_READY",
      "CTRL",
      "T2G",
      {
        **ticket.key.to_wire_fields(),
        "ctx_slot": ticket.ctx_slot,
        "ctx_generation": ticket.ctx_generation,
        "drain_evidence_seq": 1,
      },
    ),
    run.cycle,
  )
  run.group.retirement.advance(run.cycle)
  assert not [m for m in port.sent if m.message_type == "RETIRE"]
  report(run, ticket, 2, 7)
  assert ticket.arena_alloc_gen == 7
  for version, arena in ((2, 8), (3, 8), (3, 0)):
    with pytest.raises(AdmissionProtocolError, match="conflicting resource report"):
      report(run, ticket, version, arena)
  run.group.retirement.advance(run.cycle)
  (retire,) = [m for m in port.sent if m.message_type == "RETIRE"]
  assert retire.fields["arena_alloc_gen"] == 7
  assert retire.fields["ctx_generation"] == ticket.ctx_generation


def test_released_hold_report_requires_accepted_rollback() -> None:
  run, port, ticket = held()
  report(run, ticket, 1, 0)
  run.group.admission.cancel(0, ticket.key, run.cycle)
  assert ticket.state is AdmissionState.COMPENSATE
  with pytest.raises(AdmissionProtocolError, match="conflicting resource report"):
    report(run, ticket, 2, 0)
  run.until(lambda: port.g2t_accepted_seq("CTRL") >= ticket.stage_seq["TICKET_ROLLBACK"])
  report(run, ticket, 2, 0)
  assert ticket.pool_report == (2, 0) and ticket.arena_alloc_gen is None
  assert run.group.admission._link_pool_version[0] == 2
  ack(run, ticket, "TICKET_ROLLBACK", "COMPENSATED")
  assert not run.group.admission.tickets
  assert run.leases == run.pins == 0
  assert not [m for m in port.sent if m.message_type == "TASK_COMMIT_FINAL"]
