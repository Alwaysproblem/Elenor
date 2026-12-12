"""T002: issue observations on a checked policy, not physical execution evidence."""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError, replace

import pytest
import yaml

from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.binding_ir import H, PackageError, canonical
from pipeline_validator.package.cu_operation import (
  AcceptedParent,
  ChainBinding,
  MatrixParent,
  OperationSelector,
  PhaseGrant,
)
from pipeline_validator.package.cu_policy_contract import validate_operation_policy

_HIGH = 1 << 63
_MAX = (1 << 64) - 1
_TASK = TaskKey(_HIGH, _HIGH, 7, 11, 5)
_CTX = ContextKey(0, 1, _HIGH + 2)
_GRANT = PhaseGrant(_TASK, _CTX, _HIGH + 3, _HIGH + 4, (2, 0))
_A = ChainBinding(_GRANT, 0, _HIGH, 1, 0, 0)
_B = ChainBinding(_GRANT, 1, _HIGH, 0, 1, 2)
_FP = "FP32-MAC"
# Same relative PC window and same architectural mt for both chains. Neither disambiguates the route.
_ROWS = (
  (0, "seed", _FP, 0),
  (1, "seed", _FP, 0),
  (0, "mac", "BF16-MAC-TK2", 1),
  (1, "mac", "BF16-MAC-TK1", 0),
  (0, "drain", _FP, 0),
  (1, "drain", _FP, 0),
)


def _policy(second_slot: int, second_bank: int, *, name: str = "cu_c2_n3") -> bytes:
  target = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  data = {
    "schema": "cn_cu_setup_policy/v2",
    "target_sha256": target["capabilities_sha256"],
    "frame_bytes": 1024,
    "bindings": [],
    "task_pairs": 2,
    "actions": [
      {"kind": "phase", "instances": 2, "event": 0},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 1},
      {"kind": "chain", "logical_slot": second_slot, "bank": second_bank, "event": 2},
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [0]}],
    "operations": [
      {"chain": c, "step": step, "pc_begin": 8, "pc_end": 32, "mode": mode, "operand_group": group}
      for c, step, mode, group in _ROWS
    ],
  }
  return validate_operation_policy(
    data, target=target, expected_sha256=hashlib.sha256(canonical(data)).hexdigest(), text_bytes=32
  )


@pytest.fixture(scope="module")
def policy() -> bytes:
  return _policy(0, 1)


@pytest.fixture
def pair(policy: bytes) -> OperationSelector:
  consumer = OperationSelector(policy, _GRANT)
  consumer.open(_A)
  consumer.open(_B)
  return consumer


def _select(s: OperationSelector, row: int, seq: int, drain: int | None = None) -> MatrixParent:
  chain, step, mode, _ = _ROWS[row]
  binding = (_A, _B)[chain]
  s.select(binding, row=row, pc=4, op_seq=seq, mode=mode)
  return MatrixParent(binding, seq + 1, 8, step, mode, 4, drain)


def _accept(s: OperationSelector, parent: MatrixParent) -> AcceptedParent:
  result = s.present(parent, stage="E2", ready=True)
  assert result is not None
  return result


def test_same_mt_distinct_routes_latched_only_at_e2(pair: OperationSelector) -> None:
  a = _select(pair, 0, _HIGH)
  for ready in (True, False, True):
    assert pair.present(a, stage="E1", ready=ready) is None
  assert pair.present(a, stage="E2", ready=False) is None
  assert pair.accepted_count == 0
  with pytest.raises(PackageError, match="CU_SELECT_UNSTABLE"):
    pair.present(replace(a, mt=8), stage="E2", ready=True)
  first = _accept(pair, a)
  with pytest.raises(PackageError, match="CU_SELECT_MISSING"):
    pair.present(a, stage="E2", ready=True)
  _accept(pair, _select(pair, 1, _HIGH + 2))
  mac_a = _accept(pair, _select(pair, 2, _HIGH + 4))
  mac_b = _accept(pair, _select(pair, 3, _HIGH + 6))
  assert pair.accepted_count == 4
  assert first.parent.binding == mac_a.parent.binding == _A
  assert mac_b.parent.binding == _B
  assert mac_a.parent.mt == mac_b.parent.mt == 4
  assert (mac_a.operation, mac_a.operand_group, mac_a.parent.binding.instance) == (2, 1, 0)
  assert (mac_b.operation, mac_b.operand_group, mac_b.parent.binding.instance) == (3, 0, 2)
  assert mac_a.parent.op_seq == _HIGH + 5
  with pytest.raises(FrozenInstanceError):
    mac_a.parent.binding.__setattr__("instance", 2)


