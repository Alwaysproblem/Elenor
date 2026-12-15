import FlightSpec

namespace CuBridge

theorem balance {s : Stage} {a b : Nat} (h : Prefix s a b) :
    a = b + outstanding s := by
  induction h with
  | reset => rfl
  | next _ step ih =>
    cases step <;> simp [outstanding] at ih ⊢ <;> omega

theorem singleFlight {s : Stage} {a b : Nat} (h : Prefix s a b) :
    b ≤ a ∧ a ≤ b + 1 := by
  have eq := balance h
  cases s <;> simp [outstanding] at eq <;> omega

theorem noSecondAccept {beat : Beat} {t : Stage} {accept reply : Nat}
    (h : Step (.issued beat) t accept reply) :
    accept = 0 ∧ (t = .issued beat ∧ reply = 0 ∨ t = .returned beat ∧ reply = 1) := by
  cases h <;> simp

theorem replyExact {a b : Beat} {i j : Nat} (h : Step (.issued a) (.returned b) i j) :
    a = b ∧ i = 0 ∧ j = 1 := by
  cases h
  exact ⟨rfl, rfl, rfl⟩

#print axioms singleFlight
#print axioms noSecondAccept
#print axioms replyExact
end CuBridge
