import V4DualSlotSpec

/-! V4-06 formal proof of `CU.V4DualSlot.DualSlotObligations`. Cold Lean 4.29.0 replay with
    standard axioms only (`propext`, `Classical.choice`, `Quot.sound`) and zero `sorry`/`axiom`. -/
namespace CU.V4DualSlot
open CU.V4

private theorem kindAllowed_eq_v4 {k : CommitKind} (h : kindAllowed k = true) :
    k = CommitKind.v4 := by
  unfold kindAllowed at h
  cases k <;> simp_all

private theorem slotValid_facts {idx epoch target : Nat} {e : SlotEntry}
    (h : slotValidBool idx epoch target e = true) :
    e.kind = CommitKind.v4 ∧
    e.slotId = idx ∧
    e.programId = idx + 1 ∧
    e.slotAddr = 4096 * idx ∧
    e.epoch = epoch ∧
    e.targetHash = target ∧
    36 ≤ e.tableWords ∧
    8 * e.tableWords ≤ 12008 := by
  unfold slotValidBool at h
  simp only [Bool.and_eq_true, beq_iff_eq, decide_eq_true_eq] at h
  rcases h with ⟨⟨⟨⟨⟨⟨⟨⟨⟨⟨hk, hsid⟩, hpid⟩, haddr⟩, hep⟩, htgt⟩, _⟩, hmin⟩, hmax⟩, htw⟩, _⟩
  refine ⟨kindAllowed_eq_v4 hk, hsid, hpid, haddr, hep, htgt, ?_, ?_⟩
  · omega
  · omega

private theorem step_preserves_invariants {target : Nat} {s t : StagingState}
    (hExec : s.executionGranted = false) (hRet : s.retirements = 0)
    (hLive : ∀ sh, s.live = some sh → liveWellFormed target sh)
    (hStep : StagingStep target s t) :
    t.executionGranted = false ∧ t.retirements = 0 ∧
    (∀ sh, t.live = some sh → liveWellFormed target sh) := by
  cases hStep with
  | bind =>
    unfold bindAttempt
    split
    · exact ⟨hExec, hRet, hLive⟩
    · exact ⟨hExec, hRet, hLive⟩
  | attach =>
    unfold attachAttempt
    cases hb : s.bound with
    | none => exact ⟨hExec, hRet, hLive⟩
    | some pair =>
      rcases pair with ⟨ba, bb⟩
      dsimp only
      split
      · rename_i hok
        simp only [Bool.and_eq_true, beq_iff_eq] at hok
        rcases hok with ⟨⟨hva, _⟩, ⟨⟨⟨hvb, _⟩, hep⟩, hsem⟩⟩
        have fa := slotValid_facts hva
        have fb := slotValid_facts hvb
        refine ⟨hExec, hRet, ?_⟩
        intro sh hsh
        injection hsh with hEq
        subst hEq
        rcases fa with ⟨ka, _, pa, aa, ea, ta, mina, maxa⟩
        rcases fb with ⟨kb, _, pb, ab, eb, tb, minb, maxb⟩
        refine ⟨ka, kb, ?_, ?_, ?_, ?_, pa, pb, aa, ab, ea, eb, ta, tb, hsem, mina, maxa, minb, maxb⟩
        · rw [ka]; decide
        · rw [kb]; decide
        · rw [ka]; decide
        · rw [kb]; decide
      · exact ⟨hExec, hRet, hLive⟩

private theorem reach_invariants {target : Nat} {st : StagingState}
    (h : ReachStaging target st) :
    st.executionGranted = false ∧ st.retirements = 0 ∧
    (∀ sh, st.live = some sh → liveWellFormed target sh) := by
  induction h with
  | init =>
    refine ⟨rfl, rfl, ?_⟩
    intro sh hsh
    cases hsh
  | step _ hstep ih =>
    exact step_preserves_invariants ih.1 ih.2.1 ih.2.2 hstep

private theorem attach_reject_slotB {target : Nat} {st : StagingState} {ua ub : SlotEntry}
    (hBadB : slotValidBool 1 ua.epoch target ub = false) :
    (attachAttempt target st ua ub).live = st.live ∧
    (attachAttempt target st ua ub).executionGranted = st.executionGranted ∧
    (attachAttempt target st ua ub).retirements = st.retirements := by
  unfold attachAttempt
  cases st.bound with
  | none => exact ⟨rfl, rfl, rfl⟩
  | some pair =>
    rcases pair with ⟨ba, bb⟩
    simp [hBadB]

