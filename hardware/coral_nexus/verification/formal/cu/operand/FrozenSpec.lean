import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  live_i : Nat
  match_i : Nat
  valid_a0_i : Nat
  valid_a1_i : Nat
  valid_b0_i : Nat
  valid_b1_i : Nat
  last_pending_i : Nat
  kill_i : Nat
  commit_match_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("live_i", Val.mk 1 i.live_i), ("match_i", Val.mk 1 i.match_i),
   ("valid_a0_i", Val.mk 1 i.valid_a0_i), ("valid_a1_i", Val.mk 1 i.valid_a1_i),
   ("valid_b0_i", Val.mk 1 i.valid_b0_i), ("valid_b1_i", Val.mk 1 i.valid_b1_i),
   ("last_pending_i", Val.mk 1 i.last_pending_i), ("kill_i", Val.mk 1 i.kill_i),
   ("commit_match_i", Val.mk 1 i.commit_match_i)]

def suite : List (List In) := []

-- A matched TK2 needs four complete rows, regardless of how many requests
-- have been accepted. The earlier L1 read release is not a group release.
def observe (i : In) : List (String × Val) :=
  let rows := [i.valid_a0_i, i.valid_b0_i, i.valid_a1_i, i.valid_b1_i]
  let active := i.live_i = 1 ∧ i.last_pending_i = 0 ∧ i.kill_i = 0
  let last := i.live_i = 1 ∧ i.last_pending_i = 1 ∧ i.commit_match_i = 1
  [("ready_o", Val.mk 1 (if active ∧ i.match_i = 1 ∧ rows.all (· == 1) then 1 else 0)),
   ("release_o", Val.mk 1 (if last then 1 else 0))]

def spec : Design Unit In := {name := "cu_operand_gate", renderIn, machine :=
  {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
