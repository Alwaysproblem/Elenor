import TerminalSpec

namespace CU.Terminal

-- The physical table may index a record by owner, event or transport
-- identity. None of those indices can be reassigned by an in-flight event.
private def apart (a b : Record) : Prop := a.key ≠ b.key ∧ a.tag ≠ b.tag

private theorem identity {e : Event} {a b : Record} (h : change e a = some b) :
    a.key = b.key ∧ a.tag = b.tag := by
  cases e <;> simp only [change] at h <;> (try split at h) <;> cases h <;> exact ⟨rfl, rfl⟩

private theorem survivor (s : List Record) (e : Event) (h : s.Pairwise apart) :
    (s.filterMap (change e)).Pairwise apart := by
  induction s with
  | nil => simp
  | cons a s ih =>
    obtain ⟨disjoint, tail⟩ := List.pairwise_cons.mp h
    rw [List.filterMap_cons]
    cases eq : change e a with
    | none => exact ih tail
    | some b =>
      refine List.pairwise_cons.mpr ⟨?_, ih tail⟩
      intro c hc
      obtain ⟨d, hd, dc⟩ := List.mem_filterMap.mp hc
      obtain ⟨k1, t1⟩ := identity eq
      obtain ⟨k2, t2⟩ := identity dc
      unfold apart
      rw [← k1, ← t1, ← k2, ← t2]
      exact disjoint d hd

private theorem reachable {n s} (h : Reach n s) :
    s.Pairwise apart ∧ s.length ≤ 2*n+6 := by
  induction h with
  | reset => simp
  | @next s e _ ih =>
    have keep : (s.filterMap (change e)).Pairwise apart ∧
        (s.filterMap (change e)).length ≤ 2*n+6 :=
      ⟨survivor s e ih.1, Nat.le_trans (List.length_filterMap_le (change e) s) ih.2⟩
    cases e with
    | reserve k t =>
      simp only [step]
      split
      · next bound =>
          refine ⟨List.pairwise_cons.mpr ⟨?_, ih.1⟩, bound.1⟩
          intro r hr
          obtain ⟨hk, ht⟩ := bound.2 r hr
          exact ⟨Ne.symm hk, Ne.symm ht⟩
      · exact ih
    | _ => exact keep

private theorem partition (s : List Record) : reserved s + occupied s = s.length := by
  unfold reserved occupied
  induction s with
  | nil => simp
  | cons r s ih =>
    cases h : r.stored <;> simp [h] <;> omega

theorem isolated : Obligations := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · intro n s h
    refine ⟨partition s, ?_⟩
    intro tasks bound
    rw [partition]
    have cap := (reachable h).2
    omega
  · exact fun _ _ h => (reachable h).1
  · intro r k t ok mismatch
    simp only [change]
    split
    · next exactKey =>
        obtain ⟨hk, ht, hs⟩ := exactKey
        simp [hk, ht, hs] at mismatch
    · rfl
  · intro r k h
    cases hs : r.stored <;> simp [change, hs] at h ⊢ <;> exact h
  · intro r o h
    simp [change, h]
  · intro r h ok
    simp [change, h]
  · intro r; rfl
  · intro t u h
    unfold nextTag at h
    split at h
    · cases h
      rw [BitVec.toNat_add]
      change t.toNat < (t.toNat + 1) % 2^32
      omega
    · contradiction
  · decide +kernel

#print axioms isolated
end CU.Terminal
