/-
V4-14 Layer-2 Protocol Specification (`PROVED_PROTOCOL_SPEC`):
Formal model of Coral Nexus CU v4 narrowed END obligations, 1024-line Frame dirty
bitmap & shift-mask overlap soundness, monotonic causal MFE dependency tracking,
separation of the four release points (END, bank reopen, phase settle, cancel/Task
abort drain), and WAIT-key preservation across bank recycle.
Standard axioms only (`propext`, `Classical.choice`, `Quot.sound`), zero `sorryAx`.
-/

namespace CoralNexus.V4EndScope

structure EndInputs where
  live : Bool
  validEnd : Bool
  localBusy : Bool
  placementOk : Bool
  chainEngineClosed : Bool
  chainOperandClosed : Bool
  storeFenceClosed : Bool
  mfeConflict : Bool
  depMfeInflight : Bool
  mfeDisjointInflight : Bool
  peerMfeInflight : Bool
  siblingEngineBusy : Bool
  liveLease : Bool
  cancelling : Bool
  slotOpenOrSiblingRunning : Bool
  alreadyOpen : Bool
  bankStarted : Bool
  bankClosing : Bool
  bankPublished : Bool
  bankWaited : Bool
  phaseDurable : Bool
  globalEngineClosed : Bool
  globalBackendDrained : Bool
  anyCtxMfeInflight : Bool
  globalOperandsClosed : Bool
  deriving DecidableEq, Repr

def endReady (x : EndInputs) : Bool :=
  x.live && x.validEnd && !x.localBusy && x.placementOk &&
  x.chainEngineClosed && x.chainOperandClosed &&
  x.storeFenceClosed && !x.mfeConflict && !x.depMfeInflight

def bankReopenOk (x : EndInputs) : Bool :=
  x.liveLease && !x.cancelling &&
  x.slotOpenOrSiblingRunning && !x.alreadyOpen &&
  (!x.bankStarted || (x.bankClosing && x.bankPublished && x.bankWaited))

def abortReady (x : EndInputs) : Bool :=
  x.globalEngineClosed && x.globalBackendDrained &&
  !x.anyCtxMfeInflight && x.globalOperandsClosed

def phaseSettleOk (x : EndInputs) : Bool :=
  x.phaseDurable && x.globalEngineClosed &&
  x.globalOperandsClosed && (!x.cancelling || abortReady x)

-- 1. Narrowed END soundness: every required obligation blocks END.
theorem end_soundness (x : EndInputs) (h : endReady x = true) :
    x.live = true ∧ x.validEnd = true ∧ x.localBusy = false ∧ x.placementOk = true ∧
    x.chainEngineClosed = true ∧ x.chainOperandClosed = true ∧
    x.storeFenceClosed = true ∧ x.mfeConflict = false ∧ x.depMfeInflight = false := by
  unfold endReady at h
  simp_all

-- 2. Non-interference: disjoint prefetch, peer MFE, and sibling MAC never stall END.
theorem end_non_interference (x : EndInputs) (d p s : Bool) :
    endReady { x with mfeDisjointInflight := d, peerMfeInflight := p, siblingEngineBusy := s } =
    endReady x := rfl

-- 3. Separation of the four release points:
-- (a) Bank reopen forbids reopening an un-ended/un-published/un-waited bank or closed slot.
theorem bank_reopen_requires_consumed_and_sibling (x : EndInputs)
    (hs : x.bankStarted = true) (h : bankReopenOk x = true) :
    x.liveLease = true ∧ x.cancelling = false ∧ x.slotOpenOrSiblingRunning = true ∧
    x.alreadyOpen = false ∧ x.bankClosing = true ∧ x.bankPublished = true ∧ x.bankWaited = true := by
  unfold bankReopenOk at h
  simp_all

-- (b) Cancel phase settle is deadlock-free once abortReady + phaseDurable hold.
theorem phase_settle_cancel_deadlock_free (x : EndInputs)
    (hc : x.cancelling = true) (hd : x.phaseDurable = true) (ha : abortReady x = true) :
    phaseSettleOk x = true := by
  have ha' := ha
  unfold abortReady at ha'
  unfold phaseSettleOk
  simp_all

