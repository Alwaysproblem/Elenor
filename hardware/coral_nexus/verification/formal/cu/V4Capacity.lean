import V4Spec

/-! V4-02 proofs discharging CU.V4.Obligations plus width/boundary, Ex5/6-chain fit,
    and N=3 MATRIX_LAST_USE peer-unblock witnesses. Zero sorry/admit; standard axioms only. -/
namespace CU.V4
open CU.CapacityReview

theorem independent_slots (a b : Fin 2) (i j : Fin 1501)
    (same : a.val * 1501 + i.val = b.val * 1501 + j.val) : a = b ∧ i = j := by
  omega

theorem distinct_source_locks (Owner : Type) (a b : SourceLockKey Owner)
    (same : sourceKey a = sourceKey b) : a = b := by
  cases a
  cases b
  simp only [sourceKey, Prod.mk.injEq, List.cons.injEq, and_true, ← Fin.ext_iff] at same
  obtain ⟨h1, h2, h3, h4, h5, h6, h7, h8⟩ := same
  subst h1; subst h2; subst h3; subst h4; subst h5; subst h6; subst h7; subst h8
  rfl

theorem first_group_alternates (fg slice : Nat) :
    groupOf fg slice < 2 ∧ groupOf fg slice ≠ groupOf fg (slice + 1) := by
  unfold groupOf
  omega

theorem distinct_group_keys (Owner : Type) (a b : GroupKey Owner)
    (same : groupTuple a = groupTuple b) : a = b := by
  cases a
  cases b
  simp only [groupTuple, Prod.mk.injEq, List.cons.injEq, and_true, ← Fin.ext_iff] at same
  obtain ⟨h1, h2, h3, h4, h5⟩ := same
  subst h1; subst h2; subst h3; subst h4; subst h5
  rfl

theorem n1_unique_parent_window (a b : ParentWindow) (phase step pc : Nat)
    (disj : disjointSamePhaseStep a b)
    (ha : windowContains a phase step pc)
    (hb : windowContains b phase step pc) : False := by
  obtain ⟨hap, has, hal, har⟩ := ha
  obtain ⟨hbp, hbs, hbl, hbr⟩ := hb
  have hp : a.phase = b.phase := hap.trans hbp.symm
  have hs : a.step = b.step := has.trans hbs.symm
  have hd := disj hp hs
  omega