@pytest.mark.parametrize(
  "stale",
  [
    replace(_A, grant=replace(_GRANT, task_key=TaskKey(0, 0, 7, 11, 5))),
    replace(_A, grant=replace(_GRANT, task_key=replace(_TASK, dispatch_ordinal=8))),
    replace(_A, grant=replace(_GRANT, task_key=replace(_TASK, task_id=12))),
    replace(_A, grant=replace(_GRANT, task_key=replace(_TASK, context_handle=6))),
    replace(_A, grant=replace(_GRANT, context=replace(_CTX, ctx_slot=0))),
    replace(_A, grant=replace(_GRANT, context=replace(_CTX, ctx_generation=2))),
    replace(_A, grant=replace(_GRANT, program_epoch=3)),
    replace(_A, grant=replace(_GRANT, phase_generation=4)),
    replace(_A, grant=replace(_GRANT, instances=(1, 0))),
    replace(_A, incarnation=0),
    replace(_A, logical_slot=0),
    replace(_A, bank=1),
    replace(_A, instance=2),
  ],
)
def test_both_selector_and_e2_match_live_binding(pair: OperationSelector, stale: ChainBinding) -> None:
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    pair.select(stale, row=0, pc=4, op_seq=0, mode=_FP)
  a = _select(pair, 0, 0)
  assert pair.present(a, stage="E1", ready=True) is None
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    pair.present(replace(a, binding=stale), stage="E2", ready=True)
  assert pair.accepted_count == 0
  assert _accept(pair, a).parent.binding == _A


def test_no_implicit_grant_or_software_instance(policy: bytes) -> None:
  for routes in ((2, 2), (2, 3), (0,)):
    with pytest.raises(PackageError, match="CU_OPERATION_GRANT"):
      OperationSelector(policy, replace(_GRANT, instances=routes))
  s = OperationSelector(policy, _GRANT)
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    _select(s, 0, 0)
  for bad in (replace(_A, logical_slot=0), replace(_A, bank=1), replace(_A, instance=1)):
    with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
      s.open(bad)
  with pytest.raises(PackageError, match="CU_OPERATION_VERSION"):
    OperationSelector(b'{"schema":"cn_cu_setup_policy/v1"}', _GRANT)


def test_fourth_instance_is_a_route_not_a_logical_slot() -> None:
  policy = _policy(0, 1, name="cu_c2_n4")
  grant = replace(_GRANT, instances=(1, 3))
  for routes in ((1, 4), (3, 3), (1, 2, 3)):
    with pytest.raises(PackageError, match="CU_OPERATION_GRANT"):
      OperationSelector(policy, replace(grant, instances=routes))
  selector = OperationSelector(policy, grant)
  fourth = replace(_A, grant=grant, instance=3)
  for bad in (replace(fourth, logical_slot=3), replace(fourth, instance=1)):
    with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
      selector.open(bad)
  selector.open(fourth)
  selector.select(fourth, row=0, pc=4, op_seq=0, mode=_FP)
  parent = MatrixParent(fourth, 1, 8, "seed", _FP, 4)
  for stale in (
    replace(grant, task_key=replace(_TASK, task_id=12)),
    replace(grant, context=replace(_CTX, ctx_slot=0)),
    replace(grant, context=replace(_CTX, ctx_generation=2)),
    replace(grant, program_epoch=3),
    replace(grant, phase_generation=4),
  ):
    with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
      _accept(selector, replace(parent, binding=replace(fourth, grant=stale)))
  assert selector.accepted_count == 0
  assert _accept(selector, parent).parent.binding == fourth