-- (c) Cancel phase settle NEVER succeeds while any Context MFE is in flight.
theorem phase_settle_cancel_waits_for_all_mfe (x : EndInputs)
    (hc : x.cancelling = true) (hm : x.anyCtxMfeInflight = true) :
    abortReady x = false ∧ phaseSettleOk x = false := by
  have ha : abortReady x = false := by simp [abortReady, hm]
  exact ⟨ha, by simp [phaseSettleOk, hc, ha]⟩

-- (d) Abort/Task global drain is strictly stronger than disjoint MFE freedom:
-- when a disjoint MFE is in flight, END may succeed while abortReady MUST stay false.
theorem end_and_abort_strictly_separated :
    ∃ x : EndInputs, x.mfeDisjointInflight = true ∧ x.anyCtxMfeInflight = true ∧
      endReady x = true ∧ abortReady x = false := by
  refine ⟨{
    live := true, validEnd := true, localBusy := false, placementOk := true,
    chainEngineClosed := true, chainOperandClosed := true, storeFenceClosed := true,
    mfeConflict := false, depMfeInflight := false, mfeDisjointInflight := true,
    peerMfeInflight := false, siblingEngineBusy := true,
    liveLease := true, cancelling := false, slotOpenOrSiblingRunning := true,
    alreadyOpen := false, bankStarted := true, bankClosing := true,
    bankPublished := true, bankWaited := true,
    phaseDurable := true, globalEngineClosed := true, globalBackendDrained := true,
    anyCtxMfeInflight := true, globalOperandsClosed := true
  }, rfl, rfl, rfl, rfl⟩

-- 4. 1024-line Frame dirty bitmap & shift-mask overlap soundness (Watchpoint W1):
-- Exact model of `(~1024'd0 << lo) & (~1024'd0 >> (1023 - hi))` on BitVec 1024.
def lineMask (lo hi : Nat) : BitVec 1024 :=
  (BitVec.allOnes 1024 <<< lo) &&& (BitVec.allOnes 1024 >>> (1023 - hi))

theorem lineMask_getLsbD (lo hi k : Nat) (hlo : lo ≤ hi) (hhi : hi < 1024) (hk : k < 1024) :
    (lineMask lo hi).getLsbD k = decide (lo ≤ k ∧ k ≤ hi) := by
  unfold lineMask
  rw [BitVec.getLsbD_and, BitVec.getLsbD_shiftLeft, BitVec.getLsbD_ushiftRight,
      BitVec.getLsbD_allOnes, BitVec.getLsbD_allOnes]
  by_cases hlk : lo ≤ k
  · have hsub1 : k - lo < 1024 := by omega
    by_cases hkh : k ≤ hi
    · have hadd : 1023 - hi + k < 1024 := by omega
      simp [hlk, hkh, hk, hsub1, hadd]
    · have hadd : ¬(1023 - hi + k < 1024) := by omega
      simp [hlk, hkh, hk, hsub1, hadd]
  · simp [hlk, hk]

-- Full-Frame MFE (lo = 0, hi = 1023) NEVER wraps to zero (kills 10-bit wrap bug!).
theorem lineMask_full_frame_all_ones : lineMask 0 1023 = BitVec.allOnes 1024 := by
  apply BitVec.eq_of_getLsbD_eq
  intro i hi
  rw [lineMask_getLsbD 0 1023 i (by omega) (by omega) hi, BitVec.getLsbD_allOnes]
  have hle : i ≤ 1023 := by omega
  simp [hle, hi]

-- Byte overlap inside [0, 32768) implies 32B-line interval overlap (soundness).
theorem byte_overlap_implies_line_overlap
    (wLo wHi mLo mHi b : Nat)
    (hw : wLo ≤ b ∧ b < wHi) (hm : mLo ≤ b ∧ b < mHi) (hb : b < 32768) :
    let k := b / 32
    k < 1024 ∧
    (wLo / 32 ≤ k ∧ k ≤ (wHi - 1) / 32) ∧
    (mLo / 32 ≤ k ∧ k ≤ (mHi - 1) / 32) := by
  refine ⟨by omega, ⟨Nat.div_le_div_right hw.1, Nat.div_le_div_right (by omega)⟩,
          ⟨Nat.div_le_div_right hm.1, Nat.div_le_div_right (by omega)⟩⟩

