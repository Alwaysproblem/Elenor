import SpecIR.Machine
namespace SpecIR.Gen

-- One decoded OUTPUT_READY for the selected Context. The caller supplies the
-- live slot, generations, two phase bits and the ledger's consumed WAITs.
-- This leaf does not prove that upstream event producers tell the truth.
structure In where
  current_i : Nat
  issue_gen_i : Nat
  owner_gen_i : Nat
  phases_i : Nat
  output_mask_i : Nat
  consumed_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("current_i", Val.mk 1 i.current_i), ("issue_gen_i", Val.mk 16 i.issue_gen_i),
   ("owner_gen_i", Val.mk 16 i.owner_gen_i), ("phases_i", Val.mk 2 i.phases_i),
   ("output_mask_i", Val.mk 32 i.output_mask_i), ("consumed_i", Val.mk 32 i.consumed_i)]

def suite : List (List In) := []

-- Only the state after INPUT_RELEASED and before OUTPUT_READY can publish.
-- Every required event must be a member of the successful WAIT set. Other
-- events cannot redeem a missing member, even with the same population count.
def eligible (i : In) : Bool :=
  let required := BitVec.ofNat 32 i.output_mask_i
  let settled := BitVec.ofNat 32 i.consumed_i
  decide (i.current_i = 1 ∧ i.issue_gen_i = i.owner_gen_i ∧ i.phases_i = 1 ∧
    required &&& settled = required)

def observe (i : In) : List (String × Val) :=
  [("publish_o", Val.mk 1 (eligible i).toNat)]

def spec : Design Unit In := {name := "cu_output_release", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}

example : eligible ⟨1, 7, 7, 1, 2147483649, 2147483651⟩ = true := by decide
example : eligible ⟨1, 7, 7, 1, 2147483649, 3⟩ = false := by decide
example : eligible ⟨1, 6, 7, 1, 0, 0⟩ = false := by decide
example : eligible ⟨1, 7, 7, 3, 0, 0⟩ = false := by decide
end SpecIR.Gen
