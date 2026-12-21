import SpecIR.Machine

/- V4-14 frozen observational specification for `cu_v4_end_gate`:
   acyclic, full-arity combinational separator of the four release points:
   (1) narrowed chain END, (2) same-phase AM bank reopen,
   (3) phase settle/handoff (deadlock-free under cancel),
   (4) cancel & whole-Task global drain (strictly never narrowed). -/
namespace SpecIR.Gen

structure In where
  live_i : Nat
  valid_end_i : Nat
  local_busy_i : Nat
  placement_ok_i : Nat
  chain_engine_closed_i : Nat
  chain_operand_closed_i : Nat
  store_fence_closed_i : Nat
  mfe_conflict_i : Nat
  dep_mfe_inflight_i : Nat
  mfe_disjoint_inflight_i : Nat
  peer_mfe_inflight_i : Nat
  sibling_engine_busy_i : Nat
  live_lease_i : Nat
  cancelling_i : Nat
  slot_open_or_sibling_running_i : Nat
  already_open_i : Nat
  bank_started_i : Nat
  bank_closing_i : Nat
  bank_published_i : Nat
  bank_waited_i : Nat
  phase_durable_i : Nat
  global_engine_closed_i : Nat
  global_backend_drained_i : Nat
  any_ctx_mfe_inflight_i : Nat
  global_operands_closed_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("live_i", Val.mk 1 i.live_i),
   ("valid_end_i", Val.mk 1 i.valid_end_i),
   ("local_busy_i", Val.mk 1 i.local_busy_i),
   ("placement_ok_i", Val.mk 1 i.placement_ok_i),
   ("chain_engine_closed_i", Val.mk 1 i.chain_engine_closed_i),
   ("chain_operand_closed_i", Val.mk 1 i.chain_operand_closed_i),
   ("store_fence_closed_i", Val.mk 1 i.store_fence_closed_i),
   ("mfe_conflict_i", Val.mk 1 i.mfe_conflict_i),
   ("dep_mfe_inflight_i", Val.mk 1 i.dep_mfe_inflight_i),
   ("mfe_disjoint_inflight_i", Val.mk 1 i.mfe_disjoint_inflight_i),
   ("peer_mfe_inflight_i", Val.mk 1 i.peer_mfe_inflight_i),
   ("sibling_engine_busy_i", Val.mk 1 i.sibling_engine_busy_i),
   ("live_lease_i", Val.mk 1 i.live_lease_i),
   ("cancelling_i", Val.mk 1 i.cancelling_i),
   ("slot_open_or_sibling_running_i", Val.mk 1 i.slot_open_or_sibling_running_i),
   ("already_open_i", Val.mk 1 i.already_open_i),
   ("bank_started_i", Val.mk 1 i.bank_started_i),
   ("bank_closing_i", Val.mk 1 i.bank_closing_i),
   ("bank_published_i", Val.mk 1 i.bank_published_i),
   ("bank_waited_i", Val.mk 1 i.bank_waited_i),
   ("phase_durable_i", Val.mk 1 i.phase_durable_i),
   ("global_engine_closed_i", Val.mk 1 i.global_engine_closed_i),
   ("global_backend_drained_i", Val.mk 1 i.global_backend_drained_i),
   ("any_ctx_mfe_inflight_i", Val.mk 1 i.any_ctx_mfe_inflight_i),
   ("global_operands_closed_i", Val.mk 1 i.global_operands_closed_i)]

def suite : List (List In) := []

def b1 (n : Nat) : Bool := decide (n % 2 = 1)

def endReadySpec (i : In) : Bool :=
  b1 i.live_i && b1 i.valid_end_i && !b1 i.local_busy_i && b1 i.placement_ok_i &&
  b1 i.chain_engine_closed_i && b1 i.chain_operand_closed_i &&
  b1 i.store_fence_closed_i && !b1 i.mfe_conflict_i && !b1 i.dep_mfe_inflight_i

def bankReopenSpec (i : In) : Bool :=
  b1 i.live_lease_i && !b1 i.cancelling_i &&
  b1 i.slot_open_or_sibling_running_i && !b1 i.already_open_i &&
  (!b1 i.bank_started_i || (b1 i.bank_closing_i && b1 i.bank_published_i && b1 i.bank_waited_i))

def abortReadySpec (i : In) : Bool :=
  b1 i.global_engine_closed_i && b1 i.global_backend_drained_i &&
  !b1 i.any_ctx_mfe_inflight_i && b1 i.global_operands_closed_i

def phaseSettleSpec (i : In) : Bool :=
  b1 i.phase_durable_i && b1 i.global_engine_closed_i &&
  b1 i.global_operands_closed_i && (!b1 i.cancelling_i || abortReadySpec i)

def observe (i : In) : List (String × Val) :=
  [("end_ready_o", Val.mk 1 (endReadySpec i).toNat),
   ("bank_reopen_ok_o", Val.mk 1 (bankReopenSpec i).toNat),
   ("phase_settle_ok_o", Val.mk 1 (phaseSettleSpec i).toNat),
   ("abort_ready_o", Val.mk 1 (abortReadySpec i).toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_end_gate", renderIn,
   machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}

theorem end_independent_of_unrelated_work (i : In) (d p s : Nat) :
    endReadySpec { i with mfe_disjoint_inflight_i := d, peer_mfe_inflight_i := p,
                          sibling_engine_busy_i := s } = endReadySpec i := rfl

theorem end_requires_all_obligations (i : In) (h : endReadySpec i = true) :
    b1 i.live_i = true ∧ b1 i.valid_end_i = true ∧ b1 i.local_busy_i = false ∧
    b1 i.placement_ok_i = true ∧ b1 i.chain_engine_closed_i = true ∧
    b1 i.chain_operand_closed_i = true ∧ b1 i.store_fence_closed_i = true ∧
    b1 i.mfe_conflict_i = false ∧ b1 i.dep_mfe_inflight_i = false := by
  unfold endReadySpec at h
  simp_all

theorem cancel_phase_settle_deadlock_free (i : In)
    (hc : b1 i.cancelling_i = true) (hd : b1 i.phase_durable_i = true)
    (ha : abortReadySpec i = true) :
    phaseSettleSpec i = true := by
  have ha' := ha
  unfold abortReadySpec at ha'
  unfold phaseSettleSpec
  simp_all

theorem abort_never_narrowed_on_mfe (i : In) (hm : b1 i.any_ctx_mfe_inflight_i = true) :
    abortReadySpec i = false := by
  simp [abortReadySpec, hm]

end SpecIR.Gen
