import SpecIR.Machine
namespace SpecIR.Gen
structure In where
  base_i : Nat
  span_i : Nat
  offset_i : Nat
  length_i : Nat
  extent_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("base_i",Val.mk 32 i.base_i),("span_i",Val.mk 32 i.span_i),("offset_i",Val.mk 32 i.offset_i),
   ("length_i",Val.mk 32 i.length_i),("extent_i",Val.mk 33 i.extent_i)]
def suite : List (List In) := []

-- Half-open interval definition on unbounded natural numbers, not modular RV32 arithmetic.
def permitted (b s x n lim : Nat) : Prop := n ≠ 0 ∧ b ≤ x ∧ x+n ≤ b+s ∧ b+s ≤ lim ∧ lim ≤ 2^32
instance (b s x n lim : Nat) : Decidable (permitted b s x n lim) := by unfold permitted; infer_instance

def observe (i : In) : List (String × Val) :=
  [("inside_o",Val.mk 1 (decide (permitted i.base_i i.span_i i.offset_i i.length_i i.extent_i)).toNat)]
def spec : Design Unit In := {name := "cu_move_span", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