def test_selector_and_parent_pc_kind_mode_and_sequence(pair: OperationSelector) -> None:
  for row in (-1, True, 1, 6, 32):
    with pytest.raises(PackageError, match=r"CU_SELECT_ROW|CU_OPERATION_RANGE"):
      pair.select(_A, row=row, pc=4, op_seq=0, mode=_FP)
  for pc in (0, 5, 28):
    with pytest.raises(PackageError, match="CU_SELECT_PC"):
      pair.select(_A, row=0, pc=pc, op_seq=0, mode=_FP)
  with pytest.raises(PackageError, match="CU_SELECT_MODE"):
    pair.select(_A, row=0, pc=4, op_seq=0, mode="BF16-MAC-TK1")
  a = _select(pair, 0, 0)
  for bad in (
    replace(a, pc=12),
    replace(a, op_seq=2),
    replace(a, binding=_B),
    replace(a, step="mac"),
    replace(a, step="wait"),
    replace(a, mode="BF16-MAC-TK1"),
  ):
    with pytest.raises(PackageError, match="CU_SELECT_MISMATCH"):
      pair.present(bad, stage="E1", ready=False)
  for mt in (1, 2, 16):
    with pytest.raises(PackageError, match="CU_OPERATION_MT"):
      _accept(pair, replace(a, mt=mt))
  _accept(pair, a)
  mac = _select(pair, 2, 2)
  with pytest.raises(PackageError, match="CU_OPERATION_MT"):
    _accept(pair, replace(mac, mt=8))
  _accept(pair, mac)
  with pytest.raises(PackageError, match="CU_SELECT_SEQUENCE"):
    _select(pair, 2, 2)
  next_mac = _select(pair, 2, 4)
  with pytest.raises(PackageError, match="CU_SELECT_MISMATCH"):
    _accept(pair, mac)
  assert _accept(pair, next_mac).parent.op_seq == 5


def test_pending_arms_once_redirect_and_cancel_isolate_reuse(
  pair: OperationSelector, policy: bytes
) -> None:
  a = _select(pair, 0, 0)
  with pytest.raises(PackageError, match="CU_SELECT_PENDING"):
    _select(pair, 1, 2)
  with pytest.raises(PackageError, match="CU_SELECT_PENDING"):
    pair.other_instruction()
  with pytest.raises(PackageError, match="CU_SELECT_PENDING"):
    pair.end(_B)
  assert pair.present(a, stage="E2", ready=False) is None
  pair.redirect(_GRANT)
  with pytest.raises(PackageError, match="CU_SELECT_MISSING"):
    _accept(pair, a)
  old = _accept(pair, _select(pair, 0, 2))
  b = _select(pair, 1, 4)
  pair.cancel(_GRANT)
  with pytest.raises(PackageError, match="CU_SELECT_MISSING"):
    _accept(pair, b)
  with pytest.raises(PackageError, match="CU_OPERATION_CANCELLED"):
    _select(pair, 1, 4)
  new_grant = replace(_GRANT, context=replace(_CTX, ctx_generation=_CTX.ctx_generation + 1))
  new = OperationSelector(policy, new_grant)
  current = replace(_A, grant=new_grant)
  new.open(current)
  new.select(current, row=0, pc=4, op_seq=2, mode=_FP)
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    new.cancel(_GRANT)
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    _accept(new, old.parent)
  new_parent = _accept(new, replace(old.parent, binding=current))
  pair.complete(old.parent.binding)
  assert old.parent.binding == _A and new_parent.parent.binding == current
  assert pair.accepted_count == new.accepted_count == 1


