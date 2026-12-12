import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  mask_i : Nat
  armed_i : Nat
  bound_i : Nat
  accept_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("mask_i", Val.mk 4 i.mask_i), ("armed_i", Val.mk 1 i.armed_i),
   ("bound_i", Val.mk 1 i.bound_i), ("accept_i", Val.mk 1 i.accept_i)]

def suite : List (List In) := []

-- A parent has exactly one authorized destination. Readiness is not authority:
-- E1 and a stalled E2 can see the route, but neither may consume the declaration.
def observe (i : In) : List (String × Val) :=
  let members := (List.range 4).filter (fun id => i.mask_i.testBit id)
  let valid := members.length = 1 ∧ i.armed_i = 1 ∧ i.bound_i = 1
  [("route_o", Val.mk 4 (if valid then i.mask_i else 0)),
   ("consume_o", Val.mk 1 (if valid then i.accept_i else 0)),
   ("reject_o", Val.mk 1 (if valid then 0 else i.accept_i))]

def spec : Design Unit In := {name := "cu_route_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
