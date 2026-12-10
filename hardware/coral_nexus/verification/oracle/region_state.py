"""Independent VME region lease, chain declaration & mode-table FSM oracle (C047 / W7-02c).

Reconstructed STRICTLY from the C020-sealed protocol contracts:
  - `hardware/coral_nexus/protocol/w3_vme_decl_abi_v1.json` (E1/E2, ordering, F1..F8 faults)
  - `hardware/coral_nexus/protocol/w3_vme_mode_tables_v1.json` (per-kernel mode/transition tables)
  - `hardware/coral_nexus/protocol/PROTOCOL_FREEZE.json` (joint seal verification)

Never imports or reads RTL (`vme_region_lease.sv`, `vme_policy_store.sv`, `vme_decl_front.sv`)
or DUT-side models (`scripts/lib/vme_decl_ref.py`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]
DECL_ABI_PATH = H / "protocol/w3_vme_decl_abi_v1.json"
MODE_TABLES_PATH = H / "protocol/w3_vme_mode_tables_v1.json"
C048_MODE_TABLES_PATH = H / "protocol/w5_c048_mode_tables_v1.json"

DECL_KINDS = frozenset({"REGION_START", "REGION_END", "CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL"})
DRAIN_WHITELIST_OPS = frozenset({"vtmv.v.t", "vfncvtbf16.f.f.w", "vse16.v"})
SEED_OPS = frozenset({"vtzero", "vtmv.t.v", "vtle"})

# Sealed fault code -> group mapping from w3_vme_decl_abi_v1.json (F1..F8).
FAULT_GROUP_MAP: dict[str, str] = {
  "TOUCH_WITHOUT_BINDING": "F1",
  "ARMED_CONFLICT": "F2",
  "NESTED_START": "F2",
  "TOUCH_AFTER_END": "F3",
  "END_BEFORE_FINAL_OUTPUT": "F3",
  "EXIT_WITHOUT_END": "F4",
  "RELEASE_BEFORE_REGION_DONE": "F4",
  "CONSUMED_ON_REDIRECT": "F5",
  "E2_ACCEPT_WHILE_PARKED": "F5",
  "UNKNOWN_KIND": "F6",
  "START_ON_NON_TARGET": "F6",
  "CHAIN_ON_NON_ACCUM": "F6",
  "CONTINUE_WITHOUT_FIRST": "F7",
  "DUPLICATE_FIRST": "F7",
  "END_WITH_OPEN_CHAIN": "F7",
  "ACCUMULATE_AFTER_FINAL": "F7",
  "UNSEEDED_FIRST_FINAL": "F7",
  "DRAIN_WHITELIST_VIOLATION": "F7",
  "UNREGISTERED_MODE": "F8",
  "TRANSITION_NOT_IN_TABLE": "F8",
  "MISSING_RESTORE_PREAMBLE": "F8",
  "DISABLED_MODE": "F8",
  "ILLEGAL_VSET_IN_ASM_BLOCK": "F8",
  "ILLEGAL_FRM": "F8",
  "ILLEGAL_FSRC_FMT": "F8",
}


class RegionOracleFault(Exception):
  """Fail-stop protocol fault raised by the independent region/chain/mode FSM."""

  def __init__(self, code: str, detail: str = "") -> None:
    self.code = code
    self.group = FAULT_GROUP_MAP.get(code, "F6")
    self.detail = detail
    super().__init__(f"{self.group}:{code}: {detail}" if detail else f"{self.group}:{code}")


@dataclass(frozen=True)
class SealedModePolicy:
  """One kernel's sealed mode/transition table."""

  name: str
  modes: dict[str, dict[str, Any]]
  transitions: dict[tuple[str, str], bool]  # (from, to) -> restore_required
  drain_whitelist: frozenset[str] = DRAIN_WHITELIST_OPS
  allow_interblock_vset: bool = True

  @classmethod
  def from_table_dict(cls, name: str, table: dict[str, Any]) -> SealedModePolicy:
    modes: dict[str, dict[str, Any]] = {}
    for m in table.get("modes") or []:
      modes[str(m["name"])] = dict(m)
    transitions: dict[tuple[str, str], bool] = {}
    for t in table.get("transitions") or []:
      transitions[(str(t["from"]), str(t["to"]))] = bool(t.get("restore", False))
    return cls(name=name, modes=modes, transitions=transitions)