def test_chain_order_row_coverage_and_external_completion(pair: OperationSelector) -> None:
  with pytest.raises(PackageError, match="CU_CHAIN_ORDER"):
    _select(pair, 2, 0)
  _accept(pair, _select(pair, 0, 0))
  for row in (0, 4):
    with pytest.raises(PackageError, match="CU_CHAIN_ORDER"):
      _select(pair, row, 2)
  _accept(pair, _select(pair, 2, 2))
  _accept(pair, _select(pair, 4, 4, 15))
  with pytest.raises(PackageError, match="CU_CHAIN_ORDER"):
    _select(pair, 2, 6)
  next_row = _select(pair, 4, 6, 0)
  for bad in (None, 15, 16, -1):
    with pytest.raises(PackageError, match="CU_OPERATION_DRAIN"):
      _accept(pair, replace(next_row, drain_row=bad))
  _accept(pair, next_row)
  with pytest.raises(PackageError, match="CU_CHAIN_ORDER"):
    pair.end(_A)
  for index in range(1, 15):
    _accept(pair, _select(pair, 4, 6 + 2 * index, index))
  pair.end(_A)
  fresh = replace(_A, incarnation=_A.incarnation + 1)
  with pytest.raises(PackageError, match="CU_OPERATION_REUSE"):
    pair.open(fresh)
  pair.complete(_A)
  with pytest.raises(PackageError, match="CU_OPERATION_REUSE"):
    pair.open(_A)
  pair.open(fresh)
  with pytest.raises(PackageError, match="CU_OPERATION_BINDING"):
    _select(pair, 0, 36)
  pair.select(fresh, row=0, pc=24, op_seq=36, mode=_FP)
  assert _accept(pair, MatrixParent(fresh, 37, 28, "seed", _FP, 12)).parent.binding == fresh


def test_same_destination_is_held_across_end_until_settlement() -> None:
  s = OperationSelector(_policy(1, 0), _GRANT)
  alias = replace(_B, logical_slot=1, instance=0, bank=0)
  s.open(_A)
  with pytest.raises(PackageError, match="CU_OPERATION_BANK_BUSY"):
    s.open(alias)
  _accept(s, _select(s, 0, 0))
  _accept(s, _select(s, 2, 2))
  for index in range(16):
    _accept(s, _select(s, 4, 4 + index * 2, index))
  s.end(_A)
  with pytest.raises(PackageError, match="CU_OPERATION_BANK_BUSY"):
    s.open(alias)
  s.complete(_A)
  s.open(alias)
  s.select(alias, row=1, pc=4, op_seq=36, mode=_FP)
  assert _accept(s, MatrixParent(alias, 37, 8, "seed", _FP, 4)).parent.binding == alias


@pytest.mark.parametrize(("slot", "bank"), [(0, 0), (1, 1)])
def test_bank_exclusion_does_not_block_a_distinct_destination(slot: int, bank: int) -> None:
  s = OperationSelector(_policy(slot, bank), _GRANT)
  peer = replace(_B, logical_slot=slot, instance=_GRANT.instances[slot], bank=bank)
  s.open(_A)
  s.open(peer)
  s.select(peer, row=1, pc=4, op_seq=0, mode=_FP)
  assert _accept(s, MatrixParent(peer, 1, 8, "seed", _FP, 4)).parent.binding == peer


def test_identity_domain_refuses_wrap(pair: OperationSelector) -> None:
  with pytest.raises(PackageError, match="CU_OPERATION_OWNER"):
    replace(_GRANT, task_key=replace(_TASK, root_launch_generation=0))
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    replace(_GRANT, task_key=replace(_TASK, dispatch_ordinal=_MAX + 1))
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    replace(_GRANT, context=replace(_CTX, ctx_generation=_MAX + 1))
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    replace(_GRANT, program_epoch=_MAX + 1)
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    replace(_GRANT, phase_generation=-1)
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    replace(_A, incarnation=_MAX + 1)
  with pytest.raises(PackageError, match="CU_SELECT_SEQUENCE"):
    _select(pair, 0, _MAX)
  last = _select(pair, 0, _MAX - 1)
  with pytest.raises(PackageError, match="CU_OPERATION_RANGE"):
    _accept(pair, replace(last, op_seq=_MAX + 1))
  assert _accept(pair, last).parent.op_seq == _MAX
  with pytest.raises(PackageError, match="CU_SELECT_SEQUENCE"):
    _select(pair, 1, 0)
