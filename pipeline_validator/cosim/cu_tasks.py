"""Reconcile the CU oneTile schedule with real W1 reservations and terminal messages."""

from __future__ import annotations

from itertools import pairwise
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail

from ..execution_ir import GlobalBinding
from ..package import PackageError
from ..package.cu_frame import cu_dma_bindings
from ..package.cu_operand import operand_stream
from ..package.cu_policy_contract import QUAD_TARGET
from .abi import VmeTaskResult
from .admission import AdmissionTicket
from .cu_abi import CuSetupIdentity
from .cu_schedule import global_name
from .native_vme_dual import collect_dispatches
from .run import CosimInputError
from .tile_port import TaskKey

if TYPE_CHECKING:
  from .cu_execution import CuProgram


def _scheduled_chains(policy: dict, target: dict, contexts: set[int]) -> int:
  """Directed experiments only: require the particular phase or pipeline being tested."""
  phases = [a["instances"] for a in policy["actions"] if a["kind"] == "phase"]
  if not operand_stream(policy):
    demand = target["capabilities"]["task_limit"]
    if policy["task_pairs"] != demand or demand not in phases:
      raise CosimInputError("CU schedule does not exercise its sealed per-Task phase demand")
    if target["name"] == QUAD_TARGET:
      slots = [a["logical_slot"] for a in policy["actions"] if a["kind"] == "chain"]
      if phases != [demand] or sorted(slots) != list(range(demand)):
        raise CosimInputError("quad requires one independent chain per granted slot")
    return demand

  chains = [a for a in policy["actions"] if a["kind"] == "chain"]
  groups = {(o["chain"], o["operand_group"]) for o in policy["operations"] if o["step"] == "mac"}
  if (
    target["name"] != "cu_c2_n3"
    or contexts != {0}
    or policy["task_pairs"] != 1
    or phases != [1]
    or [(a["logical_slot"], a["bank"]) for a in chains] != [(0, 0), (0, 1), (0, 0)]
    or groups != {(0, 0), (1, 1), (2, 0)}
  ):
    raise CosimInputError("expected one N3 slot with three alternating AM and operand groups")
  return len(chains)


def _binding_views(
  program: CuProgram, *, pinned: bool
) -> tuple[dict[str, int], dict[int, dict[str, GlobalBinding]]]:
  """Reconcile each relocated DMA endpoint with the selected slot's sealed local name."""
  try:
    transfers = cu_dma_bindings(program.entry)
  except PackageError as exc:
    raise CosimInputError(str(exc)) from exc
  bindings = program.bindings
  scheduled = program.scheduled_bindings is not None
  reads: dict[str, int] = {}
  writes: dict[int, dict[str, GlobalBinding]] = {}
  seen: set[str] = set()
  for _, _, role in collect_dispatches(program.entry):
    ctx = role.context_id
    if ctx is None:
      if pinned or scheduled:
        raise CosimInputError("missing CU Context pin")
      # A single unpinned control has no relocation and no per-Context output label.
      ctx = 0
    if ctx in writes:
      raise CosimInputError("duplicate CU Context pin")
    writes[ctx] = {}
    image = program.release.packages[program.slot_for(role)]
    policy = image.view["binding_manifest"]["kernels"][0]["setup_policy"]
    for actual, spec in zip(role.actuals, policy["bindings"], strict=True):
      local, size, access = spec["name"], spec["byte_length"], spec["access"]
      name = global_name(ctx, local) if scheduled else local
      binding = bindings.get(name)
      if (
        name in seen
        or transfers.pop(actual, None) != (name, size, access)
        or binding is None
        or binding.name != name
        or binding.permissions != access
        or binding.size_bytes != size
      ):
        raise CosimInputError(f"launch binding differs from sealed view: {name}")
      seen.add(name)
      if access == "r":
        reads[name] = size
      else:
        label = f"ctx{ctx}_{local}" if scheduled else local
        writes[ctx][label] = binding
  if transfers or bindings.keys() != seen:
    raise CosimInputError("CU launch bindings do not match scheduled roles")
  ordered = sorted(bindings.values(), key=lambda b: b.base_iova)
  if any(a.base_iova + a.size_bytes > b.base_iova for a, b in pairwise(ordered)):
    raise CosimInputError("overlapping CU global bindings")
  return reads, writes


def output_bindings(program: CuProgram) -> dict[int, dict[str, GlobalBinding]]:
  """File label to actual writable binding, grouped in pinned dispatch order."""
  return _binding_views(program, pinned=True)[1]


