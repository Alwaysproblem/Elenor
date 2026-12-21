import V4Spec
import TerminalSpec

/-!
V4-16 Layer-2 Protocol Specification (`PROVED_PROTOCOL_SPEC`):
Read-only extension of frozen `V4Spec.lean` and `TerminalSpec.lean` proving:
  1. Strict 7-phase RESET ordering (`FREEZE -> CANCEL_UNISSUED -> DRAIN(0x3f) -> MARK_EVENTS
     -> INVALIDATE_RESIDENCY -> REBUILD_CREDIT -> RESUME_DONE`) with DRAIN non-bypassability
     before MARK/INVALIDATE/REBUILD/RESUME and before Gen 2 re-admission.
  2. Multi-generation per-owner terminal/credit conservation
     (`accepted = completed + confirmed_cancelled + outstanding`, `outstanding = 0` at close,
     `totalPairs ≤ N`, `totalTerminals ≤ 2N + 8 < 32` for `1 ≤ N ≤ 4`), including atomic
     cancel-vs-in-flight-`MATRIX_LAST_USE` settlement with zero double credit return.
  3. Persisted `EV_DONE` immutability across cancel & `MARK_EVENTS` (already-stored `EV_DONE`
     never overwritten by `EV_ERROR`/`EV_RESET`).
  4. Bilateral cancel + Group fail-stop `POISON` clearing strictly on the first `RESUME_DONE`
     ACK fire edge (`!resetDone`); same-cycle new `POISON` wins, and post-resume duplicate
     `RESUME_DONE` replay never clears a new `POISON`.
  5. Settled old-gen late-echo non-interference across CTRL (`CANCEL_TASK`, `RETIRE`,
     `RESET_PHASE_REQ`), EVENT (`EVENT_NOTIFY`), MEMORY (`MEM_RSP`), and Group W1
     (`MATRIX_LAST_USE`, `RESET_PHASE_ACK`) on a reused same-slot / same-Frame Gen 2.

Standard axioms only (`propext`, `Classical.choice`, `Quot.sound`), zero `sorryAx`.
-/
namespace CU.V4.CancelReuse
open CU.V4

-- ============================================================================
-- 1. Strict 7-phase RESET state machine & DRAIN non-bypassability + POISON
-- ============================================================================

def DRAIN_FULL_MASK : Nat := 0x3f  -- 63 (6 quiescence evidence bits)

structure ResetState where
  runGen : Nat
  stage : Nat          -- 0..7 (0=pre-FREEZE, ..., 7=RESUME_DONE completed)
  resetActive : Bool
  resetDone : Bool
  groupPoisoned : Bool
  drainEvidence : Nat
  outstanding : Nat
  residencyValid : Bool
  progEpoch : Nat
  deriving DecidableEq, Repr

def initReset (epoch0 : Nat) : ResetState :=
  ⟨1, 0, false, false, false, DRAIN_FULL_MASK, 0, true, epoch0⟩

inductive ResetStep : ResetState → ResetState → Prop where
  | poison {s} :
      ResetStep s { s with groupPoisoned := true }
  | phase0_freeze {s} :
      s.stage = 0 →
      ResetStep s { s with stage := 1, resetActive := true }
  | phase1_cancel {s} :
      s.stage = 1 → s.resetActive = true →
      ResetStep s { s with stage := 2 }
  | phase2_drain {s} :
      s.stage = 2 → s.resetActive = true →
      s.drainEvidence = DRAIN_FULL_MASK → s.outstanding = 0 →
      ResetStep s { s with stage := 3 }
  | phase3_mark {s} :
      s.stage = 3 → s.resetActive = true → s.outstanding = 0 →
      ResetStep s { s with stage := 4 }
  | phase4_invalidate {s} :
      s.stage = 4 → s.resetActive = true → s.outstanding = 0 →
      ResetStep s
        { s with
          stage := 5
          residencyValid := false
          progEpoch := if s.residencyValid then s.progEpoch + 1 else s.progEpoch }
  | phase5_rebuild {s} :
      s.stage = 5 → s.resetActive = true →
      s.drainEvidence = DRAIN_FULL_MASK → s.outstanding = 0 →
      ResetStep s { s with stage := 6 }
  | phase6_resume {s} (sameCyclePoison : Bool) :
      s.stage = 6 → s.resetActive = true → s.resetDone = false →
      ResetStep s
        { s with
          stage := 7
          resetActive := false
          resetDone := true
          groupPoisoned := sameCyclePoison }
  | dup_resume_replay {s} :
      s.stage = 7 → s.resetDone = true →
      ResetStep s s
  | run_begin_next {s nextGen} :
      s.stage = 7 → s.resetActive = false → s.resetDone = true →
      s.groupPoisoned = false → s.drainEvidence = DRAIN_FULL_MASK →
      s.outstanding = 0 → nextGen > s.runGen →
      ResetStep s
        { s with
          runGen := nextGen
          stage := 0
          resetDone := false }

