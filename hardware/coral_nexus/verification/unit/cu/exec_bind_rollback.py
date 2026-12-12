"""Exercise a rejected exec binding against the actual W1 control RTL. Never execute a CU via a CS1 lib."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from pipeline_validator.cosim.cu_exec_projection import project_exec_n1
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.tests.c040a_native_cases import ControlPort, start


def run(library: Path, release: Path, target: Path) -> dict:
  loaded = load_program_release(release / "release.yaml", release, config_path=target)
  caps = yaml.safe_load(target.read_bytes())
  allowed = tuple(project_exec_n1(p, target=caps, program_epoch=0) for p in loaded.packages.values())
  port = ControlPort(library)
  try:
    real = start(2, port)
    group = real.group
    group.admission.restrict_exec_programs(0, allowed)
    real.until(lambda: bool(port.messages("TASK_COMMIT", sent=True)))
    (ticket,) = group.admission.tickets.values()
    event = group.event_table.get(ticket.route.event_id)
    assert real.pins == real.leases == 1 and event is not None and event.participant_refs == 1
    real.until(lambda: bool(port.messages("TICKET_ROLLBACK", sent=True)))
    assert ticket in group.admission.tickets.values() and not ticket.accepted
    real.finish(fault=True)
    acks = [(m.fields["ack_for_message_type"], m.fields["outcome"]) for m in port.messages("ACK")]
    assert acks == [
      ("TASK_PLAN", "ACCEPTED"),
      ("TASK_COMMIT", "HOLD_READY"),
      ("TICKET_ROLLBACK", "COMPENSATED"),
    ], acks
    (rollback,) = port.messages("TICKET_ROLLBACK", sent=True)
    (hold,) = port.messages("TASK_COMMIT", sent=True)
    assert (
      rollback.fields["txn_id"] == hold.fields["txn_id"] and rollback.message_seq == hold.message_seq + 1
    )
    for name in ("TASK_BIND", "TASK_BIND_DESC", "TASK_COMMIT_FINAL", "CANCEL_TASK"):
      assert not port.messages(name, sent=True), name
    assert not port.messages("TASK_COMPLETION") and not port.messages("MEM_REQ")
    assert real.pins == real.leases == event.participant_refs == 0 and not group.admission.tickets
    assert not group.unclosed_l2_objects()
    return {
      "scope": "Group pre-enqueue refusal + real W1 HOLD and rollback, not production CU execution",
      "wire": port.summary(),
      "acks": acks,
      "txn": hold.fields["txn_id"],
      "hold_seq": hold.message_seq,
      "rollback_seq": rollback.message_seq,
      "pins": real.pins,
      "leases": real.leases,
      "participant_refs": event.participant_refs,
    }
  finally:
    port.close()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  for n in ("library", "release", "target", "out"):
    parser.add_argument(n, type=Path)
  a = parser.parse_args()
  a.out.write_text(json.dumps(run(a.library, a.release, a.target), indent=2) + "\n")