def validate_inputs(program: CuProgram, inputs: dict[str, bytes]) -> None:
  """No missing bytes, mutable buffers, output initialization or extra role permissions."""
  reads, _ = _binding_views(program, pinned=False)
  if inputs.keys() != reads.keys():
    raise CosimInputError("inputs must cover exactly the read-only CU bindings")
  for name, data in inputs.items():
    if type(data) is not bytes or len(data) != reads[name]:
      raise CosimInputError(f"expected {reads[name]} immutable input bytes for {name}")


def binding_inputs(program: CuProgram, cases: dict[int, Any], kernel: dict) -> dict[str, bytes]:
  """Only seed inputs whose complete extents and permissions match the sealed capabilities."""
  policy = kernel["setup_policy"]
  inputs = {}
  for ctx, case in cases.items():
    for access, data in (("r", case.inputs), ("w", case.outputs)):
      sizes = {v["name"]: v["byte_length"] for v in policy["bindings"] if v["access"] == access}
      if {k: len(v) for k, v in data.items()} != sizes:
        raise CosimInputError(f"ctx{ctx}: oracle globals differ from sealed views")
      for key, size in sizes.items():
        name = global_name(ctx, key) if program.scheduled_bindings is not None else key
        binding = program.bindings[name]
        if binding.permissions != access or binding.size_bytes != size:
          raise CosimInputError(f"ctx{ctx}: incompatible launch binding {key}")
        if access == "r":
          inputs[name] = data[key]
  return inputs


def check_chain_reference(case: Any, chains: int) -> None:
  work = case.chain_pairs
  if case.blocks != chains or len(work) != chains or min(work) <= 0 or sum(work) != case.pairs:
    raise CosimInputError("oracle work differs from the scheduled logical chains")
  if len(case.chain_vme_flags) != chains or len(case.chain_rvv_flags) != chains:
    raise CosimInputError("missing per-chain oracle flags")
  flags = set(zip(case.chain_vme_flags, case.chain_rvv_flags, strict=True))
  if len(flags) != chains:
    raise CosimInputError("oracle flags cannot distinguish the logical chains")


def task_inputs(program: CuProgram, cases: dict[int, Any], kernel: dict) -> dict[str, bytes]:
  """No expected output is seeded. Names come from the authenticated policy, not the plan."""
  policy = kernel["setup_policy"]
  inputs = binding_inputs(program, cases, kernel)
  if program.scheduled_bindings is not None:
    chains = _scheduled_chains(policy, program.target, set(cases))
    for case in cases.values():
      check_chain_reference(case, chains)
    if len(cases) == 2:
      a, b = cases.values()
      if (
        a.inputs == b.inputs
        or a.outputs == b.outputs
        or (a.vme_flags, a.rvv_flags) == (b.vme_flags, b.rvv_flags)
      ):
        raise CosimInputError("non-discriminating dual Task oracle")
      if program.target["name"] == QUAD_TARGET:
        # The two Tasks share PCs and the same TN schedule. Each block must still
        # discriminate a crossed response, even between equal logical slots.
        count = chains * len(cases)
        for left, right in ((a.inputs, b.inputs), (a.outputs, b.outputs)):
          for name, block in left.items():
            span = len(block) // chains
            distinct = {
              memoryview(data)[off : off + span]
              for data in (block, right[name])
              for off in range(0, len(data), span)
            }
            if len(distinct) != count:
              raise CosimInputError(f"aliased quad {name} block")
        deltas = {
          flag
          for case in cases.values()
          for flag in zip(case.chain_vme_flags, case.chain_rvv_flags, strict=True)
        }
        if len(deltas) != count:
          raise CosimInputError("quad flags cannot discriminate all owners and chains")
  return inputs


def check_reservation(
  live: dict | None, owner: dict, setup: CuSetupIdentity, target: dict, pairs: int, txn_id: int
) -> None:
  if live is None:
    fail("accepted Task without a W1 capacity reservation")
  caps = target["capabilities"]
  am = caps["am_banks_and_bytes_per_instance"]
  events = caps["action_and_event_budgets"]
  banks = am["banks"] * pairs
  holders = live["holders"]
  matching = [h for h in holders if h["owner"] == owner]
  if (
    len(matching) != 1
    or matching[0]["txn_id"] != txn_id
    or matching[0]["program_id"] != setup.program_id
    or matching[0]["version"] != setup.program_version
    or matching[0]["package_hash"] != setup.package_hash.hex()
    or matching[0]["program_epoch"] != setup.program_epoch
    or matching[0]["pairs"] != pairs
    or matching[0]["am_payload_bytes"] != banks * am["payload_bytes_per_bank"]
    or matching[0]["terminal_records"] != banks + sum(events["moves_per_context"].values()) + 2
    or live["target_sha256"] != target["capabilities_sha256"]
    or live["pair_capacity"] != caps["physical_instance_count"]
    or live["task_limit"] != caps["task_limit"]
    or live["terminal_capacity"] != events["terminal_capacity"]
    or live["used_pairs"] != sum(h["pairs"] for h in holders)
    or live["used_terminals"] != sum(h["terminal_records"] for h in holders)
    or live["used_pairs"] > live["pair_capacity"]
    or live["used_terminals"] > live["terminal_capacity"]
  ):
    fail("W1 capacity charge differs from admitted owner or sealed policy")


