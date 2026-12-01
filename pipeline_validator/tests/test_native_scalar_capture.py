"""C041 accepted-owner join: CTRL acceptance and the EVENT Arena report are independent.

Regression for seed 41026 with ``start_cohort``: the FINAL ACCEPTED ACK can be sampled
before the same ticket's post-FINAL RESOURCE_UPDATE, so an observer that raises on the
first ``arena_alloc_gen is None`` tick aborts a legal capture. The join must keep the
true CTRL first/last acceptance cycles, count simultaneous ownership, and attach only a
nonzero report that belongs to that exact ticket; a missing report at window end, a
replacement ticket, or a reclaimed owner must fail rather than pass.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from pipeline_validator.cosim.native_scalar_capture import AcceptedOwners
from pipeline_validator.memory.allocator import MemoryInvariantError
from pipeline_validator.memory.byte_store import ByteStore


def _key(ordinal: int, task_id: int = 1) -> SimpleNamespace:
  return SimpleNamespace(
    dispatch_ordinal=ordinal,
    to_wire_fields=lambda: {
      "launch_generation": 0,
      "root_launch_generation": 0,
      "dispatch_ordinal": ordinal,
      "task_id": task_id,
      "context_handle": 0,
    },
  )


def _owner(ctx: int) -> SimpleNamespace:
  base = 0x100000 + 0x100000 * ctx
  return SimpleNamespace(
    ctx_slot=ctx,
    input=SimpleNamespace(binding="X", base_iova=base),
    output=SimpleNamespace(binding="Y", base_iova=base + 0x100000),
  )


def _ticket(
  *,
  ctx: int = 0,
  gen: int = 0,
  ordinal: int = 0,
  txn_id: int = 1,
  accepted: bool = True,
  bind_descs: tuple[dict[str, int], ...] | None = (),
  arena: int | None = None,
) -> SimpleNamespace:
  return SimpleNamespace(
    accepted=accepted,
    bind_descs=bind_descs,
    arena_alloc_gen=arena,
    ctx_slot=ctx,
    ctx_generation=gen,
    tile_id=0,
    txn_id=txn_id,
    key=_key(ordinal),
    memory_bindings={},
  )


def _group(tickets: list[SimpleNamespace]) -> Any:
  def gone(*_args: object) -> object:
    raise MemoryInvariantError("view gone")

  return SimpleNamespace(
    admission=SimpleNamespace(
      tickets={(t.tile_id, t.key.dispatch_ordinal, t.txn_id): t for t in tickets}
    ),
    l2_sram=SimpleNamespace(resolve_segments=gone, permissions=lambda _handle: "rw"),
  )


def _owners(dispatches: dict[int, Any]) -> AcceptedOwners:
  return AcceptedOwners(dispatches, ByteStore())

def test_ctrl_accept_then_arena_report_joins_and_keeps_acceptance_window() -> None:
  ticket = _ticket(arena=None)
  owners = _owners({0: _owner(0)})
  owners.sample(10, _group([ticket]))
  assert owners.records == {}
  assert set(owners.pending) == {(0, 0, 0)}
  assert owners.pending[(0, 0, 0)].first_seen_cycle == 10
  assert owners.max_simultaneous == 1

  ticket.arena_alloc_gen = 7
  owners.sample(12, _group([ticket]))
  record = owners.records[(0, 0, 0)]
  assert record.arena_alloc_gen == 7
  assert record.first_seen_cycle == 10
  assert record.last_seen_cycle == 12
  assert owners.pending == {}
  owners.finish()


def test_arena_report_before_ctrl_accept_joins_when_accepted() -> None:
  ticket = _ticket(accepted=False, arena=9)
  owners = _owners({0: _owner(0)})
  owners.sample(20, _group([ticket]))
  assert owners.records == {} and owners.pending == {}

  ticket.accepted = True
  owners.sample(21, _group([ticket]))
  record = owners.records[(0, 0, 0)]
  assert record.arena_alloc_gen == 9
  assert record.first_seen_cycle == record.last_seen_cycle == 21
  owners.finish()


def test_two_pending_accepts_keep_the_simultaneous_count() -> None:
  a = _ticket(ctx=0, ordinal=0, arena=None)
  b = _ticket(ctx=1, ordinal=1, arena=None)
  owners = _owners({0: _owner(0), 1: _owner(1)})
  owners.sample(30, _group([a, b]))
  assert owners.records == {}
  assert owners.max_simultaneous == 2

  a.arena_alloc_gen = 3
  b.arena_alloc_gen = 4
  owners.sample(32, _group([a, b]))
  assert {key: rec.arena_alloc_gen for key, rec in owners.records.items()} == {
    (0, 0, 0): 3,
    (0, 1, 0): 4,
  }
  assert all(rec.first_seen_cycle == 30 for rec in owners.records.values())
  owners.finish()


def test_accepted_without_bind_descs_is_still_a_hard_failure() -> None:
  ticket = _ticket(bind_descs=None, arena=5)
  owners = _owners({0: _owner(0)})
  with pytest.raises(MemoryInvariantError, match="missing binding metadata"):
    owners.sample(40, _group([ticket]))


def test_pending_without_a_report_never_fabricates_and_fails_at_window_end() -> None:
  ticket = _ticket(arena=None)
  owners = _owners({0: _owner(0)})
  owners.sample(50, _group([ticket]))
  assert owners.records == {}
  assert (0, 0, 0) in owners.pending
  with pytest.raises(MemoryInvariantError, match="window end"):
    owners.finish()


def test_pending_persists_when_no_sample_follows_the_report() -> None:
  ticket = _ticket(arena=None)
  owners = _owners({0: _owner(0)})
  owners.sample(60, _group([ticket]))
  ticket.arena_alloc_gen = 6  # the report is present, but no join sample happened
  with pytest.raises(MemoryInvariantError, match="window end"):
    owners.finish()


def test_zero_arena_is_provisional_and_never_attached() -> None:
  ticket = _ticket(arena=0)
  owners = _owners({0: _owner(0)})
  owners.sample(70, _group([ticket]))
  assert owners.records == {}
  assert (0, 0, 0) in owners.pending
  with pytest.raises(MemoryInvariantError, match="window end"):
    owners.finish()


def test_reclaimed_pending_owner_cannot_satisfy_the_join() -> None:
  ticket = _ticket(arena=None)
  owners = _owners({0: _owner(0)})
  owners.sample(80, _group([ticket]))
  with pytest.raises(MemoryInvariantError, match="reclaimed before its EVENT Arena report"):
    owners.sample(81, _group([]))


def test_replacement_ticket_for_same_key_cannot_satisfy_the_join() -> None:
  first = _ticket(arena=None, txn_id=1)
  owners = _owners({0: _owner(0)})
  owners.sample(90, _group([first]))

  replacement = _ticket(arena=8, txn_id=2)
  with pytest.raises(MemoryInvariantError, match="conflicting accepted owner at the Arena report join"):
    owners.sample(91, _group([replacement]))


def test_recorded_arena_cannot_change_after_the_join() -> None:
  ticket = _ticket(arena=8)
  owners = _owners({0: _owner(0)})
  owners.sample(100, _group([ticket]))
  ticket.arena_alloc_gen = 9
  with pytest.raises(MemoryInvariantError, match="conflicting accepted owner"):
    owners.sample(101, _group([ticket]))


def test_pending_descriptor_identity_is_latched() -> None:
  desc = {
    "binding_id": 1,
    "binding_offset": 0,
    "bytes": 4,
    "dir_in": 1,
    "binding_generation": 0,
  }
  ticket = _ticket(bind_descs=(desc,), arena=None)
  ticket.memory_bindings = {1: SimpleNamespace(allocation_id="a")}
  owners = _owners({0: _owner(0)})
  owners.sample(110, _group([ticket]))
  ticket.bind_descs = ({**desc, "binding_id": 2},)
  with pytest.raises(
    MemoryInvariantError, match="conflicting accepted owner while its Arena report is pending"
  ):
    owners.sample(111, _group([ticket]))