theorem settled_advance (g g' : Word) (unsettled : Nat)
    (accepted : reuse g unsettled = some g') : unsettled = 0 ∧ g.val < g'.val := by
  unfold reuse nextGeneration at accepted
  split at accepted
  · split at accepted
    · cases accepted
      exact ⟨by assumption, Nat.lt_succ_self _⟩
    · contradiction
  · contradiction

theorem no_silent_wrap (unsettled : Nat) : reuse ⟨2 ^ 64 - 1, by decide⟩ unsettled = none := by
  by_cases h : unsettled = 0 <;> simp [reuse, nextGeneration, h]

theorem applyLastUse_monotone_pairs (s : SlotTicket) (gen phase : Nat) :
    slotPairs (applyLastUse s gen phase) ≤ slotPairs s := by
  unfold applyLastUse slotPairs
  split <;> simp

theorem applyLastUse_monotone_terminals (s : SlotTicket) (gen phase : Nat) :
    slotTerminals (applyLastUse s gen phase) ≤ slotTerminals s := by
  unfold applyLastUse slotTerminals
  split <;> by_cases ho : s.occupied = true <;> simp [ho] <;> omega

theorem applyLastUse_nonfinal_noop (s : SlotTicket) (gen phase : Nat)
    (hne : phase ≠ s.finalPhase) : applyLastUse s gen phase = s := by
  unfold applyLastUse
  have hbeq : (phase == s.finalPhase) = false := beq_false_of_ne hne
  simp [hbeq]

theorem applyLastUse_stale_gen_noop (s : SlotTicket) (gen phase : Nat)
    (hne : gen ≠ s.generation) : applyLastUse s gen phase = s := by
  unfold applyLastUse
  have hbeq : (gen == s.generation) = false := beq_false_of_ne hne
  simp [hbeq]

theorem applyLastUse_idempotent (s : SlotTicket) (gen phase : Nat) :
    applyLastUse (applyLastUse s gen phase) gen phase = applyLastUse s gen phase := by
  unfold applyLastUse
  by_cases h : (s.occupied && decide (s.activePairs > 0) && (gen == s.generation) &&
      (phase == s.finalPhase) && !s.lastUseLocked) = true
  · simp [h]
  · simp [h]

theorem always_legal {cap : Nat} {s : Ledger} (trace : Reach cap s) : Legal cap s := by
  induction trace with
  | reset => simp [Legal]
  | @step s t _ bound ih =>
    obtain ⟨hc, ha, hi⟩ := bound
    exact reserve_before_issue _ _ _ _ _ ih hc ha (by omega)

theorem w1_conservation {n : Nat} (hn4 : n ≤ 4) {st : W1State}
    (reach : ReachW1 n st) : w1Safe n st := by
  induction reach with
  | init =>
    simp [w1Safe, totalPairs, totalTerminals, slotPairs, slotTerminals, initW1, emptySlot]
  | @step a b _ tr ih =>
    obtain ⟨hp, ht, _⟩ := ih
    cases tr with
    | admit0 _ _ hsumP hsumT =>
      unfold w1Safe totalPairs totalTerminals slotPairs slotTerminals at *
      dsimp at *
      omega
    | admit1 _ _ hsumP hsumT =>
      unfold w1Safe totalPairs totalTerminals slotPairs slotTerminals at *
      dsimp at *
      omega
    | lastUse0 =>
      rename_i gen phase
      have mp := applyLastUse_monotone_pairs a.slot0 gen phase
      have mt := applyLastUse_monotone_terminals a.slot0 gen phase
      unfold w1Safe totalPairs totalTerminals at *
      dsimp at *
      omega
    | lastUse1 =>
      rename_i gen phase
      have mp := applyLastUse_monotone_pairs a.slot1 gen phase
      have mt := applyLastUse_monotone_terminals a.slot1 gen phase
      unfold w1Safe totalPairs totalTerminals at *
      dsimp at *
      omega
    | retireOrCancel0 =>
      unfold w1Safe totalPairs totalTerminals slotPairs slotTerminals clearSlot emptySlot at *
      dsimp at *
      omega
    | retireOrCancel1 =>
      unfold w1Safe totalPairs totalTerminals slotPairs slotTerminals clearSlot emptySlot at *
      dsimp at *
      omega

theorem review : Obligations := by
  refine ⟨?_, independent_slots, distinct_source_locks, first_group_alternates,
    distinct_group_keys, n1_unique_parent_window, settled_advance, ?_, ?_, ?_,
    applyLastUse_nonfinal_noop, applyLastUse_idempotent, applyLastUse_stale_gen_noop⟩
  · intro c policy text ok
    unfold fits shape at ok
    unfold words
    omega
  · intro n _ hn4 s trace
    have safe := always_legal trace
    unfold Legal at safe
    omega
  · intro delivered le
    dsimp [advance, tick, safeStep]
    omega
  · intro _ _ hn4 st reach
    exact w1_conservation hn4 reach

/-- Distinct width and saturation checks for v4 (1501 < 2^11, 12008 B/slot, 24016 B/2 slots). -/
theorem distinct_widths :
    2 ^ 10 ≤ 1500 ∧ 1501 < 2 ^ 11 ∧ 8 * 1501 = 12008 ∧ 2 * 12008 = 24016 ∧
    7888 + 304 = 8192 ∧ 2 * 4096 = 8192 ∧ 2 * 4 + 8 = 16 ∧ 16 < 2 ^ 5 := by
  decide

/-- Endpoint checks on all three independent size domains and all six section count caps. -/
theorem size_edges :
    let base : Counts := ⟨1, 1, 0, 1, 0, 0⟩
    fits 7888 4096 base ∧ ¬fits 7889 4096 base ∧ ¬fits 7888 4100 base ∧
    words base = 36 ∧ 8 * words base = 288 ∧
    ¬shape ⟨33, 33, 0, 1, 0, 0⟩ ∧ ¬shape ⟨1, 33, 0, 1, 0, 0⟩ ∧
    ¬shape ⟨1, 32, 33, 1, 10, 0⟩ ∧ ¬shape ⟨1, 32, 32, 33, 10, 0⟩ ∧
    ¬shape ⟨1, 32, 32, 1, 11, 0⟩ ∧ ¬shape ⟨1, 32, 32, 1, 0, 33⟩ := by
  simp [fits, shape, words]

/-- Reachable workload budget proofs: Ex1, Ex5 (VRF & local-PRELOAD), 6-chain dyn10 (S=12 distinct
    per-version locks), tight simultaneously-valid binary table (S=20), and conservative cap (S=32). -/
theorem ex5_and_six_chain_fit :
    let ex1 : Counts := ⟨2, 2, 0, 3, 0, 0⟩
    let ex5Vrf : Counts := ⟨5, 11, 12, 9, 4, 0⟩
    let ex5Pre : Counts := ⟨5, 11, 12, 9, 4, 3⟩
    let sixDyn : Counts := ⟨3, 10, 18, 3, 6, 12⟩
    let tightValid : Counts := ⟨21, 32, 32, 32, 10, 20⟩
    let worst : Counts := ⟨32, 32, 32, 32, 10, 32⟩
    shape ex1 ∧ words ex1 = 65 ∧ 8 * words ex1 = 520 ∧
    shape ex5Vrf ∧ words ex5Vrf = 428 ∧ 8 * words ex5Vrf = 3424 ∧
    shape ex5Pre ∧ words ex5Pre = 452 ∧ 8 * words ex5Pre = 3616 ∧
    shape sixDyn ∧ words sixDyn = 564 ∧ 8 * words sixDyn = 4512 ∧
    shape tightValid ∧ words tightValid = 1372 ∧ 8 * words tightValid = 10976 ∧
    shape worst ∧ words worst = 1501 ∧ 8 * words worst = 12008 := by
  simp [shape, words]

/-- N=3 MATRIX_LAST_USE peer unblock witness (Plan §4.4):
    Task A holds 2 pairs (8 terminals); Task B needing 2 pairs (8 terminals) cannot fit in 14 terminals
    (8 + 8 = 16 > 14). After A's final-phase MATRIX_LAST_USE, A retains 4 base terminals and 0 pairs,
    so B admits with 4 + 8 = 12 <= 14 terminals and 0 + 2 = 2 <= 3 pairs while A has not retired. -/
theorem n3_peer_unblocks_after_last_use :
    let stA : W1State := ⟨⟨true, 1, 2, false, false, 1⟩, emptySlot⟩
    let stMid := { stA with slot0 := applyLastUse stA.slot0 1 0 }
    let stAfter := { stA with slot0 := applyLastUse stA.slot0 1 1 }
    let stBoth : W1State := { stAfter with slot1 := ⟨true, 1, 2, false, false, 0⟩ }
    -- Before last-use, adding B (2 pairs, 8 terminals) overflows N=3 (3 pairs / 14 terminals)
    ¬(slotPairs stA.slot0 + 2 ≤ 3 ∧ slotTerminals stA.slot0 + 8 ≤ 14) ∧
    -- Ex5 Phase 0 (phase=0 != finalPhase=1) leaves A untouched
    stMid = stA ∧
    -- After Phase 1 MATRIX_LAST_USE, A is still occupied (not retired) with 0 pairs & 4 base terminals,
    -- and B admits safely under N=3 limits (2 <= 3 pairs, 12 <= 14 terminals)
    stAfter.slot0.occupied = true ∧
    slotPairs stAfter.slot0 = 0 ∧ slotTerminals stAfter.slot0 = 4 ∧
    w1Safe 3 stBoth := by
  refine ⟨by decide, rfl, by decide, by decide, by decide, ?_⟩
  unfold w1Safe totalPairs totalTerminals slotPairs slotTerminals applyLastUse
  decide

#print axioms review
#print axioms no_silent_wrap
#print axioms distinct_widths
#print axioms size_edges
#print axioms ex5_and_six_chain_fit
#print axioms n3_peer_unblocks_after_last_use

end CU.V4
