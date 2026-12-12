import CapacityReview

/-! T002 R4. The shared resource bounds are contract obligations. They do not
assert that a given RTL schedule admits both Tasks or obtains any MAC overlap. -/
namespace CU.QuadReview
open CU.CapacityReview

/-- The second atomic pair is possible exactly when two instances remain free.
The first grant is not adjusted to help the second Task. -/
theorem pair_after_pair (n : Nat) (first : 2 ≤ n) :
    let a := grant 2 2 n 2
    let b := grant 2 2 (n - a) 2
    a = 2 ∧ (b = 2 ↔ n ≥ 4) ∧ (n < 4 → b = 0) := by
  simp [grant, first]
  omega

theorem cannot_borrow_third (reserved free : Nat) : grant 2 reserved free 3 = 0 := by
  simp [grant]

/-- No assumed assignment of a particular pair to a particular Context.
If the grant map is injective on both pairs, it covers the whole physical pool. -/
theorem full_cover (a b c d : Fin 4) (ab : a ≠ b) (ac : a ≠ c) (ad : a ≠ d)
    (bc : b ≠ c) (bd : b ≠ d) (cd : c ≠ d) (i : Fin 4) :
    i = a ∨ i = b ∨ i = c ∨ i = d := by omega

/-- Address, count and mask are different domains. With a 2-bit counter full
looks like empty. The terminal store has an analogous 4-bit overflow. -/
theorem saturated_domains (i : Fin 4) (n t : Nat) (hn : n ≤ 4) (ht : t ≤ 16) :
    i.val < 2^2 ∧ n < 2^3 ∧ t < 2^5 ∧ 4 % 2^2 = 0 ∧ 16 % 2^4 = 0 ∧
    (2^4 - 1 : Nat) < 2^4 := by omega

/-- Eight chain obligations coexist with two read, write, phase and task
obligations each. In-flight reservations count before the first response. -/
theorem exact_pool (chains reads writes phases tasks : Nat) (hc : chains ≤ 8)
    (hr : reads ≤ 2) (hw : writes ≤ 2) (hp : phases ≤ 2) (ht : tasks ≤ 2) :
    chains + reads + writes + phases + tasks ≤ 16 ∧ ¬ (8 + 2 + 2 + 2 + 2 ≤ 15) := by
  exact ⟨terminal_capacity 4 2 _ _ _ _ _ hc hr hw hp ht, one_fewer_terminal_is_insufficient 4⟩

/-- Linearization of dense capture uses all four rows even on idle edges.
A legal 32-bit edge does not imply a 32-bit record offset. -/
theorem dense_rows (e f : Nat) (i j : Fin 4) (last : e < 2^32) :
    (4*e + i.val = 4*f + j.val ↔ e = f ∧ i = j) ∧ 4*e + i.val < 2^34 := by omega

#print axioms pair_after_pair
#print axioms cannot_borrow_third
#print axioms full_cover
#print axioms saturated_domains
#print axioms exact_pool
#print axioms dense_rows
end CU.QuadReview
