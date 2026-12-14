import R5Spec

namespace CU.R5
open CU.CapacityReview

/-- Separate physical slots even at the last word of A and the first of B. -/
theorem independent_slots (a b : Fin 2) (i j : Fin 1191)
    (same : a.val * 1191 + i.val = b.val * 1191 + j.val) : a = b ∧ i = j := by
  omega

theorem distinct_returns (Owner : Type) (a b : ReadKey Owner) (same : key a = key b) : a = b := by
  cases a
  cases b
  simp only [key, Prod.mk.injEq, List.cons.injEq, and_true, ← Fin.ext_iff] at same
  exact ReadKey.mk.injEq .. |>.mpr same

theorem settled_advance (g g' : Word) (outstanding : Nat)
    (accepted : reuse g outstanding = some g') : outstanding = 0 ∧ g.val < g'.val := by
  unfold reuse nextGeneration at accepted
  split at accepted
  · split at accepted
    · cases accepted
      exact ⟨by assumption, Nat.lt_succ_self _⟩
    · contradiction
  · contradiction

theorem no_silent_wrap (unsettled : Nat) : reuse ⟨2^64-1, by decide⟩ unsettled = none := by
  by_cases h : unsettled = 0 <;> simp [reuse, nextGeneration, h]

/-- Unlimited sequences of simultaneous admissions, arrivals and consumptions.
    The only service assumption is that the releases were already visible. -/
theorem always_legal {cap : Nat} {s : Ledger} (trace : Reach cap s) : Legal cap s := by
  induction trace with
  | reset => simp [Legal]
  | @step s t _ bound ih =>
    obtain ⟨hc, ha, hi⟩ := bound
    exact reserve_before_issue _ _ _ _ _ ih hc ha (by omega)

theorem review : Obligations := by
  refine ⟨?_, independent_slots, distinct_returns, settled_advance, ?_, ?_⟩
  · intro c policy text ok
    unfold fits shape at ok
    unfold words
    omega
  · intro n _ nMax s trace
    have safe := always_legal trace
    unfold Legal at safe
    omega
  · intro delivered le
    dsimp [advance, tick, safeStep]
    omega

/-- Addressing the last occupied item is different from representing saturation. -/
theorem distinct_widths :
    4 % 2^2 = 0 ∧ 4 < 2^3 ∧ 16 % 2^4 = 0 ∧ 16 < 2^5 ∧
    2^10 ≤ 1190 ∧ 1191 < 2^11 ∧ 2 * 9528 = 19056 ∧
    (4 * 2^32 - 1 : Nat) < 2^34 ∧ 4 * 2^32 = 2^34 ∧ 4 * 2^32 < 2^35 := by decide

/-- Endpoint checks for each budget separately; changing one does not borrow
    space from either of the others. -/
theorem size_edges :
    let c : Counts := ⟨1,1,0,1,0⟩
    fits 7888 4096 c ∧ ¬fits 7889 4096 c ∧ ¬fits 7888 4100 c ∧
    ¬shape ⟨1,33,0,1,0⟩ ∧ ¬shape ⟨1,32,33,1,10⟩ ∧ ¬shape ⟨1,32,32,1,11⟩ := by
  simp [fits, shape]

#print axioms review
#print axioms no_silent_wrap
#print axioms distinct_widths
#print axioms size_edges
end CU.R5