def private_storage(ticket: AdmissionTicket, used: set[str]) -> list[dict]:
  """binding_id is local to one Task. Compare real pinned L2 backing identities instead."""
  storage = []
  for desc in ticket.bind_descs or ():
    handle = ticket.memory_bindings[desc["binding_id"]]
    if (
      not handle.backing_id
      or handle.backing_id in used
      or handle.generation != desc["binding_generation"]
      or handle.size_bytes != desc["binding_bytes"]
    ):
      fail("aliased or stale private CU storage")
    used.add(handle.backing_id)
    storage.append(
      {
        "binding_id": desc["binding_id"],
        "ctx_slot": ticket.ctx_slot,
        "ctx_generation": ticket.ctx_generation,
        "allocation_id": handle.allocation_id,
        "backing_id": handle.backing_id,
        "generation": handle.generation,
      }
    )
  if not storage or len(storage) != len(ticket.route.binding.actuals):
    fail("missing private CU storage")
  return storage


def check_task_events(events: list[dict], admissions: dict[tuple[int, int], dict]) -> None:
  """Require the actual T2G phase and retirement frames, not a host-synthesized DONE."""
  owners = {TaskKey(**record["owner"]["task_key"]): slot for slot, record in admissions.items()}
  if len(owners) != len(admissions):
    fail("Task key reused across Contexts")
  order = ("input_released", "output_ready", "RETIRE_READY", "TASK_COMPLETION")
  positions = dict.fromkeys(owners, 0)
  previous = 0
  for event in events:
    fields = event["fields"]
    cycle = event["cycle"]
    if type(cycle) is not int or cycle < previous:
      fail("out-of-order firmware cycle")
    previous = cycle
    key = TaskKey(**{field: fields[field] for field in TaskKey.__dataclass_fields__})
    name = event["type"]
    if name == "PHASE_SIGNAL":
      name = fields["direction"]
    if key not in positions or name not in order or order.index(name) < positions[key]:
      fail("duplicate or unowned Task event")
    if name != order[positions[key]] or (event["type"] == "PHASE_SIGNAL") != (positions[key] < 2):
      fail("out-of-order Task event")
    if name == "RETIRE_READY" and owners[key] != (fields["ctx_slot"], fields["ctx_generation"]):
      fail("RETIRE_READY from wrong Context")
    if name == "TASK_COMPLETION" and (
      fields["status"] != "DONE"
      or type(fields.get("first_fault_ref")) is not int
      or fields["first_fault_ref"] != 0
    ):
      fail("unsuccessful Task completion")
    positions[key] += 1
  if any(position != len(order) for position in positions.values()):
    fail("incomplete firmware phase or retirement transcript")


def task_flags(
  results: list[VmeTaskResult],
  admissions: dict[tuple[int, int], dict],
  setup: CuSetupIdentity | dict[int, CuSetupIdentity] | dict[tuple[int, int], CuSetupIdentity],
) -> list[dict]:
  """Use the entire identity; Context, PC, op_seq or arrival order alone is not an owner."""
  flags = []
  remaining = set(admissions)
  for result in results:
    owner = (result.ctx_slot, result.ctx_generation)
    if result.task_key is None or not result.flags_valid or not result.vme_valid:
      raise CaptureError("INCOMPLETE", "missing terminal snapshot")
    if isinstance(setup, dict):
      lookup: dict[Any, CuSetupIdentity] = setup
      expected = lookup.get(owner) if owner in lookup else lookup.get(result.ctx_slot)
    else:
      expected = setup
    if (
      owner not in remaining
      or result.task_key.to_wire_fields() != admissions[owner]["owner"]["task_key"]
      or expected is None
      or result.program_id != expected.program_id
      or result.program_version != expected.program_version
      or result.package_hash != expected.package_hash
      or result.program_epoch != expected.program_epoch
      or result.slot_address != expected.slot_address
    ):
      fail("terminal ownership or multiplicity mismatch")
    remaining.remove(owner)
    flags.append(
      {
        "ctx_slot": result.ctx_slot,
        "ctx_generation": result.ctx_generation,
        "vme": result.vme_flags,
        "rvv": result.rvv_flags,
      }
    )
  if remaining:
    raise CaptureError("INCOMPLETE", "missing terminal snapshot")
  return flags