def load_sealed_mode_policy(
  table_name: str = "reference", *, tables_path: Path = MODE_TABLES_PATH
) -> SealedModePolicy:
  """Load one sealed mode table (`reference`, `tail`, or `c048_tm12`) from sealed protocol JSONs."""
  for path in (tables_path, C048_MODE_TABLES_PATH):
    if not path.is_file():
      continue
    doc = json.loads(path.read_text())
    if table_name in doc and isinstance(doc[table_name], dict):
      return SealedModePolicy.from_table_dict(table_name, doc[table_name])
  raise RegionOracleFault("UNREGISTERED_MODE", f"mode table {table_name!r} not in sealed mode tables")


def load_sealed_fault_catalog(*, abi_path: Path = DECL_ABI_PATH) -> dict[str, str]:
  """Read the sealed fault code -> group catalog directly from `w3_vme_decl_abi_v1.json`."""
  doc = json.loads(abi_path.read_text())
  return {str(f["code"]): str(f["group"]) for f in doc.get("faults") or []}


@dataclass
class PendingDecl:
  kind: str
  chain_id: int
  generation: int
  combined_first_final: bool = False


@dataclass
class ContextRegionState:
  ctx_id: int
  generation: int = 1
  phase: str = "IDLE"  # IDLE | PARKED | GRANTED | ACTIVE | DRAIN | END_COMMITTED | FAILED
  instance_id: int | None = None
  pending: PendingDecl | None = None
  mode_state: str = "NONE"
  seeded_tiles: set[int] = field(default_factory=set)
  chains: dict[int, str] = field(default_factory=dict)  # chain_id -> OPEN | FINALIZED
  chain_dst_tiles: dict[int, set[int]] = field(default_factory=dict)
  final_drain_active: bool = False
  end_accepted: bool = False
  state_free_seen: bool = False
  region_done_seen: bool = False
  faults: list[tuple[str, str]] = field(default_factory=list)


