import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  valid_i : Nat
  match_i : Nat
  ready_i : Nat
  cancel_i : Nat
  selected_i : Nat
  first_i : Nat
  remaining_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("valid_i", Val.mk 1 i.valid_i), ("match_i", Val.mk 1 i.match_i),
   ("ready_i", Val.mk 1 i.ready_i), ("cancel_i", Val.mk 1 i.cancel_i),
   ("selected_i", Val.mk 1 i.selected_i), ("first_i", Val.mk 1 i.first_i),
   ("remaining_i", Val.mk 1 i.remaining_i)]

def suite : List (List In) := []

-- The endpoint needs both an authenticated child and space even during cancellation.
-- A legal offered beat is consumed once or spends one directed stall opportunity.
-- Selection and age are inputs: this is not the clocked ownership proof.
def observe (i : In) : List (String × Val) :=
  let permitted := i.match_i = 1 ∧ i.ready_i = 1
  let test := i.selected_i = 1 ∧ i.first_i = 1 ∧ i.remaining_i = 1 ∧ i.cancel_i = 0
  let offered := i.valid_i = 1 ∧ permitted
  [("ready_o", Val.mk 1 (if permitted ∧ ¬ test then 1 else 0)),
   ("fire_o", Val.mk 1 (if offered ∧ ¬ test then 1 else 0)),
   ("charge_o", Val.mk 1 (if offered ∧ test then 1 else 0))]

def spec : Design Unit In := {name := "cn_cu_drain_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