-- Disjoint 32B-aligned ranges have zero lineMask intersection (zero false conflict).
theorem disjoint_32B_aligned_zero_mask_overlap
    (wLo wHi mLo mHi : Nat)
    (halign : wHi ≤ mLo) (hmod : wHi % 32 = 0)
    (hwPos : wLo < wHi) (hmPos : mLo < mHi) (hmBd : mHi ≤ 32768) :
    (lineMask (wLo / 32) ((wHi - 1) / 32) &&& lineMask (mLo / 32) ((mHi - 1) / 32)) = 0#1024 := by
  apply BitVec.eq_of_getLsbD_eq
  intro i hi
  rw [BitVec.getLsbD_and,
      lineMask_getLsbD (wLo / 32) ((wHi - 1) / 32) i (Nat.div_le_div_right (by omega)) (by omega) hi,
      lineMask_getLsbD (mLo / 32) ((mHi - 1) / 32) i (Nat.div_le_div_right (by omega)) (by omega) hi,
      BitVec.getLsbD_zero]
  have hsep : (wHi - 1) / 32 < mLo / 32 := by omega
  by_cases h1 : i ≤ (wHi - 1) / 32
  · have h2 : ¬(mLo / 32 ≤ i) := by omega
    simp [h1, h2]
  · simp [h1]

-- 5. Monotonic causal MFE latch immunity to event-ID reuse (B4 + Watchpoint W2):
-- Once a depended-on MFE leaves FLIGHT (`mLive = false`), the latch clears to false
-- and remains false even if a later unrelated disjoint prefetch reuses the same event ID.
def stepDepBit (latched unissued mLive acceptMove : Bool) : Bool × Bool :=
  let nextUnissued := unissued && !acceptMove
  let depSet := unissued && acceptMove
  let nextLatched := (latched && mLive) || depSet
  (nextLatched, nextUnissued)

theorem dep_latch_immune_to_reuse :
    -- Step 1: depended-on MFE leaves FLIGHT (mLive=false, unissued=false) -> latch clears.
    -- Step 2: later disjoint prefetch reuses event ID (mLive=true, acceptMove=true, unissued=false) -> stays false!
    let s1 := stepDepBit true false false false
    let s2 := stepDepBit s1.1 s1.2 true true
    s1 = (false, false) ∧ s2 = (false, false) := by
  decide

-- Watchpoint W2: when an unissued dependency accepts as MOVE at cycle T (mLive=false at T),
-- `depSet` is ORed AFTER ANDing with `mLive`, so the latch becomes true at T+1 (never dropped!).
theorem dep_unissued_to_flight_preserved :
    stepDepBit false true false true = (true, false) := by
  decide

-- 6. WAIT-key identity preservation across bank recycle:
-- Matching by full EventKey (ctx, localEventId, eventGen, seq) prevents an old WAIT
-- from matching a recycled chain on the same physical bank.
structure EventKey where
  ctxSlot : Nat
  localEventId : Nat
  eventGen : Nat
  seq : Nat
  deriving DecidableEq, Repr

theorem wait_key_distinguishes_recycled_bank
    (kOld kNew : EventKey) (hseq : kOld.seq < kNew.seq) :
    kOld ≠ kNew := by
  intro heq
  cases heq
  omega

#print axioms end_soundness
#print axioms end_non_interference
#print axioms bank_reopen_requires_consumed_and_sibling
#print axioms phase_settle_cancel_deadlock_free
#print axioms phase_settle_cancel_waits_for_all_mfe
#print axioms end_and_abort_strictly_separated
#print axioms lineMask_getLsbD
#print axioms lineMask_full_frame_all_ones
#print axioms byte_overlap_implies_line_overlap
#print axioms disjoint_32B_aligned_zero_mask_overlap
#print axioms dep_latch_immune_to_reuse
#print axioms dep_unissued_to_flight_preserved
#print axioms wait_key_distinguishes_recycled_bank

end CoralNexus.V4EndScope
