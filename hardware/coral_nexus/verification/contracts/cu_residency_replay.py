"""T002 install/ready/invalidate witness. No Task is launched; the release supplies actual linked text."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from pipeline_validator.cosim.cu_abi import (
  CN_CU_CLASS_CAPABILITY_SETUP,
  CnCuError,
  CuOperationCommit,
  CuSetupEnvelope,
  CuSetupIdentity,
  CuTransport,
  CuTrustedCommit,
  R5Commit,
  R5Staging,
  R5Upload,
  verify_r5_receipt,
)
from pipeline_validator.cosim.program_prepare import load_program_release, prepare_program_release
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import trusted_vme_setup_for
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.package.binding_ir import H, canonical
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA


def operation_policy(base: dict, target: dict, text_bytes: int) -> dict[str, Any]:
  """Exercise the full logical quota. This is a staging fixture, not a proof of this ELF."""
  pairs = target["capabilities"]["task_limit"]
  actions = [*base["actions"]]
  events = [*base["events"]]
  phase = len(events)
  actions.append({"kind": "phase", "instances": pairs, "event": phase})
  events.append({"after": [base["actions"][0]["event"]]})
  operations = []
  for slot in range(pairs):
    actions.append({"kind": "chain", "logical_slot": slot, "bank": 0, "event": len(events)})
    events.append({"after": [phase]})
    for step in ("seed", "mac", "drain"):
      operations.append(
        {
          "chain": slot,
          "step": step,
          "pc_begin": 4,
          "pc_end": text_bytes,
          "mode": "BF16-MAC-TK2" if step == "mac" else "FP32-MAC",
          "operand_group": slot if step == "mac" else 0,
        }
      )
  return base | {
    "schema": OPERATION_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "task_pairs": pairs,
    "actions": actions,
    "events": events,
    "operations": operations,
  }


def _r5_commit(base: dict[str, Any], target: dict[str, Any], ident: CuSetupIdentity) -> R5Commit:
  """A review vector over real linked placements, not a progress proof for a v3 ELF."""
  from pipeline_validator.package.binding_ir import mode_tables

  policy = operation_policy(base, target, ident.text_bytes)
  pairs = policy["task_pairs"]
  policy.update(
    schema="cn_cu_setup_policy/v3",
    entry_class="cu_frame",
    views=[
      {
        "offset": 0,
        "byte_length": 64,
        "pc_begin": 0,
        "pc_end": ident.text_bytes,
        "readable": True,
        "writable": True,
      }
    ],
    outputs=[],
    chains=[
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 32,
        "m_mask": 65535,
        "n_mask": 65535,
      }
      for _ in range(pairs)
    ],
  )
  # Compute independent expected little-endian rows for this fixed family of review vectors.
  words = [64, 0, 0, pairs, 1, 2 + pairs, 3 * pairs, 1, pairs, 1, 0, 64]
  offset = base["actions"][0]["l2_offset"]
  words.extend([1, 0, 0, 0, 0, 0, offset, 0, 32, 0, 0, 0, 0, 0])
  words.extend([0, 0, 1, 0, 0, 0, 0, 0, 0, pairs, 0, 0, 1, 1])
  for i in range(pairs):
    words.extend([0, 0, 0, 1, 0, 0, 0, 0, 0, 0, i, 0, i + 2, 2])
  modes = {m["name"]: m for m in mode_tables()["reference"]["modes"] if m["enabled"]}
  for i, op in enumerate(policy["operations"]):
    del op["operand_group"]
    op.update(pc_begin=8 * i + 4, pc_end=8 * i + 8)
    mode = modes[op["mode"]]
    words.extend(
      [i // 3, i % 3 == 0, i % 3 == 1, i % 3 == 2, 8 * i + 4, 8 * i + 8, mode["mtype"], mode["vtype"]]
    )
  words.extend([0, 64, 0, ident.text_bytes, 1, 1])
  for _ in range(pairs):
    words.extend([0, 0, 0, 16, 16, 32, 65535, 65535, *([0] * 11)])
  table = struct.pack(f"<{len(words)}Q", *words)
  raw = canonical(policy)
  return R5Commit(
    ident,
    target["name"],
    canonical(target["capabilities"]),
    raw,
    target,
    hashlib.sha256(raw).hexdigest(),
    hashlib.sha256(b"review-only:" + ident.text_sha256 + raw).digest(),
    hashlib.sha256(table).digest(),
  )


def replay(
  package: Path,
  library: Path,
  target_path: Path,
  *,
  operations: bool = False,
  r5_receipt_sha256: str | None = None,
) -> dict[str, Any]:
  release = load_program_release(package / "release.yaml", package, config_path=H / "configs/cs1_c2.yaml")
  prepared = prepare_program_release(release)
  service = prepared.service
  setups = {k: trusted_vme_setup_for(release.packages[k]).to_c039_setup() for k in ("A", "B")}
  target = yaml.safe_load(target_path.read_bytes())
  if target_path.stem != target["name"]:
    raise ValueError("target filename and independent configuration identity disagree")
  if r5_receipt_sha256 is not None:
    if operations:
      raise ValueError("cannot mix R3 and R5 staging")
    verify_r5_receipt(library, target, receipt_sha256=r5_receipt_sha256)
  caps = canonical(target["capabilities"])
  port = RtlTileBackend(0, library=library, setups=list(setups.values()), is_unit_stub=False)
  boundaries = []
  cycle = 0
  acks: dict[str, int] = {}
  invalidated: set[str] = set()
  try:
    stage = (
      R5Staging(port.abi, target, receipt_sha256=r5_receipt_sha256)
      if r5_receipt_sha256 is not None
      else None
    )
    transport = stage.transport if stage else CuTransport(port.abi)
    if stage is None:
      transport.negotiate()
    commits: list[CuTrustedCommit] = []
    r5_commits: list[R5Commit] = []
    envelopes: list[CuSetupEnvelope] = []
    for index, (slot, setup) in enumerate(setups.items()):
      image = prepared.images[slot]
      if hashlib.sha256(image.text).digest() != setup.text_sha256:
        raise ValueError("trusted setup does not bind the linked text")
      # Test policy uses different Frame ranges per slot. Its digest is pinned here on the
      # trusted side before constructing any transport bytes. It is not an executable CU package.
      policy_obj = {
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
      identity = CuSetupIdentity.from_trusted_setup(setup.to_c())
      if stage is not None:
        review = _r5_commit(policy_obj, target, identity)
        r5_commits.append(review)
        commits.append(review)
        envelopes.append(
          CuSetupEnvelope(identity, body=review.policy, target_caps_sha256=review.target_caps_sha256)
        )
        continue
      if operations:
        policy_obj = operation_policy(policy_obj, target, identity.text_bytes)
      policy = canonical(policy_obj)
      commit_type = CuOperationCommit if operations else CuTrustedCommit
      commit = commit_type(
        identity,
        target["name"],
        caps,
        policy,
        target=target,
        expected_policy_sha256=hashlib.sha256(policy).hexdigest(),
      )
      commits.append(commit)
      envelopes.append(CuSetupEnvelope(identity, body=policy, target_caps_sha256=commit.target_caps_sha256))
    if stage is None:
      transport.set_transport_only()
      transport.bind_commits(commits)
    else:
      stage.bind(r5_commits)
    if operations:
      # A valid A prefix must not land if B has a different owner, slot, epoch or ordered table.
      a, b = envelopes
      stale = replace(b.identity, program_epoch=b.identity.program_epoch ^ 1)
      altered = json.loads(b.body)
      altered["operations"].reverse()
      reordered = canonical(altered)
      before = CuTransport.status_facts(transport.status())
      for reason, bad in (
        ("IDENTITY", replace(b, identity=replace(b.identity, program_id=a.identity.program_id))),
        ("SLOT", replace(b, identity=replace(b.identity, slot_address=a.identity.slot_address))),
        ("GENERATION", replace(b, identity=stale)),
        ("POLICY_MISMATCH", replace(b, body=reordered)),
      ):
        try:
          transport.attach([a, bad])
        except CnCuError as exc:
          if exc.code != "CU_ATTACH_REJECTED" or exc.detail != reason:
            raise
        else:
          raise ValueError(f"accepted mismatched operation setup: {reason}")
        after = CuTransport.status_facts(transport.status())
        if after["last_reject_reason"] != reason:
          raise ValueError(f"wrong rejection for {reason}")
        for field in before.keys() - {"reject_count", "attach_calls", "last_reject_reason"}:
          if before[field] != after[field]:
            raise ValueError(f"{reason}: partial attach changed {field}")
      rejection = {
        "last_reject_reason": after["last_reject_reason"],
        "altered_policy_sha256": hashlib.sha256(reordered).hexdigest(),
        "committed_before": before["envelope_committed"],
        "committed_after": after["envelope_committed"],
      }
    r5_result: dict[str, Any] = {}
    if stage is None:
      transport.attach(envelopes)
    else:
      a5, b5 = [
        R5Upload(env, c.table, c.progress_sha256) for env, c in zip(envelopes, r5_commits, strict=True)
      ]
      rejected = []
      stale_b = replace(b5.envelope.identity, program_epoch=b5.envelope.identity.program_epoch ^ (1 << 40))
      for label, invalid in (
        ("order", [b5, a5]),
        ("epoch", [a5, replace(b5, envelope=replace(b5.envelope, identity=stale_b))]),
        ("table", [a5, replace(b5, table=a5.table)]),
        ("truncated", [a5, replace(b5, table=b5.table[:-1])]),
        ("mixed", [a5, replace(b5, table_version=2)]),
        ("progress", [a5, replace(b5, progress_sha256=a5.progress_sha256)]),
        ("library", [a5, replace(b5, envelope=replace(b5.envelope, expected_library_identity=bytes(64)))]),
      ):
        try:
          stage.attach(invalid)
        except CnCuError as exc:
          if exc.code != "R5_ATTACH_REJECTED":
            raise
          if transport.status().envelope_committed or port.abi.status().retire_records:
            raise ValueError(f"partial R5 attach: {label}") from exc
          rejected.append(label)
        else:
          raise ValueError(f"accepted mismatched R5 setup: {label}")
      stage.attach([a5, b5])
      r5_result = {
        "review_vectors_only": True,
        "receipt_sha256": r5_receipt_sha256,
        "rejected": rejected,
        "tables": [c.expected_table_sha256.hex() for c in r5_commits],
      }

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
      for i, (row, bound, slot_name) in enumerate(
        zip(st["committed"], st["commitments"], setups, strict=True)
      ):
        commit = commits[i]
        if stage is not None and stage.read_table(i) != r5_commits[i].table:
          raise ValueError(f"{name}: R5 table changed for slot {slot_name}")
        identity = commit.identity
        if (
          bound["target_name"] != commit.target_name
          or bound["v2_setup_index"] != i
          or row["v2_setup_index"] != i
          or row["program_id"] != identity.program_id
          or row["package_hash"] != identity.package_hash.hex()
          or row["program_epoch"] != identity.program_epoch
          or row["slot_address"] != identity.slot_address
          or row["entry_class"] != CN_CU_CLASS_CAPABILITY_SETUP
          or bool(row["envelope_active"]) != (slot_name in expected_slots)
        ):
          raise ValueError(f"{name}: wrong identity or per-slot activity: {row}")
        for record in (bound, row):
          if (
            record["target_caps_sha256"] != target["capabilities_sha256"]
            or record["policy_sha256"] != commit.expected_policy_sha256
          ):
            raise ValueError(f"{name}: wrong per-slot target or operation commitment")
      if (
        not st["transport_only_armed"]
        or st["execute_grant_supported"]
        or any(x["execution_granted"] for x in st["committed"])
      ):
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
      "schema": "cn_cu_r5_residency_replay/v1" if stage else "cn_cu_residency_replay/v1",
      **r5_result,
      "verdict": "PASS",
      "library_sha256": library_sha256,
      "text_sha256": {s: k.text_sha256.hex() for s, k in setups.items()},
      "policy_sha256": [c.policy_sha256.hex() for c in commits],
      **({"changed_operation_order": rejection} if operations else {}),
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
  parser.add_argument("--operations", action="store_true")
  parser.add_argument("--r5-receipt-sha256")
  args = parser.parse_args()
  result = replay(
    args.package,
    args.library,
    args.target,
    operations=args.operations,
    r5_receipt_sha256=args.r5_receipt_sha256,
  )
  with args.out.open("x") as stream:
    json.dump(result, stream, indent=2)
    stream.write("\n")
