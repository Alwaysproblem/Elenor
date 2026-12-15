import SpecIR.Machine
namespace SpecIR.Gen

-- Same group and generation. final_seen includes an exact last-tag match
-- this cycle. other_refs is the remaining set after this cycle's return.
structure In where
  live_i : Nat
  kill_i : Nat
  last_pending_i : Nat
  final_seen_i : Nat
  other_refs_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("live_i", Val.mk 1 i.live_i), ("kill_i", Val.mk 1 i.kill_i),
   ("last_pending_i", Val.mk 1 i.last_pending_i), ("final_seen_i", Val.mk 1 i.final_seen_i),
   ("other_refs_i", Val.mk 1 i.other_refs_i)]
def suite : List (List In) := []

def observe (i : In) : List (String × Val) :=
  let active := i.live_i = 1 ∧ i.kill_i = 0
  let done := i.other_refs_i = 0 ∧ i.final_seen_i = 1 ∧ i.last_pending_i = 1
  [("release_o", Val.mk 1 (if active ∧ done then 1 else 0))]

def spec : Design Unit In := {name := "cu_r5_slice_release_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
