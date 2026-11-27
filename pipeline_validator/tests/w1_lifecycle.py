"""C035 test drivers: real Group resources, compiled Grids and observed C ABI traffic."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from xdsl.dialects.builtin import ModuleOp

from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.program_service import ProgramImage
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.tile_port import BoundaryMessage, TilePort
from pipeline_validator.dialects.elenor import (
  NestAllocOp,
  NestAwaitOp,
  NestContextOp,
  NestDispatchOp,
  NestReleaseOp,
  NestReturnOp,
  NestTask,
  NestTaskRangeOp,
  TileProgramDefOp,
  TileReturnOp,
  TileSignalOp,
)
from pipeline_validator.execution_ir import ExecTileGroupTask, ExecTileRoleBinding, launch_descriptors
from pipeline_validator.runtime.program_table import ProgramIdentity, ResidencyError, ResidencyStorage
from pipeline_validator.tests.test_cn_abi_phase import BUILD_SCRIPT, IMAGE, REPO
from pipeline_validator.tests.test_runtime import (
  L2_WAIT_BYTES,
  L2_WAIT_DIMS,
  context_resources,
  make_waiting_mfe_program,
  prepare_group_source,
  tile_resources,
)
from pipeline_validator.tile_group import TileGroup


def reader_module(
  participants: int, grids: int, leases: int, reads: bool, pin: int | tuple[int, ...] | None
) -> ModuleOp:
  """Real compiler access summaries: reporting an input phase does not imply an L2 read."""
  if reads:
    program = make_waiting_mfe_program("reader")
  else:
    program = TileProgramDefOp("reader", tile_resources(), arg_types=[NestTask()], arg_names=["task"])
    program.body.block.add_ops([TileSignalOp("input_released", program.body.block.args[0]), TileReturnOp()])
  tasks = NestTaskRangeOp(0, participants)
  buf = NestAllocOp("input", "in", L2_WAIT_DIMS, "bf16") if reads else None
  args = [buf.result] if buf is not None else []
  dispatches = [
    NestDispatchOp(
      "reader",
      tasks.result,
      [],
      args,
      [],
      f"grid{i}",
      f"input{i}",
      "",
      l1_mode=0,
      bindings=args,
      context_id=pin[i] if isinstance(pin, tuple) else pin,
      signal_policy={"input_released": "all_tasks"},
    )
    for i in range(grids)
  ]
  release = [NestReleaseOp(buf.result, depends_on=[d.input_released for d in dispatches])] if buf else []
  context = NestContextOp(
    "c035",
    context_resources(
      participants * grids, L2_WAIT_BYTES if reads else 0, requested_contexts_per_tile=leases
    ),
    [
      *([buf] if buf else []),
      tasks,
      *dispatches,
      *release,
      NestAwaitOp([d.grid_done for d in dispatches]),
      NestReturnOp(),
    ],
    placement=(1 << participants) - 1,
  )
  return ModuleOp([program, context])


# Unit-only launch fixture (v6). The launch contract must name a REGISTERED program identity, so
# stub-backed fixtures register explicit placeholder images: small deterministic bytes whose
# SHA-256 stands in for the package hash. Nothing here is a sealed package, an installed program
# or an executed kernel -- the stub Tile runs no text.
LAUNCH_STORAGE = ResidencyStorage(capacity_bytes=8192, slot_bytes=2048, slot_count=4)


def _launch_image(role: ExecTileRoleBinding) -> ProgramImage:
  """One explicit unit image for a compiled role: placeholder bytes, never kernel text."""
  program = role.tile_program
  assert program.program_id > 0, "a compiled role carries a positive program id"
  text = hashlib.sha256(f"w1-unit-launch:{program.name}".encode()).digest()
  return ProgramImage(
    program_id=program.program_id,
    version=program.version,
    package_hash=hashlib.sha256(b"w1-unit-package:" + text).digest(),
    program_epoch=0,
    text=text,
  )


def register_launches(group: TileGroup, task: ExecTileGroupTask) -> dict[int, ProgramIdentity]:
  """Register the explicit unit launch of every role of ``task`` (v6 launch binding).

  Each role is bound under ``(task.binding_id, role_id)`` to a registered placeholder image and
  its compiled launch table. A dispatch with no registered launch is a configuration fault that
  compensates after HOLD_READY; no fixture reaches FINAL without ACK(TASK_BIND, ACCEPTED).
  """
  try:
    group.program_table.configure_storage(LAUNCH_STORAGE)
  except ResidencyError as exc:
    if exc.code != "STORAGE_LOCKED":
      raise
  images: dict[int, tuple[ProgramImage, int]] = {}  # compiled program id -> (image, slot)
  identities: dict[int, ProgramIdentity] = {}
  for role_id, role in sorted(task.role_bindings.items()):
    program_id = role.tile_program.program_id
    if program_id not in images:
      images[program_id] = (_launch_image(role), len(images))
    image, slot = images[program_id]
    assert slot < LAUNCH_STORAGE.slot_count, "unit launch fixture ran out of program slots"
    identity = group.program_table.register_image(image, slot=slot)
    group.admission.register_launch(
      task.binding_id, role_id=role_id, identity=identity, descriptors=tuple(launch_descriptors(role))
    )
    identities[role_id] = identity
  return identities


@dataclass
class Run:
  group: TileGroup
  cycle: int = 0
  # role_id -> registered unit identity of the launch contract (empty for ``launch=False``)
  launch: dict[int, ProgramIdentity] = field(default_factory=dict)

  def tick(self) -> bool:
    done = self.group.step(self.cycle)
    self.cycle += 1
    assert self.group.credit_invariants_hold()
    return done

  def until(self, condition: Callable[[], bool], limit: int = 4000) -> None:
    for _ in range(limit):
      if condition():
        return
      self.tick()
    raise AssertionError(
      f"C035 stalled at cycle {self.cycle}; reset={self.group.reset_domain.state.name}, "
      f"tickets={[(t.txn_id, t.state.name) for t in self.group.admission.tickets.values()]}, "
      f"wait={[r.wait_reasons for r in self.group._grid_routes.values()]}"
    )

  @property
  def pins(self) -> int:
    return self.group.l2_sram.snapshot()["pin_count"]

  @property
  def leases(self) -> int:
    return sum(map(len, self.group._task_leases.values()))

  def finish(self, *, fault: bool = False) -> None:
    self.until(lambda: self.group.sequencer.done and (not fault or self.group.reset_domain.is_done))
    assert self.group.sequencer.faulted is fault
    assert not self.group.admission.tickets and not self.group._grid_routes
    assert self.leases == self.pins == 0 and self.group.unclosed_l2_objects() == []
    assert self.group.event_table.reserved == 0 and self.group.transfer_manager.inflight_count == 0


def start(
  *,
  participants: int = 1,
  grids: int = 1,
  leases: int = 1,
  reads: bool = True,
  pin: int | tuple[int, ...] | None = None,
  ports: Mapping[int, TilePort] | None = None,
  module: ModuleOp | None = None,
  launch: bool = True,
) -> Run:
  """Build one Group on the real compiler/loader path.

  ``module`` replaces the default reader Grid. ``launch=False`` deliberately leaves every role
  without a registered launch: the negative fixture for the fail-closed proof, never a shortcut.
  """
  hw = HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10)
  sim = SimConfig(fidelity="runtime", context_count=2)
  group = TileGroup(hw, fidelity=sim.fidelity, context_count=sim.context_count, boundary_ports=ports)
  source = reader_module(participants, grids, leases, reads, pin) if module is None else module
  artifact = prepare_group_source(group, source, sim=sim)
  assert isinstance(artifact.entry, ExecTileGroupTask)
  identities = register_launches(group, artifact.entry) if launch else {}
  group.load_task(artifact.entry)
  return Run(group, launch=identities)


class ObservedNative(RtlTileBackend):
  """Observe submitted packets and receipts returned by bp_collect; never synthesize a response."""

  def __init__(self, tile_id: int, **kwargs) -> None:
    super().__init__(tile_id, **kwargs)
    self.sent: list[BoundaryMessage] = []
    self.received: list[BoundaryMessage] = []
    # Group-side happens-before order of both directions: ("sent", G2T) when the Group enqueues a
    # frame, ("recv", T2G) when the Group pops a receipt.
    self.timeline: list[tuple[str, BoundaryMessage]] = []

  def send(self, msg: BoundaryMessage) -> bytes:
    blob = super().send(msg)
    # The observation log must not silently lose the opaque payload (C040e): the recorded
    # message is the exact logical message that was sent, payload included.
    sent = BoundaryMessage.from_wire(blob, payload=msg.payload)
    self.sent.append(sent)
    self.timeline.append(("sent", sent))
    return blob

  def pop_inbound(self) -> BoundaryMessage | None:
    msg = super().pop_inbound()
    if msg is not None:
      self.received.append(msg)
      self.timeline.append(("recv", msg))
    return msg

  def messages(self, name: str, *, sent: bool = False) -> list[BoundaryMessage]:
    return [m for m in (self.sent if sent else self.received) if m.message_type == name]

  def summary(self) -> dict:
    # TASK_BIND carries its package digest as bytes; the JSON evidence names digests in hex.
    def fields(message: BoundaryMessage) -> dict:
      return {
        key: value.hex() if isinstance(value, (bytes, bytearray)) else value
        for key, value in message.fields.items()
      }

    return {
      "evidence_tier": "stub",
      "abi_hash": self.abi.abi_info(),
      "tile_id": self.tile_id,
      "ready_seed": self._ready_seed,
      "fixture_flags": self._stub_flags,
      "submitted": [[m.message_type, fields(m)] for m in self.sent],
      "received": [[m.message_type, fields(m)] for m in self.received],
      "posedge_count": int(self.abi.status().posedge_count),
    }


def launch_frames(port: ObservedNative, txn_id: int) -> dict[str, list[BoundaryMessage]]:
  """The launch-binding frames one link carried for ``txn_id`` (DESC, TASK_BIND, its ACKs, FINAL)."""

  def mine(message: BoundaryMessage) -> bool:
    return message.fields.get("txn_id") == txn_id

  return {
    "descs": [m for m in port.messages("TASK_BIND_DESC", sent=True) if mine(m)],
    "bind": [m for m in port.messages("TASK_BIND", sent=True) if mine(m)],
    "acks": [
      m for m in port.messages("ACK") if mine(m) and m.fields["ack_for_message_type"] == "TASK_BIND"
    ],
    "final": [m for m in port.messages("TASK_COMMIT_FINAL", sent=True) if mine(m)],
  }


def assert_bound_before_final(port: ObservedNative, txn_id: int, *, descs: int) -> dict:
  """FAIL unless the link shows DESC* -> TASK_BIND -> ACK(ACCEPTED) -> FINAL for ``txn_id``.

  The order is the Group-side happens-before order of ``ObservedNative.timeline``: a FINAL merely
  enqueued after a BIND does not prove the Tile accepted the launch first.
  """
  frames = launch_frames(port, txn_id)
  (bind,) = frames["bind"]
  (final,) = frames["final"]
  assert len(frames["descs"]) == bind.fields["desc_count"] == descs
  (ack,) = [m for m in frames["acks"] if m.fields["outcome"] == "ACCEPTED"]

  def at(message: BoundaryMessage) -> int:
    return next(i for i, entry in enumerate(port.timeline) if entry[1] is message)

  assert [at(m) for m in (*frames["descs"], bind)] == sorted(at(m) for m in (*frames["descs"], bind))
  assert at(ack) > at(bind) and at(final) > at(ack)
  return frames


def native_cases(module: str, out: Path) -> dict:
  """Use the locked libc for the C025 .so and the same read-only conda interpreter as the validator."""
  subprocess.run(["bash", str(BUILD_SCRIPT)], check=True, stdout=subprocess.PIPE)
  prefix = Path(sys.prefix).resolve()
  subprocess.run(
    [
      "docker",
      "run",
      "--rm",
      "--network=none",
      "--user",
      f"{os.getuid()}:{os.getgid()}",
      "-e",
      "HOME=/tmp",
      "-e",
      "PYTHONDONTWRITEBYTECODE=1",
      "-v",
      f"{REPO}:/repo:ro",
      "-v",
      f"{prefix}:{prefix}:ro",
      "-v",
      f"{out}:/out",
      "-w",
      "/repo",
      IMAGE,
      str(prefix / "bin/python"),
      "-m",
      f"pipeline_validator.tests.{module}",
      "/out",
    ],
    check=True,
    timeout=180,
  )
  return json.loads((out / "c035.json").read_text())
