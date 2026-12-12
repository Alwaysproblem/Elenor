import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  free_i : Nat
  two_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("free_i", Val.mk 4 i.free_i), ("two_i", Val.mk 1 i.two_i)]

def suite : List (List In) := []

-- Pick the first k available physical instances in numeric order, or none.
-- Request authorization and temporal lifetime belong to the parent FSM.
def observe (i : In) : List (String × Val) :=
  let ids := (List.range 4).filter (fun id => i.free_i.testBit id)
  let count := 1 + i.two_i % 2
  let chosen := if count ≤ ids.length then ids.take count else []
  let mask (slot : Nat) := ((chosen[slot]?).map (fun index => 2 ^ index)).getD 0
  [("slot0_o", Val.mk 4 (mask 0)), ("slot1_o", Val.mk 4 (mask 1))]

def spec : Design Unit In := {name := "vme_phase_select", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