private theorem reversed_order_rejected {target : Nat} {a b : SlotEntry}
    (ha0 : a.slotId = 0) (_ : a.programId = 1) (_ : a.slotAddr = 0)
    (hb1 : b.slotId = 1) (_ : b.programId = 2) (_ : b.slotAddr = 4096) :
    dualValidBool target b a = false := by
  unfold dualValidBool slotValidBool
  simp [ha0, hb1]

private theorem non_v4_kind_rejected {target : Nat} {st : StagingState} {a b : SlotEntry}
    (hk : a.kind = CommitKind.r5 ∨ b.kind = CommitKind.r5 ∨
          a.kind = CommitKind.legacy ∨ b.kind = CommitKind.legacy) :
    bindAttempt target st a b = st ∧ attachAttempt target st a b = st := by
  have hkFalse : kindAllowed a.kind = false ∨ kindAllowed b.kind = false := by
    rcases hk with h | h | h | h
    · left; simp [kindAllowed, h]
    · right; simp [kindAllowed, h]
    · left; simp [kindAllowed, h]
    · right; simp [kindAllowed, h]
  constructor
  · unfold bindAttempt dualValidBool slotValidBool
    rcases hkFalse with h | h <;> simp [h]
  · unfold attachAttempt slotValidBool
    cases st.bound with
    | none => rfl
    | some pair =>
      rcases pair with ⟨ba, bb⟩
      rcases hkFalse with h | h <;> simp [h]

private theorem uploadMatchesPin_refl (e : SlotEntry) : uploadMatchesPinBool e e = true := by
  unfold uploadMatchesPinBool
  simp

private theorem readback_exact {target : Nat} {st : StagingState} {a b : SlotEntry}
    (h : dualValidBool target a b = true) :
    let st1 := bindAttempt target st a b
    let st2 := attachAttempt target st1 a b
    readShadow st2 ⟨0, by omega⟩ = some a ∧ readShadow st2 ⟨1, by omega⟩ = some b := by
  have hd := h
  unfold dualValidBool at hd
  simp only [Bool.and_eq_true, beq_iff_eq] at hd
  rcases hd with ⟨⟨⟨hep, hsem⟩, hva⟩, hvb⟩
  have hpa : uploadMatchesPinBool a a = true := uploadMatchesPin_refl a
  have hpb : uploadMatchesPinBool b b = true := uploadMatchesPin_refl b
  dsimp only
  simp only [bindAttempt, h, ↓reduceIte, attachAttempt, hva, hvb, hpa, hpb,
             Bool.true_and, Bool.and_true]
  simp [hep, hsem, readShadow]

private def witnessCounts : Counts := ⟨1, 1, 0, 1, 0, 0⟩

private def witnessSlot (slotId pcSalt : Nat) : SlotEntry :=
  { slotId := slotId
    programId := slotId + 1
    slotAddr := 4096 * slotId
    epoch := 42
    targetHash := 7
    tableHash := 100 + slotId
    progressHash := 200 + slotId
    tableWords := words witnessCounts
    policyBytes := 512
    textBytes := 256
    semanticId := 999
    pcWindowSalt := pcSalt
    kind := CommitKind.v4
    counts := witnessCounts
    validTable := true }

private theorem concern_a_shifted_pc_witness :
    ∃ target a b,
      a.pcWindowSalt ≠ b.pcWindowSalt ∧
      dualValidBool target a b = true ∧
      let st1 := bindAttempt target initStaging a b
      let st2 := attachAttempt target st1 a b
      readShadow st2 ⟨0, by omega⟩ = some a ∧ readShadow st2 ⟨1, by omega⟩ = some b := by
  refine ⟨7, witnessSlot 0 0, witnessSlot 1 64, by decide, ?_, ?_⟩
  · decide
  · exact readback_exact (by decide)

theorem v4_dual_slot_obligations : DualSlotObligations := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, concern_a_shifted_pc_witness⟩
  · intro target st h
    have inv := reach_invariants h
    exact ⟨inv.1, inv.2.1⟩
  · intro target st sh h hsh
    exact (reach_invariants h).2.2 sh hsh
  · intro target st ua ub hBadB
    exact attach_reject_slotB hBadB
  · intro target a b ha0 ha1 ha2 hb0 hb1 hb2
    exact reversed_order_rejected ha0 ha1 ha2 hb0 hb1 hb2
  · intro target st a b hk
    exact non_v4_kind_rejected hk
  · intro target st a b h
    exact readback_exact h

#print axioms v4_dual_slot_obligations

end CU.V4DualSlot
