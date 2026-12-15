import SpecIR.Machine

/- One candidate versus one older live reservation. The backing resolver supplies
   named only for two authoritative physical placements at their live generations.
   A generation mismatch is not by itself a proof of disjoint bytes. A second
   overlapping MFE is ordered even when the Core may share two read-only views.
   A malformed candidate is rejected separately at the submit boundary. -/
namespace SpecIR.Gen
structure In where
  start_i : Nat
  length_i : Nat
  old_start_i : Nat
  old_length_i : Nat
  live_i : Nat
  write_i : Nat
  old_write_i : Nat
  old_mfe_i : Nat
  named_i : Nat
  same_i : Nat
  known_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("start_i", Val.mk 32 i.start_i),
   ("length_i", Val.mk 32 i.length_i),
   ("old_start_i", Val.mk 32 i.old_start_i),
   ("old_length_i", Val.mk 32 i.old_length_i),
   ("live_i", Val.mk 1 i.live_i),
   ("write_i", Val.mk 1 i.write_i),
   ("old_write_i", Val.mk 1 i.old_write_i),
   ("old_mfe_i", Val.mk 1 i.old_mfe_i),
   ("named_i", Val.mk 1 i.named_i),
   ("same_i", Val.mk 1 i.same_i),
   ("known_i", Val.mk 1 i.known_i)]
def suite : List (List In) := []

-- Specification over mathematical half-open intervals. The exclusive 4 GiB
-- endpoint is representable; a zero or overflowing range cannot prove separation.
def apart (a n b m : Nat) : Prop :=
  n ≠ 0 ∧ m ≠ 0 ∧ a+n ≤ 2^32 ∧ b+m ≤ 2^32 ∧ (a+n ≤ b ∨ b+m ≤ a)
instance (a n b m : Nat) : Decidable (apart a n b m) := by unfold apart; infer_instance

def blocked (i : In) : Prop :=
  i.live_i ≠ 0 ∧ (i.write_i ≠ 0 ∨ i.old_write_i ≠ 0 ∨ i.old_mfe_i ≠ 0) ∧
  ¬ (i.named_i ≠ 0 ∧ (i.same_i = 0 ∨ (i.known_i ≠ 0 ∧
    apart i.start_i i.length_i i.old_start_i i.old_length_i)))
instance (i : In) : Decidable (blocked i) := by unfold blocked; infer_instance

def observe (i : In) : List (String × Val) :=
  [("hazard_o", Val.mk 1 (decide (blocked i)).toNat)]
def spec : Design Unit In := {name := "cu_interval_guard", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