theorem drain_non_bypassable_for_mark {s s'} (h : ResetStep s s')
    (hMark : s'.stage = 4) (hWas : s.stage < 4) :
    s.stage = 3 ∧ s.outstanding = 0 := by
  cases h <;> simp_all

theorem drain_requires_full_mask_and_zero_outstanding {s s'} (h : ResetStep s s')
    (hIn : s.stage = 2) (hOut : s'.stage = 3) :
    s.drainEvidence = DRAIN_FULL_MASK ∧ s.outstanding = 0 := by
  cases h <;> simp_all

theorem gen2_requires_full_seven_phases_and_no_poison {s s'} (h : ResetStep s s')
    (hNext : s'.runGen > s.runGen) :
    s.stage = 7 ∧ s.resetDone = true ∧ s.resetActive = false ∧
    s.groupPoisoned = false ∧ s.drainEvidence = DRAIN_FULL_MASK ∧ s.outstanding = 0 := by
  cases h <;> simp_all

theorem resume_clears_poison_iff_no_same_cycle_poison {s}
    (hs6 : s.stage = 6) (hact : s.resetActive = true) (hnd : s.resetDone = false) :
    (∀ s', ResetStep s s' → s'.stage = 7 →
      s'.resetDone = true ∧ s'.resetActive = false) ∧
    (∃ s0, ResetStep s s0 ∧ s0.stage = 7 ∧ s0.groupPoisoned = false) ∧
    (∃ s1, ResetStep s s1 ∧ s1.stage = 7 ∧ s1.groupPoisoned = true) := by
  refine ⟨?_, ?_, ?_⟩
  · intro s' h h7
    cases h <;> simp_all
  · exact ⟨_, ResetStep.phase6_resume false hs6 hact hnd, rfl, rfl⟩
  · exact ⟨_, ResetStep.phase6_resume true hs6 hact hnd, rfl, rfl⟩

theorem dup_resume_never_clears_post_resume_poison {s s'}
    (h : ResetStep s s') (hd : s.resetDone = true) (hp : s.groupPoisoned = true) :
    s'.groupPoisoned = true := by
  cases h <;> simp_all

theorem partial_slot_invalidate_advances_epoch_iff_resident (e : Nat) :
    (if true then e + 1 else e) = e + 1 ∧ (if false then e + 1 else e) = e := by
  simp

-- ============================================================================
-- 2. Per-Owner Action Accounting & W6 EV_DONE Immutability
-- ============================================================================

inductive EvStatus where
  | pending
  | done
  | error
  | reset
  deriving DecidableEq, Repr

structure EvEntry where
  ctxSlot : Nat
  ctxGen : Nat
  evGen : Nat
  localId : Nat
  status : EvStatus
  deriving DecidableEq, Repr

def markEvent (e : EvEntry) : EvEntry :=
  match e.status with
  | .pending => { e with status := .reset }
  | s => { e with status := s }

def cancelEvent (e : EvEntry) : EvEntry :=
  match e.status with
  | .pending => { e with status := .error }
  | s => { e with status := s }

theorem ev_done_immutable_under_mark (e : EvEntry) (h : e.status = .done) :
    (markEvent e).status = .done := by
  simp [markEvent, h]

theorem ev_done_immutable_under_cancel (e : EvEntry) (h : e.status = .done) :
    (cancelEvent e).status = .done := by
  simp [cancelEvent, h]

structure OwnerLedger where
  accepted : Nat
  completed : Nat
  confirmedCancelled : Nat
  outstanding : Nat
  frozen : Bool
  deriving DecidableEq, Repr

def ledgerConserved (l : OwnerLedger) : Prop :=
  l.accepted = l.completed + l.confirmedCancelled + l.outstanding

def initLedger : OwnerLedger := ⟨0, 0, 0, 0, false⟩

inductive LedgerStep : OwnerLedger → OwnerLedger → Prop where
  | accept {l} :
      l.frozen = false →
      LedgerStep l { l with accepted := l.accepted + 1, outstanding := l.outstanding + 1 }
  | freeze {l} :
      LedgerStep l { l with frozen := true }
  | complete {l} :
      l.outstanding > 0 →
      LedgerStep l { l with completed := l.completed + 1, outstanding := l.outstanding - 1 }
  | confirmCancel {l} :
      l.outstanding > 0 →
      LedgerStep l
        { l with confirmedCancelled := l.confirmedCancelled + 1, outstanding := l.outstanding - 1 }

theorem ledger_step_conserved {l l'} (hc : ledgerConserved l) (hs : LedgerStep l l') :
    ledgerConserved l' := by
  unfold ledgerConserved at *
  cases hs with
  | accept _ => dsimp; omega
  | freeze => exact hc
  | complete ho => dsimp; omega
  | confirmCancel ho => dsimp; omega

theorem no_accept_after_freeze {l l'} (hf : l.frozen = true) (hs : LedgerStep l l') :
    l'.accepted = l.accepted := by
  cases hs <;> simp_all

theorem closed_ledger_exact {l} (hc : ledgerConserved l) (h0 : l.outstanding = 0) :
    l.accepted = l.completed + l.confirmedCancelled := by
  unfold ledgerConserved at hc
  omega

-- ============================================================================
-- 3. Multi-Gen W1 Conservation & Atomic Cancel-vs-In-Flight MATRIX_LAST_USE
-- ============================================================================

def taskLimit (n : Nat) : Nat := if n ≤ 2 then 1 else 2

structure CtxSlotState where
  occupied : Bool
  ctxGen : Nat
  frameGen : Nat
  progEpoch : Nat
  bankBase : Nat
  bankBytes : Nat
  activePairs : Nat
  lastUseLocked : Bool
  lastUsePending : Bool
  deriving DecidableEq, Repr

def slotPairs (s : CtxSlotState) : Nat :=
  if s.occupied then s.activePairs else 0

def slotTerms (s : CtxSlotState) : Nat :=
  if s.occupied then 4 + 2 * s.activePairs else 0

structure MultiGenW1 where
  slot0 : CtxSlotState
  slot1 : CtxSlotState
  pairsGranted : Nat
  pairsReturned : Nat
  termsGranted : Nat
  termsReturned : Nat
  deriving DecidableEq, Repr

def totalPairs (w : MultiGenW1) : Nat := slotPairs w.slot0 + slotPairs w.slot1
def totalTerms (w : MultiGenW1) : Nat := slotTerms w.slot0 + slotTerms w.slot1

def w1Conserved (n : Nat) (w : MultiGenW1) : Prop :=
  totalPairs w ≤ n ∧
  totalTerms w ≤ 2 * n + 8 ∧
  totalTerms w < 32 ∧
  w.pairsGranted = w.pairsReturned + totalPairs w ∧
  w.termsGranted = w.termsReturned + totalTerms w

def initMultiGenW1 (bankBase0 bankBytes0 bankBase1 bankBytes1 epoch0 : Nat) : MultiGenW1 :=
  ⟨⟨false, 0, 0, epoch0, bankBase0, bankBytes0, 0, false, false⟩,
   ⟨false, 0, 0, epoch0, bankBase1, bankBytes1, 0, false, false⟩,
   0, 0, 0, 0⟩

/-- Atomic cancel settlement of one slot: returns ONLY remaining activePairs and 4 + 2*activePairs
    terminals, revoking any uncommitted `lastUsePending` offer so double return is impossible. -/
def cancelSlotAtomic (s : CtxSlotState) : CtxSlotState × Nat × Nat :=
  if s.occupied then
    ({ s with occupied := false, activePairs := 0, lastUseLocked := false, lastUsePending := false },
     s.activePairs, 4 + 2 * s.activePairs)
  else
    (s, 0, 0)

/-- Apply committed MATRIX_LAST_USE receipt: returns `s.activePairs` pairs and `2 * s.activePairs`
    terminals once, setting `activePairs := 0, lastUseLocked := true, lastUsePending := false`. -/
def commitLastUseSlot (s : CtxSlotState) : CtxSlotState × Nat × Nat :=
  if s.occupied && !s.lastUseLocked && s.lastUsePending && s.activePairs > 0 then
    ({ s with activePairs := 0, lastUseLocked := true, lastUsePending := false },
     s.activePairs, 2 * s.activePairs)
  else
    (s, 0, 0)

theorem atomic_cancel_after_last_use_no_double_return (s : CtxSlotState)
    (hocc : s.occupied = true) (hnl : s.lastUseLocked = false)
    (hp : s.lastUsePending = true) (hpos : s.activePairs > 0) :
    let (s1, p1, t1) := commitLastUseSlot s
    let (s2, p2, t2) := cancelSlotAtomic s1
    p1 + p2 = s.activePairs ∧ t1 + t2 = 4 + 2 * s.activePairs ∧
    s2.occupied = false ∧ s2.lastUsePending = false := by
  simp [commitLastUseSlot, cancelSlotAtomic, hocc, hnl, hp, hpos]
  omega

theorem atomic_cancel_during_inflight_last_use_revokes_offer (s : CtxSlotState)
    (hocc : s.occupied = true) (_hp : s.lastUsePending = true) :
    let (s1, p1, t1) := cancelSlotAtomic s
    let (s2, p2, t2) := commitLastUseSlot s1
    p1 = s.activePairs ∧ t1 = 4 + 2 * s.activePairs ∧
    p2 = 0 ∧ t2 = 0 ∧ s2 = s1 := by
  simp [cancelSlotAtomic, commitLastUseSlot, hocc]

inductive W1Step (n : Nat) : MultiGenW1 → MultiGenW1 → Prop where
  | admit0 {w pairs epoch} :
      w.slot0.occupied = false →
      pairs ≤ taskLimit n →
      pairs + slotPairs w.slot1 ≤ n →
      (4 + 2 * pairs) + slotTerms w.slot1 ≤ 2 * n + 8 →
      W1Step n w
        { w with
          slot0 := { w.slot0 with
            occupied := true
            ctxGen := w.slot0.ctxGen + 1
            frameGen := w.slot0.frameGen + 1
            progEpoch := epoch
            activePairs := pairs
            lastUseLocked := false
            lastUsePending := false }
          pairsGranted := w.pairsGranted + pairs
          termsGranted := w.termsGranted + (4 + 2 * pairs) }
  | admit1 {w pairs epoch} :
      w.slot1.occupied = false →
      pairs ≤ taskLimit n →
      slotPairs w.slot0 + pairs ≤ n →
      slotTerms w.slot0 + (4 + 2 * pairs) ≤ 2 * n + 8 →
      W1Step n w
        { w with
          slot1 := { w.slot1 with
            occupied := true
            ctxGen := w.slot1.ctxGen + 1
            frameGen := w.slot1.frameGen + 1
            progEpoch := epoch
            activePairs := pairs
            lastUseLocked := false
            lastUsePending := false }
          pairsGranted := w.pairsGranted + pairs
          termsGranted := w.termsGranted + (4 + 2 * pairs) }
  | stageLastUse0 {w} :
      w.slot0.occupied = true → w.slot0.lastUseLocked = false → w.slot0.activePairs > 0 →
      W1Step n w { w with slot0 := { w.slot0 with lastUsePending := true } }
  | commitLastUse0 {w} :
      w.slot0.occupied = true → w.slot0.lastUseLocked = false →
      w.slot0.lastUsePending = true → w.slot0.activePairs > 0 →
      W1Step n w
        { w with
          slot0 := (commitLastUseSlot w.slot0).1
          pairsReturned := w.pairsReturned + (commitLastUseSlot w.slot0).2.1
          termsReturned := w.termsReturned + (commitLastUseSlot w.slot0).2.2 }
  | cancel0 {w} :
      w.slot0.occupied = true →
      W1Step n w
        { w with
          slot0 := (cancelSlotAtomic w.slot0).1
          pairsReturned := w.pairsReturned + (cancelSlotAtomic w.slot0).2.1
          termsReturned := w.termsReturned + (cancelSlotAtomic w.slot0).2.2 }
  | cancel1 {w} :
      w.slot1.occupied = true →
      W1Step n w
        { w with
          slot1 := (cancelSlotAtomic w.slot1).1
          pairsReturned := w.pairsReturned + (cancelSlotAtomic w.slot1).2.1
          termsReturned := w.termsReturned + (cancelSlotAtomic w.slot1).2.2 }
  | bilateralCancel {w} :
      w.slot0.occupied = true → w.slot1.occupied = true →
      W1Step n w
        { w with
          slot0 := (cancelSlotAtomic w.slot0).1
          slot1 := (cancelSlotAtomic w.slot1).1
          pairsReturned := w.pairsReturned + (cancelSlotAtomic w.slot0).2.1 +
                           (cancelSlotAtomic w.slot1).2.1
          termsReturned := w.termsReturned + (cancelSlotAtomic w.slot0).2.2 +
                           (cancelSlotAtomic w.slot1).2.2 }

theorem w1_step_conserved {n w w'} (hn : 1 ≤ n ∧ n ≤ 4)
    (hc : w1Conserved n w) (hs : W1Step n w w') :
    w1Conserved n w' := by
  rcases hc with ⟨hp, ht, h32, hpg, htg⟩
  cases hs with
  | admit0 h0 _ hpn htn =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, h0] at *
    omega
  | admit1 h1 _ hpn htn =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, h1] at *
    omega
  | stageLastUse0 h0 _ _ =>
    exact ⟨hp, ht, h32, hpg, htg⟩
  | commitLastUse0 h0 hnl hpnd hpos =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, commitLastUseSlot,
          h0, hnl, hpnd, hpos] at *
    omega
  | cancel0 h0 =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, cancelSlotAtomic, h0] at *
    omega
  | cancel1 h1 =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, cancelSlotAtomic, h1] at *
    omega
  | bilateralCancel h0 h1 =>
    simp [w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms, cancelSlotAtomic, h0, h1] at *
    omega

-- ============================================================================
-- 4. Settled Old-Gen Late-Echo Non-Interference on Reused Same-Slot/Same-Frame Gen 2
-- ============================================================================

inductive EchoMsg where
  | ctrlCancel (slot ctxGen : Nat)
  | ctrlRetire (slot ctxGen frameGen : Nat)
  | ctrlResetReq (runGen : Nat)
  | evtNotify (slot ctxGen evGen : Nat)
  | memRsp (txnId : Nat)
  | w1LastUse (slot ctxGen frameGen epoch : Nat)
  | w1ResetAck (runGen : Nat)
  deriving DecidableEq, Repr

structure LiveGen2 where
  runGen : Nat
  slot : CtxSlotState
  minActiveTxn : Nat
  lastResetAckPending : Option Nat
  deriving DecidableEq, Repr

/-- Returns true iff the inbound message is allowed to mutate live Gen 2 state. -/
def echoAffectsGen2 (g : LiveGen2) (m : EchoMsg) : Bool :=
  match m with
  | .ctrlCancel s cg => g.slot.occupied && (s == 0) && (cg == g.slot.ctxGen)
  | .ctrlRetire s cg fg => g.slot.occupied && (s == 0) && (cg == g.slot.ctxGen) && (fg == g.slot.frameGen)
  | .ctrlResetReq rg => rg == g.runGen
  | .evtNotify s cg eg => g.slot.occupied && (s == 0) && (cg == g.slot.ctxGen) && (eg == g.slot.ctxGen)
  | .memRsp txn => decide (txn ≥ g.minActiveTxn)
  | .w1LastUse s cg fg ep =>
      g.slot.occupied && (s == 0) && (cg == g.slot.ctxGen) &&
      (fg == g.slot.frameGen) && (ep == g.slot.progEpoch)
  | .w1ResetAck rg => g.lastResetAckPending == some rg

/-- Any settled Gen 1 echo (strictly older runGen, ctxGen, frameGen, epoch, or txnId)
    has ZERO effect on a reused same-slot / same-Frame Gen 2. -/
theorem settled_gen1_echo_non_interference (g : LiveGen2)
    (gen1Run gen1Ctx gen1Frame gen1Epoch gen1Txn : Nat)
    (hRun : gen1Run < g.runGen)
    (hCtx : gen1Ctx < g.slot.ctxGen)
    (hFrame : gen1Frame < g.slot.frameGen)
    (hEpoch : gen1Epoch < g.slot.progEpoch)
    (hTxn : gen1Txn < g.minActiveTxn)
    (hNoAck : g.lastResetAckPending ≠ some gen1Run) :
    echoAffectsGen2 g (.ctrlCancel 0 gen1Ctx) = false ∧
    echoAffectsGen2 g (.ctrlRetire 0 gen1Ctx gen1Frame) = false ∧
    echoAffectsGen2 g (.ctrlResetReq gen1Run) = false ∧
    echoAffectsGen2 g (.evtNotify 0 gen1Ctx gen1Ctx) = false ∧
    echoAffectsGen2 g (.memRsp gen1Txn) = false ∧
    echoAffectsGen2 g (.w1LastUse 0 gen1Ctx gen1Frame gen1Epoch) = false ∧
    echoAffectsGen2 g (.w1ResetAck gen1Run) = false := by
  have h1 : (gen1Ctx == g.slot.ctxGen) = false := beq_false_of_ne (Nat.ne_of_lt hCtx)
  have h2 : (gen1Run == g.runGen) = false := beq_false_of_ne (Nat.ne_of_lt hRun)
  have h3 : (gen1Frame == g.slot.frameGen) = false := beq_false_of_ne (Nat.ne_of_lt hFrame)
  have h4 : (gen1Epoch == g.slot.progEpoch) = false := beq_false_of_ne (Nat.ne_of_lt hEpoch)
  have h5 : decide (gen1Txn ≥ g.minActiveTxn) = false := decide_eq_false (Nat.not_le.mpr hTxn)
  have h6 : (g.lastResetAckPending == some gen1Run) = false := beq_false_of_ne hNoAck
  simp [echoAffectsGen2, h1, h2, h3, h4, h5, h6]

/-- Same-slot & same-Frame reuse preserves physical bankBase / bankBytes while strictly
    advancing ctxGen and frameGen. -/
theorem same_slot_same_frame_reuse_preserves_range
    (bBase bBytes e0 : Nat) :
    let w0 := initMultiGenW1 bBase bBytes bBase bBytes e0
    let w1 := { w0 with slot0 := { w0.slot0 with occupied := true, ctxGen := 1, frameGen := 1, progEpoch := e0, activePairs := 2 }, pairsGranted := 2, termsGranted := 8 }
    let w2 := { w1 with slot0 := (cancelSlotAtomic w1.slot0).1, pairsReturned := 2, termsReturned := 8 }
    let w3 := { w2 with slot0 := { w2.slot0 with occupied := true, ctxGen := 2, frameGen := 2, progEpoch := e0 + 1, activePairs := 2 }, pairsGranted := 4, termsGranted := 16 }
    w3.slot0.bankBase = w1.slot0.bankBase ∧
    w3.slot0.bankBytes = w1.slot0.bankBytes ∧
    w3.slot0.ctxGen > w1.slot0.ctxGen ∧
    w3.slot0.frameGen > w1.slot0.frameGen ∧
    w3.slot0.progEpoch = w1.slot0.progEpoch + 1 ∧
    w1Conserved 4 w3 := by
  simp [initMultiGenW1, cancelSlotAtomic, w1Conserved, totalPairs, totalTerms, slotPairs, slotTerms]

#print axioms drain_non_bypassable_for_mark
#print axioms drain_requires_full_mask_and_zero_outstanding
#print axioms gen2_requires_full_seven_phases_and_no_poison
#print axioms resume_clears_poison_iff_no_same_cycle_poison
#print axioms dup_resume_never_clears_post_resume_poison
#print axioms ev_done_immutable_under_mark
#print axioms ev_done_immutable_under_cancel
#print axioms ledger_step_conserved
#print axioms no_accept_after_freeze
#print axioms closed_ledger_exact
#print axioms atomic_cancel_after_last_use_no_double_return
#print axioms atomic_cancel_during_inflight_last_use_revokes_offer
#print axioms w1_step_conserved
#print axioms settled_gen1_echo_non_interference
#print axioms same_slot_same_frame_reuse_preserves_range

end CU.V4.CancelReuse
