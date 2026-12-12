import Init

/-! T002 r3. One pending selector per Context. The abstract key includes the program,
owner, phase, chain incarnation, operand, parent PC and granted destination. Matching
is an input obligation of the implementation, not a proof of its RTL comparators. -/
namespace CU.OperationSelection

inductive Edge (α : Type) where
  | select (key : α)
  | present (key : α) (e2 ready : Bool)
  | redirect

/-- Result is (pending, accepted receipt, rejected). A redirect does not retract receipts. -/
def step {α : Type} [DecidableEq α] (pending : Option α) (edge : Edge α) :
    Option α × Option α × Bool :=
  match edge with
  | .select k => if pending.isSome then (pending, none, true) else (some k, none, false)
  | .present k e2 ready =>
      if pending = some k then
        if e2 && ready then (none, pending, false) else (pending, none, false)
      else (pending, none, true)
  | .redirect => (none, none, false)

variable {α : Type} [DecidableEq α]

theorem only_matched_e2 (p : Option α) (e : Edge α) (k : α) :
    (step p e).2.1 = some k ↔ p = some k ∧ e = .present k true true := by
  cases e with
  | select j => cases p <;> simp [step]
  | redirect => simp [step]
  | present j a b =>
    by_cases h : p = some j
    · subst p; cases a <;> cases b <;> simp [step]
    · cases a <;> cases b <;> simp [step, h] <;> grind

theorem stalled (k : α) (e2 ready : Bool) (h : (e2 && ready) = false) :
    step (some k) (.present k e2 ready) = (some k, none, false) := by
  simp [step, h]

theorem cannot_overwrite (k j : α) :
    step (some k) (.select j) = (some k, none, true) := by simp [step]

theorem no_second_receipt (k j : α) (e2 ready : Bool) :
    step (step (some k) (.present k true true)).1 (.present j e2 ready) = (none, none, true) := by
  simp [step]

theorem bound_index (rows index : Nat) (limit : rows ≤ 32) (valid : index < rows) :
    index < 2^5 ∧ index % 2^5 = index := by omega

#print axioms only_matched_e2
#print axioms stalled
#print axioms cannot_overwrite
#print axioms no_second_receipt
#print axioms bound_index
end CU.OperationSelection