class IndependentRegionOracle:
  """Independent multi-Context E1/E2 region lease, chain, and mode-transition FSM."""

  def __init__(
    self,
    *,
    num_contexts: int = 2,
    num_instances: int = 1,
    policies: dict[int, SealedModePolicy] | None = None,
  ) -> None:
    self.num_contexts = num_contexts
    self.num_instances = num_instances
    self.policies: dict[int, SealedModePolicy] = dict(policies or {})
    self.contexts: dict[int, ContextRegionState] = {
      c: ContextRegionState(ctx_id=c) for c in range(num_contexts)
    }
    self.instance_owner: dict[int, int | None] = dict.fromkeys(range(num_instances), None)
    self.waiters: list[int] = []  # FIFO waiter queue (at most 1 per context, never shared)
    self.ordering_log: list[tuple[str, int]] = []

  def _ctx(self, ctx_id: int) -> ContextRegionState:
    if ctx_id not in self.contexts:
      raise KeyError(f"unknown ctx_id={ctx_id}")
    return self.contexts[ctx_id]

  def _fail(self, st: ContextRegionState, code: str, detail: str = "") -> NoReturn:
    grp = FAULT_GROUP_MAP.get(code, "F6")
    st.phase = "FAILED"
    st.faults.append((grp, code))
    raise RegionOracleFault(code, detail)

  def bind_policy(self, ctx_id: int, policy: SealedModePolicy) -> None:
    self._ctx(ctx_id)
    self.policies[ctx_id] = policy

  def csrw_decl(
    self,
    ctx_id: int,
    kind: str,
    *,
    chain_id: int = 0,
    combined_first_final: bool = False,
  ) -> None:
    """Arm one pending declaration for `ctx_id` (one pending per Context; ARMED conflict -> F2)."""
    st = self._ctx(ctx_id)
    if kind not in DECL_KINDS:
      self._fail(st, "UNKNOWN_KIND", kind)
    if st.pending is not None:
      self._fail(st, "ARMED_CONFLICT", f"ctx {ctx_id} already armed with {st.pending.kind}")
    if kind == "REGION_START" and st.phase in ("PARKED", "GRANTED", "ACTIVE", "DRAIN"):
      self._fail(st, "NESTED_START", f"ctx {ctx_id} phase={st.phase}")
    st.pending = PendingDecl(
      kind=kind,
      chain_id=chain_id,
      generation=st.generation,
      combined_first_final=combined_first_final,
    )

  def e1_request(self, ctx_id: int) -> str:
    """E1 (pre-queue dispatch head): peek pending `REGION_START` without consuming; grant or park."""
    st = self._ctx(ctx_id)
    if st.pending is None or st.pending.kind != "REGION_START":
      return st.phase
    if st.phase in ("GRANTED", "ACTIVE"):
      return st.phase
    for inst_id, owner in self.instance_owner.items():
      if owner is None and not self.waiters:
        self.instance_owner[inst_id] = ctx_id
        st.instance_id = inst_id
        st.phase = "GRANTED"
        return "GRANTED"
    if ctx_id not in self.waiters:
      self.waiters.append(ctx_id)
    st.phase = "PARKED"
    return "PARKED"

  def e2_consume(
    self,
    ctx_id: int,
    *,
    op_class: str,
    dst_tiles: set[int] | None = None,
    output_committed: bool = True,
  ) -> str:
    """E2 (accepted beat): single-consume armed pending declaration and enforce chain/region rules."""
    st = self._ctx(ctx_id)
    if st.phase == "PARKED":
      self._fail(st, "E2_ACCEPT_WHILE_PARKED", f"ctx {ctx_id} accepted {op_class} while parked")
    if st.pending is None:
      return "NO_DECL"

    decl = st.pending
    st.pending = None  # consumed exactly once at E2

    if decl.kind == "REGION_START":
      if op_class not in ("vtfmm", "vtzero", "vtmv.t.v", "vtle", "msetmtype"):
        self._fail(st, "START_ON_NON_TARGET", op_class)
      if st.phase != "GRANTED":
        self._fail(st, "TOUCH_WITHOUT_BINDING", f"REGION_START E2 without grant (phase={st.phase})")
      st.phase = "ACTIVE"
      st.end_accepted = False
      st.final_drain_active = False
      st.state_free_seen = False
      st.region_done_seen = False
      return "CONSUMED_REGION_START"

    if decl.kind in ("CHAIN_FIRST", "CHAIN_CONTINUE", "CHAIN_FINAL"):
      if st.phase not in ("ACTIVE", "DRAIN"):
        self._fail(st, "TOUCH_WITHOUT_BINDING", f"{decl.kind} outside active region")
      if op_class != "vtfmm":
        self._fail(st, "CHAIN_ON_NON_ACCUM", f"{decl.kind} on {op_class}")
      tiles = set(dst_tiles or set())
      cid = decl.chain_id
      cur = st.chains.get(cid)

      if decl.kind == "CHAIN_FIRST":
        if cur == "OPEN":
          self._fail(st, "DUPLICATE_FIRST", f"chain {cid}")
        if cur == "FINALIZED":
          self._fail(st, "ACCUMULATE_AFTER_FINAL", f"chain {cid}")
        if decl.combined_first_final:
          if not tiles or not tiles.issubset(st.seeded_tiles):
            self._fail(
              st,
              "UNSEEDED_FIRST_FINAL",
              f"dst_tiles={sorted(tiles)} seeded={sorted(st.seeded_tiles)}",
            )
          st.chains[cid] = "FINALIZED"
          st.chain_dst_tiles[cid] = tiles
          st.final_drain_active = True
          st.phase = "DRAIN"
          return "CONSUMED_FIRST_FINAL"
        st.chains[cid] = "OPEN"
        st.chain_dst_tiles[cid] = tiles
        return "CONSUMED_CHAIN_FIRST"

      if decl.kind == "CHAIN_CONTINUE":
        if cur == "FINALIZED":
          self._fail(st, "ACCUMULATE_AFTER_FINAL", f"chain {cid}")
        if cur != "OPEN":
          self._fail(st, "CONTINUE_WITHOUT_FIRST", f"chain {cid}")
        st.chain_dst_tiles[cid] |= tiles
        return "CONSUMED_CHAIN_CONTINUE"

      if decl.kind == "CHAIN_FINAL":
        if cur == "FINALIZED":
          self._fail(st, "ACCUMULATE_AFTER_FINAL", f"chain {cid}")
        if cur != "OPEN":
          self._fail(st, "CONTINUE_WITHOUT_FIRST", f"FINAL without FIRST on chain {cid}")
        st.chains[cid] = "FINALIZED"
        st.final_drain_active = True
        st.phase = "DRAIN"
        return "CONSUMED_CHAIN_FINAL"

    if decl.kind == "REGION_END":
      if st.phase not in ("ACTIVE", "DRAIN"):
        self._fail(st, "TOUCH_WITHOUT_BINDING", f"REGION_END in phase {st.phase}")
      if any(state == "OPEN" for state in st.chains.values()):
        self._fail(st, "END_WITH_OPEN_CHAIN", str(st.chains))
      if not output_committed:
        self._fail(st, "END_BEFORE_FINAL_OUTPUT", "REGION_END submitted before final output commit")
      st.end_accepted = True
      st.phase = "END_COMMITTED"
      return "CONSUMED_REGION_END"

    self._fail(st, "UNKNOWN_KIND", decl.kind)
    return "FAILED"

  def check_mode_transition(
    self,
    ctx_id: int,
    target_mode: str,
    *,
    is_restore: bool = False,
    inside_asm_block: bool = False,
    is_vset: bool = False,
  ) -> None:
    """Enforce per-kernel sealed mode/transition table (F8) without global whitelist assumptions."""
    st = self._ctx(ctx_id)
    pol = self.policies.get(ctx_id)
    if pol is None:
      self._fail(st, "UNREGISTERED_MODE", f"ctx {ctx_id} has no bound sealed policy")
    if is_vset and inside_asm_block and not pol.allow_interblock_vset:
      self._fail(st, "ILLEGAL_VSET_IN_ASM_BLOCK", "vset* inside asm block")

    if target_mode != "CLEARED":
      mode_entry = pol.modes.get(target_mode)
      if mode_entry is None:
        self._fail(st, "UNREGISTERED_MODE", f"{target_mode!r} not in policy {pol.name!r}")
      if not bool(mode_entry.get("enabled", True)):
        self._fail(st, "DISABLED_MODE", f"mode {target_mode!r} is disabled")

    edge = (st.mode_state, target_mode)
    if edge not in pol.transitions:
      self._fail(st, "TRANSITION_NOT_IN_TABLE", f"{st.mode_state} -> {target_mode}")
    needs_restore = pol.transitions[edge]
    if needs_restore and not is_restore:
      self._fail(st, "MISSING_RESTORE_PREAMBLE", f"{st.mode_state} -> {target_mode} requires restore")
    st.mode_state = target_mode

  def execute_tile_op(
    self,
    ctx_id: int,
    op_name: str,
    *,
    tile_idx: int = 0,
    is_tile_touch: bool = True,
  ) -> None:
    """Enforce active-region binding, CLEARED restore, tile seeding, and post-FINAL drain whitelist."""
    st = self._ctx(ctx_id)
    if st.end_accepted and is_tile_touch:
      self._fail(st, "TOUCH_AFTER_END", f"{op_name} after REGION_END")
    if is_tile_touch and st.phase not in ("ACTIVE", "DRAIN"):
      self._fail(st, "TOUCH_WITHOUT_BINDING", f"{op_name} in phase {st.phase}")
    if is_tile_touch and st.mode_state in ("NONE", "CLEARED"):
      self._fail(st, "MISSING_RESTORE_PREAMBLE", f"{op_name} used while mode={st.mode_state}")

    pol = self.policies.get(ctx_id)
    drain_wl = pol.drain_whitelist if pol is not None else DRAIN_WHITELIST_OPS
    if st.final_drain_active:
      if op_name == "vtfmm":
        self._fail(st, "ACCUMULATE_AFTER_FINAL", f"{op_name} after CHAIN_FINAL")
      if op_name not in drain_wl:
        self._fail(st, "DRAIN_WHITELIST_VIOLATION", f"{op_name} not in {sorted(drain_wl)}")

    if op_name in SEED_OPS:
      st.seeded_tiles.add(tile_idx)

  def signal_state_free(self, ctx_id: int) -> None:
    """Record `state_free`: recycles state ONLY; NEVER hands over the instance before `region_done`."""
    st = self._ctx(ctx_id)
    if st.phase not in ("END_COMMITTED", "FAILED"):
      self._fail(st, "RELEASE_BEFORE_REGION_DONE", f"state_free in phase {st.phase}")
    st.state_free_seen = True
    self.ordering_log.append(("state_free", ctx_id))

  def signal_region_done(self, ctx_id: int, *, failed_cancel: bool = False) -> int | None:
    """Record `region_done` (after `state_free`), release instance, and wake FIFO head waiter."""
    st = self._ctx(ctx_id)
    if not st.state_free_seen:
      self._fail(st, "RELEASE_BEFORE_REGION_DONE", "region_done before state_free")
    st.region_done_seen = True
    tag = "region_failed_release" if failed_cancel else "region_done"
    self.ordering_log.append((tag, ctx_id))

    inst = st.instance_id
    if inst is not None and self.instance_owner.get(inst) == ctx_id:
      self.instance_owner[inst] = None
    st.instance_id = None
    st.phase = "IDLE"
    st.chains.clear()
    st.chain_dst_tiles.clear()
    st.seeded_tiles.clear()
    st.final_drain_active = False
    st.end_accepted = False

    woken: int | None = None
    if inst is not None and self.waiters:
      woken = self.waiters.pop(0)
      wst = self._ctx(woken)
      self.instance_owner[inst] = woken
      wst.instance_id = inst
      wst.phase = "GRANTED"
      self.ordering_log.append(("wake", woken))
    return woken

  def redirect_or_cancel(self, ctx_id: int) -> None:
    """U5: redirect/cancel clears pending, removes waiter, bumps generation, and never re-binds."""
    st = self._ctx(ctx_id)
    st.pending = None
    st.generation += 1
    if ctx_id in self.waiters:
      self.waiters.remove(ctx_id)
      st.phase = "IDLE"
    elif st.phase in ("GRANTED", "ACTIVE", "DRAIN", "END_COMMITTED"):
      st.phase = "FAILED"

  def task_exit(self, ctx_id: int) -> None:
    """F4: exiting a task while a region is still open without REGION_END is a protocol fault."""
    st = self._ctx(ctx_id)
    if st.phase in ("GRANTED", "ACTIVE", "DRAIN") and not st.end_accepted:
      self._fail(st, "EXIT_WITHOUT_END", f"ctx {ctx_id} exited in phase {st.phase}")


__all__ = [
  "DECL_ABI_PATH",
  "DECL_KINDS",
  "DRAIN_WHITELIST_OPS",
  "FAULT_GROUP_MAP",
  "MODE_TABLES_PATH",
  "SEED_OPS",
  "ContextRegionState",
  "IndependentRegionOracle",
  "PendingDecl",
  "RegionOracleFault",
  "SealedModePolicy",
  "load_sealed_fault_catalog",
  "load_sealed_mode_policy",
]
