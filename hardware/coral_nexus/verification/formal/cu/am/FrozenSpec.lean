import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  live_i : Nat
  same_i : Nat
  seeded_i : Nat
  accumulated_i : Nat
  draining_i : Nat
  pending_i : Nat
  output_done_i : Nat
  release_i : Nat
  kill_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("live_i", Val.mk 1 i.live_i), ("same_i", Val.mk 1 i.same_i),
   ("seeded_i", Val.mk 1 i.seeded_i), ("accumulated_i", Val.mk 1 i.accumulated_i),
   ("draining_i", Val.mk 1 i.draining_i), ("pending_i", Val.mk 1 i.pending_i),
   ("output_done_i", Val.mk 1 i.output_done_i), ("release_i", Val.mk 1 i.release_i),
   ("kill_i", Val.mk 1 i.kill_i)]

def suite : List (List In) := []

-- No PE-wide empty condition. Only this chain's accepted but uncommitted
-- writes block its first read. Closing issue does not release storage.
def observe (i : In) : List (String × Val) :=
  let openForIssue := i.kill_i = 0
  let owned := openForIssue ∧ i.live_i = 1 ∧ i.same_i = 1 ∧ i.seeded_i = 1
  let readable := i.accumulated_i = 1 ∧ i.pending_i = 0 ∧ i.output_done_i = 0
  let settled := i.pending_i = 0 ∧ i.output_done_i = 1 ∧ i.release_i = 1
  [("seed_o", Val.mk 1 (if openForIssue ∧ i.live_i = 0 then 1 else 0)),
   ("mac_o", Val.mk 1 (if owned ∧ i.draining_i = 0 then 1 else 0)),
   ("drain_o", Val.mk 1 (if owned ∧ readable then 1 else 0)),
   ("free_o", Val.mk 1 (if i.live_i = 1 ∧ settled then 1 else 0))]

def spec : Design Unit In := {name := "cu_am_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
