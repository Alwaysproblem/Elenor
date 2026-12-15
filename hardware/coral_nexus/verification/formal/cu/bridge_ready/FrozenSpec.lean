import SpecIR.Machine

/- Normal and cancellation paths must never acknowledge a different DBus beat.
   The six exact identity comparisons are independent atoms of the projection.
   The sequential producer of the saved beat is outside this combinational theorem. -/
namespace SpecIR.Gen

structure In where
  responding : Nat
  valid : Nat
  same_slot : Nat
  same_generation : Nat
  same_sequence : Nat
  same_subop : Nat
  same_address : Nat
  same_direction : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("responding", Val.mk 1 i.responding),
   ("valid", Val.mk 1 i.valid),
   ("same_slot", Val.mk 1 i.same_slot),
   ("same_generation", Val.mk 1 i.same_generation),
   ("same_sequence", Val.mk 1 i.same_sequence),
   ("same_subop", Val.mk 1 i.same_subop),
   ("same_address", Val.mk 1 i.same_address),
   ("same_direction", Val.mk 1 i.same_direction)]

def suite : List (List In) := []

def observe (i : In) : List (String × Val) :=
  let owned := i.same_slot = 1 ∧ i.same_generation = 1 ∧ i.same_sequence = 1 ∧ i.same_subop = 1
  let beat := i.same_address = 1 ∧ i.same_direction = 1
  [("ready", Val.mk 1 (if i.valid = 1 ∧ i.responding = 1 ∧ owned ∧ beat then 1 else 0))]

def spec : Design Unit In := {name := "cu_bridge_ready", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
