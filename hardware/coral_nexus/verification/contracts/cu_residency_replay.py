"""T002 install/ready/invalidate witness. No Task is launched; the release supplies actual linked text."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from pipeline_validator.cosim.cu_abi import CuSetupEnvelope, CuSetupIdentity, CuTransport, CuTrustedCommit
from pipeline_validator.cosim.program_prepare import load_program_release, prepare_program_release
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import trusted_vme_setup_for
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.package.binding_ir import H, canonical


def replay(package: Path, library: Path, target_path: Path) -> dict[str, Any]:
  release = load_program_release(package / "release.yaml", package, config_path=H / "configs/cs1_c2.yaml")
  prepared = prepare_program_release(release)
  service = prepared.service
  setups = {k: trusted_vme_setup_for(release.packages[k]).to_c039_setup() for k in ("A", "B")}
  target = yaml.safe_load(target_path.read_bytes())
  caps = canonical(target["capabilities"])
  port = RtlTileBackend(0, library=library, setups=list(setups.values()), is_unit_stub=False)
  boundaries = []
  cycle = 0
  acks: dict[str, int] = {}
  invalidated: set[str] = set()
  try:
    transport = CuTransport(port.abi)
    transport.negotiate()
    commits, envelopes = [], []
    for index, (slot, setup) in enumerate(setups.items()):
      image = prepared.images[slot]
      if hashlib.sha256(image.text).digest() != setup.text_sha256:
        raise ValueError("trusted setup does not bind the linked text")
      # Test policy uses different Frame ranges per slot. Its digest is pinned here on the
      # trusted side before constructing any transport bytes. It is not an executable CU package.
      policy = canonical(
        {
          "schema": "cn_cu_setup_policy/v1",
          "target_sha256": target["capabilities_sha256"],
          "frame_bytes": 64,
          "bindings": [{"name": "MAT_A", "byte_length": 64, "access": "r"}],
          "task_pairs": 0,
          "events": [{"after": []}],
          "actions": [
            {
              "kind": "move",
              "carrier": "static_index",
              "direction": "l2_to_frame",
              "binding": 0,
              "l2_offset": index * 32,
              "frame_offset": 0,
              "byte_length": 32,
              "event": 0,
            }
          ],
        }
      )
      identity = CuSetupIdentity.from_trusted_setup(setup.to_c())
      commit = CuTrustedCommit(
        identity,
        target["name"],
        caps,
        policy,
        target=target,
        expected_policy_sha256=hashlib.sha256(policy).hexdigest(),
      )
      commits.append(commit)
      envelopes.append(CuSetupEnvelope(identity, body=policy, target_caps_sha256=commit.target_caps_sha256))
    transport.set_transport_only()
    transport.bind_commits(commits)
    transport.attach(envelopes)

    def message(slot_name: str, kind: str, **extra: Any) -> BoundaryMessage:
      s = setups[slot_name]
      return BoundaryMessage(
        kind,
        "PROGRAM",
        "G2T",
        {
          "program_id": s.program_id,
          "version": s.version,
          "package_hash": s.package_hash,
          "program_epoch": s.program_epoch,
          **extra,
        },
      )

    def step() -> None:
      nonlocal cycle
      port.step(cycle)
      cycle += 1
      if port.fatal_incomplete or port.poll_retirement():
        raise ValueError("staging-only PROGRAM traffic produced a fault or a retirement")
      while (msg := port.pop_inbound()) is not None:
        if msg.channel != "PROGRAM":
          continue  # autonomous reset/resource diagnostics are not program messages
        (slot,) = [
          k
          for k, s in setups.items()
          if s.program_id == msg.fields["program_id"] and s.package_hash == msg.fields["package_hash"]
        ]
        if msg.message_type == "PROGRAM_READ_REQ":
          answer, payload = service.handle_read_req(msg)
          port.send(replace(answer, payload=payload))
        elif msg.message_type == "PROGRAM_INSTALL_ACK":
          service.handle_install_ack(msg)
          if msg.install_handle is None:
            raise ValueError("missing actual install handle")
          acks[slot] = msg.install_handle
        elif msg.message_type == "INVALIDATE_ACK":
          service.handle_invalidate_ack(msg)
          invalidated.add(slot)
        else:
          raise ValueError(f"unexpected PROGRAM message {msg.message_type}")

    def checkpoint(name: str, expected_slots: set[str]) -> None:
      st = CuTransport.status_facts(transport.status())
      if (st["envelope_active"], st["v2_setup_handshaken"], st["envelope_committed"]) != (
        len(expected_slots),
        2,
        2,
      ):
        raise ValueError(f"{name}: wrong live residency: {st}")
      for row, (slot_name, setup) in zip(st["committed"], setups.items(), strict=True):
        if row["slot_address"] != setup.slot_address or bool(row["envelope_active"]) != (
          slot_name in expected_slots
        ):
          raise ValueError(f"{name}: wrong identity or per-slot activity: {row}")
      if not st["transport_only_armed"] or any(x["execution_granted"] for x in st["committed"]):
        raise ValueError(f"{name}: staging granted execution")
      boundaries.append(
        {
          "boundary": name,
          "group_step": cycle,
          "ready_slots": sorted(expected_slots),
          "slots": st["committed"],
        }
      )

    def until(predicate: Any, description: str) -> None:
      for _ in range(8192):
        if predicate():
          return
        step()
      raise ValueError(f"timeout: {description}")

    until(lambda: int(port.abi.status().setup_committed) == 2, "both trusted setup beats")
    checkpoint("both staged, no installed text", set())
    for index, slot in enumerate(("A", "B")):
      install = message(slot, "PROGRAM_INSTALL", slot=setups[slot].slot_address)
      service.handle_install(install)
      port.send(install)
      until(lambda slot=slot: slot in acks, f"{slot} verified real text")
      checkpoint(f"{slot} install ACK before READY", set(("A", "B")[:index]))
      ready = message(slot, "PROGRAM_READY", local_handle=acks[slot])
      service.handle_ready(ready)
      port.send(ready)
      until(lambda index=index: transport.status().envelope_active == index + 1, f"{slot} ready")
      checkpoint(f"{slot} ready", set(("A", "B")[: index + 1]))
    for index, slot in enumerate(("A", "B")):
      inv = message(slot, "PROGRAM_INVALIDATE")
      service.handle_invalidate(inv)
      port.send(inv)
      until(lambda slot=slot: slot in invalidated, f"{slot} invalidate ACK")
      checkpoint(f"{slot} invalidated", set(("A", "B")[index + 1 :]))
    with library.open("rb") as binary:
      library_sha256 = hashlib.file_digest(binary, "sha256").hexdigest()
    return {
      "schema": "cn_cu_residency_replay/v1",
      "verdict": "PASS",
      "library_sha256": library_sha256,
      "text_sha256": {s: k.text_sha256.hex() for s, k in setups.items()},
      "policy_sha256": [c.policy_sha256.hex() for c in commits],
      "boundaries": boundaries,
      "service": service.stats,
      "retirements": int(port.abi.status().retire_records),
    }
  finally:
    port.close()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  for key in ("package", "library", "target", "out"):
    parser.add_argument(f"--{key}", type=Path, required=True)
  args = parser.parse_args()
  result = replay(args.package, args.library, args.target)
  with args.out.open("x") as stream:
    json.dump(result, stream, indent=2)
    stream.write("\n")
