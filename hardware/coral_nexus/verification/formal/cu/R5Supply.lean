import Std

/- Exact numbers are prior to projection. Each record belongs to one live
   owner/phase/slot. A read is bound at the memory request, never selected
   again on the response. The response channel holds its payload on stalls.
   Native tag reuse is forbidden while that tag is outstanding. A killed
   owner drains its physical obligations separately from successful reuse. -/
namespace R5Supply

structure Read where
  owner : Nat
  epoch : Nat
  phase : Nat
  slot : Nat
  route : Nat
  block : Nat
  incarnation : Nat
  sliceIdx : Nat
  side : Nat
  row : Nat
  beat : Nat
  token : Nat
  deriving DecidableEq

def handoff (held returned : Read) (authorized ready killed : Bool) : Option Read :=
  if authorized && ready && !killed && decide (held = returned) then some held else none

theorem captured {a b ready ok killed r} (h : handoff a b ok ready killed = some r) :
    a = r ∧ b = r ∧ ready = true ∧ ok = true ∧ killed = false := by
  simp [handoff] at h
  rcases h with ⟨⟨⟨⟨ho,hr⟩,hk⟩,hab⟩,har⟩
  exact ⟨har,hab.symm.trans har,hr,ho,hk⟩

structure Lease where
  generation : Nat
  last : Option Nat
  outstanding : List Nat
  returnedLast : Bool
  deriving DecidableEq

def acknowledge (q : Lease) (tag : Nat) : Lease :=
  if tag ∈ q.outstanding then
    {q with
      outstanding := q.outstanding.erase tag
      returnedLast := q.returnedLast || q.last == some tag}
  else q

def reusable (q : Lease) : Bool := q.last.isSome && q.outstanding.isEmpty && q.returnedLast

theorem oldReturn (q : Lease) (tag : Nat) (h : tag ∉ q.outstanding) :
    acknowledge q tag = q := by simp [acknowledge,h]

theorem noBorrow {q : Lease} (h : reusable q = true) :
    q.outstanding = [] ∧ q.returnedLast = true ∧ q.last ≠ none := by
  simp [reusable] at h
  exact ⟨h.1.2,h.2,by cases e : q.last <;> simp [e] at h ⊢⟩

example : reusable (acknowledge ⟨7, some 33, [20,33], false⟩ 33) = false := by decide
example : reusable (acknowledge ⟨7, some 33, [33], false⟩ 20) = false := by decide
example : reusable (acknowledge ⟨7, some 33, [33], false⟩ 33) = true := by decide
end R5Supply
