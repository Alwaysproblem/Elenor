"""C040a control-owner RTL vs the C035 production-Group reference.

The unit top supplies explicit engine-side facts, not Core execution. Payloads
are scaled to 128 B; real compiler/Loader, L2 pins, R leases, Arena/Frame and
wire receipts still own every admission and retirement transition.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

from xdsl.dialects.builtin import ModuleOp

from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.dialects.elenor import (
  NestAllocOp,
  NestAwaitOp,
  NestBuffer,
  NestContextOp,
  NestDispatchOp,
  NestL2View,
  NestReleaseOp,
  NestReturnOp,
  NestTask,
  NestTaskRangeOp,
  TileAllocOp,
  TileAwaitOp,
  TileLoadOp,
  TileProgramDefOp,
  TileReturnOp,
  TileSignalOp,
  TileSubviewOp,
)
from pipeline_validator.execution_ir import ExecTileGroupTask
from pipeline_validator.runtime.fault_ring import FaultCode
from pipeline_validator.tests.test_runtime import context_resources, prepare_group_source, tile_resources
from pipeline_validator.tests.test_w1_admission import python_outcome
from pipeline_validator.tests.w1_lifecycle import (
  ObservedNative,
  Run,
  assert_bound_before_final,
  register_launches,
)
from pipeline_validator.tile_group import TileGroup

TIER = "unit_ctrl_endpoint_rtl"
REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
sys.path.insert(0, str(H / "scripts/lib"))
import gen_memory_params as memory_params  # noqa: E402


class ControlPort(ObservedNative):
  """Transport observation plus one explicit outbound malformed-HOLD negative."""

  def __init__(self, library: Path, *, corrupt_hold: bool = False) -> None:
    # The control-endpoint unit has no Tile top and no Tile-side issue gate: the real endpoint
    # forwards GATE_NOTIFY to a Tile top that does not exist here, and the unit harness reports
    # any forwarded frame as a fatal escape. Declare the seam so the Group never targets it.
    super().__init__(
      0,
      library=library,
      is_unit_stub=False,
      ready_seed=0,
      channel_capacities={"CTRL": 2},
      gate_notify_consumer=False,
    )
    self.corrupt_hold = corrupt_hold

  def send(self, msg: BoundaryMessage) -> bytes:
    if self.corrupt_hold and msg.message_type == "TASK_COMMIT":
      # Keep full wire shape and bank divisibility; the real C029 ledger must
      # reject per-bank lengths which are not a stripe multiple. No ACK is forged.
      stripe = int(msg.fields["l1_stripe_bytes"])
      assert stripe > 1
      banks = int(memory_params.parameters()["BANK_COUNT"])
      msg = replace(msg, fields={**msg.fields, "l1_reserved_bytes": banks * (stripe - 1)})
      self.corrupt_hold = False
    return super().send(msg)

  def summary(self) -> dict:
    result = super().summary()
    assert self.backend_kind == "rtl" and self._stub_flags == 0
    for channel in ("CTRL", "EVENT"):
      observed = [m.message_seq for m in self.received if m.channel == channel]
      assert observed == list(range(len(observed))), (channel, observed)
    result["evidence_tier"] = TIER
    result["backend_kind"] = self.backend_kind
    return result


def source(grids: int, leases: int, pin: int | None) -> ModuleOp:
  """The C035 reader control sequence with a small, real pinned input range."""
  dims = [1, 8, 8]
  program = TileProgramDefOp(
    "reader",
    tile_resources(2048),
    arg_types=[NestTask(), NestBuffer.of(dims, "bf16")],
    arg_names=["task", "input"],
  )
  task, buf = program.body.block.args
  view = TileSubviewOp(buf, None, None, [0, 0, 0], dims, [1, 1, 1], NestL2View.of(dims, "bf16"))
  local = TileAllocOp(dims[1:], "bf16")
  load = TileLoadOp(view.result, local.result, "loaded")
  program.body.block.add_ops(
    [view, local, load, TileAwaitOp([load.result]), TileSignalOp("input_released", task), TileReturnOp()]
  )
  input_buffer = NestAllocOp("input", "in", dims, "bf16")
  tasks = NestTaskRangeOp(0, 1)
  dispatches = [
    NestDispatchOp(
      "reader",
      tasks.result,
      [],
      [input_buffer.result],
      [],
      f"grid{i}",
      f"input{i}",
      "",
      l1_mode=0,
      bindings=[input_buffer.result],
      context_id=pin,
      signal_policy={"input_released": "all_tasks"},
    )
    for i in range(grids)
  ]
  context = NestContextOp(
    "c035",
    context_resources(grids, 128, requested_contexts_per_tile=leases),
    [
      input_buffer,
      tasks,
      *dispatches,
      NestReleaseOp(input_buffer.result, depends_on=[d.input_released for d in dispatches]),
      NestAwaitOp([d.grid_done for d in dispatches]),
      NestReturnOp(),
    ],
    placement=1,
  )
  return ModuleOp([program, context])


def start(
  contexts: int, port: ControlPort | None, *, grids: int = 1, leases: int = 1, pin: int | None = None
) -> Run:
  hw = HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10)
  sim = SimConfig(fidelity="runtime", context_count=contexts)
  group = TileGroup(
    hw, fidelity=sim.fidelity, context_count=contexts, boundary_ports=None if port is None else {0: port}
  )
  artifact = prepare_group_source(group, source(grids, leases, pin), sim=sim)
  assert isinstance(artifact.entry, ExecTileGroupTask)
  identities = register_launches(group, artifact.entry)
  group.load_task(artifact.entry)
  if port is not None:
    assert group.backend_kind == "rtl" and 0 not in group.python_tiles_by_id
  return Run(group, launch=identities)


def outcome(run: Run, port: ControlPort) -> dict:
  finals = {m.fields["txn_id"]: m.fields for m in port.messages("TASK_COMMIT_FINAL", sent=True)}
  accepted = {
    (port.tile_id, finals[m.fields["txn_id"]]["dispatch_ordinal"], finals[m.fields["txn_id"]]["task_id"])
    for m in port.messages("ACK")
    if m.fields["ack_for_message_type"] == "TASK_COMMIT_FINAL" and m.fields["outcome"] == "ACCEPTED"
  }
  return {
    "accepted": sorted(accepted),
    "faulted": run.group.sequencer.faulted,
    "unclosed": run.group.unclosed_l2_objects(),
  }


def admission_case(library: Path, contexts: int, mode: str) -> dict:
  p = ControlPort(library, corrupt_hold=mode == "failed_hold")
  try:
    r = start(contexts, p)
    g = r.group
    r.until(lambda: bool(p.messages("TASK_COMMIT", sent=True)))
    (ticket,) = g.admission.tickets.values()
    assert r.leases == r.pins == 1 and not ticket.accepted
    hold = p.messages("TASK_COMMIT", sent=True)[0]
    assert p.g2t_accepted_seq("CTRL") < hold.message_seq
    event = g.event_table.get(ticket.route.event_id)
    assert event is not None and event.participant_refs == 1
    if mode == "before":
      p.set_t2g_ready("CTRL", False)
      r.until(lambda: bool(p.messages("RESOURCE_UPDATE")))
      assert p.messages("RESOURCE_UPDATE")[0].fields["arena_alloc_gen"] == 0
      assert ticket.arena_alloc_gen is None and not ticket.accepted
      g.trigger_fault(FaultCode.ADDRESS_FAULT, cycle=r.cycle)
      for _ in range(8):
        r.tick()
      assert not p.messages("TASK_COMMIT_FINAL", sent=True)
      assert r.leases == r.pins == 0 and event.participant_refs == 0
      assert ticket in g.admission.tickets.values(), "control ownership outlives the parent unwind"
      p.set_t2g_ready("CTRL", True)
      r.finish(fault=True)
      assert not p.messages("TASK_COMPLETION") and not p.messages("CANCEL_TASK", sent=True)
      assert [
        m.fields["outcome"]
        for m in p.messages("ACK")
        if m.fields["ack_for_message_type"] == "TICKET_ROLLBACK"
      ] == ["COMPENSATED"]
    elif mode == "after":
      r.until(lambda: bool(p.messages("TASK_COMMIT_FINAL", sent=True)))
      p.set_t2g_ready("CTRL", False)
      g.trigger_fault(FaultCode.ADDRESS_FAULT, cycle=r.cycle)
      for _ in range(8):
        r.tick()
      assert r.leases == r.pins == 1 and ticket in g.admission.tickets.values()
      p.set_t2g_ready("CTRL", True)
      r.finish(fault=True)
      assert not p.messages("TICKET_ROLLBACK", sent=True)
      assert len(p.messages("CANCEL_TASK", sent=True)) == 1
      assert [m.fields["status"] for m in p.messages("TASK_COMPLETION")] == ["RESET"]
    elif mode == "failed_hold":
      r.finish(fault=True)
      assert not p.messages("TASK_COMMIT_FINAL", sent=True) and not p.messages("TASK_COMPLETION")
      assert [(m.fields["ack_for_message_type"], m.fields["outcome"]) for m in p.messages("ACK")] == [
        ("TASK_PLAN", "ACCEPTED"),
        ("TASK_COMMIT", "FAULT"),
        ("TICKET_ROLLBACK", "COMPENSATED"),
      ]
    else:
      r.until(lambda: bool(p.messages("RETIRE", sent=True)))
      (retire,) = p.messages("RETIRE", sent=True)
      reports = p.messages("RESOURCE_UPDATE")
      assert reports[0].fields["arena_alloc_gen"] == 0
      assert retire.fields["arena_alloc_gen"] == reports[-1].fields["arena_alloc_gen"] > 0
      p.set_t2g_ready("CTRL", False)
      r.until(lambda: int(p.abi.status().staged_pending) > 0)
      for _ in range(8):
        r.tick()
      assert not p.messages("TASK_COMPLETION") and r.leases == 1 and event.participant_refs == 1
      p.set_t2g_ready("CTRL", True)
      r.finish()
      assert [m.fields["status"] for m in p.messages("TASK_COMPLETION")] == ["DONE"]
    assert event.participant_refs == 0
    for final in p.messages("TASK_COMMIT_FINAL", sent=True):
      assert_bound_before_final(p, int(final.fields["txn_id"]), descs=1)
    result = outcome(r, p)
    reference = python_outcome("before" if mode == "failed_hold" else None if mode == "normal" else mode)
    assert result == reference, (mode, result, reference)
    assert p.abi.status().fatal_code == 0 and p.credit_invariant_holds()
    return {"outcome": result, "reference": reference, "wire": p.summary()}
  finally:
    p.close()


def concurrency_case(library: Path, contexts: int, grids: int, leases: int) -> dict:
  pin = contexts - 1 if leases == 1 else None
  p = ControlPort(library)
  try:
    r = start(contexts, p, grids=grids, leases=leases, pin=pin)
    r.until(lambda: bool(p.messages("TASK_COMMIT", sent=True)))
    p.set_t2g_ready("CTRL", False)
    for _ in range(30):
      r.tick()
    peak = r.leases
    p.set_t2g_ready("CTRL", True)
    residual = False
    for _ in range(4000):
      r.tick()
      peak = max(peak, r.leases)
      if len(p.messages("TASK_COMPLETION")) == 1 and r.group._grid_routes:
        residual = True
        assert not r.group.sequencer.done and r.group._l2_arenas
      if r.group.sequencer.done:
        break
    r.finish()
    assert peak == leases and residual
    finals = p.messages("TASK_COMMIT_FINAL", sent=True)
    assert len(finals) == len(p.messages("TASK_COMPLETION")) == grids
    if pin is not None:
      assert all(m.fields["ctx_slot"] == pin for m in finals)
    for final in finals:
      assert_bound_before_final(p, int(final.fields["txn_id"]), descs=1)
    reference = start(contexts, None, grids=grids, leases=leases, pin=pin)
    accepted: set[tuple[int, int, int]] = set()
    for _ in range(4000):
      reference.tick()
      for route in reference.group._grid_routes.values():
        accepted.update(
          (tid, route.expected[tid].grid.dispatch_ordinal, route.expected[tid].task_id)
          for tid in route.admissions
        )
      if reference.group.sequencer.done:
        break
    reference.finish()
    baseline = {"accepted": sorted(accepted), "faulted": False, "unclosed": []}
    actual = outcome(r, p)
    assert actual == baseline, (actual, baseline)
    return {"outcome": actual, "reference": baseline, "max_reserved_r": peak, "wire": p.summary()}
  finally:
    p.close()


def reject_stub_flags(library: Path) -> None:
  lib = ctypes.CDLL(str(library))
  lib.bp_begin.argtypes = [ctypes.POINTER(abi.CnBeginCfg)]
  lib.bp_begin.restype = ctypes.c_void_p
  lib.bp_destroy.argtypes = [ctypes.c_void_p]
  cfg = abi.CnBeginCfg()
  cfg.abi_version = abi.CN_ABI_VERSION
  cfg.tile_count = 1
  cfg.inject_fatal_at_tick = cfg.inject_abort_at_tick = -1
  cfg.stub_flags = abi.CN_STUB_FLAG_LIFECYCLE
  handle = lib.bp_begin(ctypes.byref(cfg))
  if handle:
    lib.bp_destroy(handle)
  assert handle is None, "real-owner unit library accepted a protocol-stub mode"


def main() -> None:
  library, contexts, output = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
  metadata = json.loads((library.parent / "build_meta.json").read_text())
  assert metadata["top"] == "cn_ctrl_endpoint_unit" and metadata["contexts"] == contexts
  assert metadata["library_sha256"] == hashlib.sha256(library.read_bytes()).hexdigest()
  reject_stub_flags(library)
  results = {
    mode: admission_case(library, contexts, mode) for mode in ("normal", "before", "after", "failed_hold")
  }
  results["r1"] = concurrency_case(library, contexts, 2, 1)
  if contexts == 2:
    results["r2"] = concurrency_case(library, contexts, 2, 2)
    results["reuse"] = concurrency_case(library, contexts, 3, 2)
  output.mkdir(parents=True, exist_ok=True)
  (output / "c040a.json").write_text(
    json.dumps(
      {"evidence_tier": TIER, "contexts": contexts, "build": metadata, "scenarios": results},
      indent=2,
      sort_keys=True,
    )
    + "\n"
  )
  print(f"C040A_GROUP_PASS contexts={contexts} scenarios={len(results)}")


if __name__ == "__main__":
  main()
