import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  exec_session_i : Nat
  transport_only_i : Nat
  invalidate_i : Nat
  legacy_eligible_i : Nat
  slot_identity_match_i : Nat
  slot_tables_live_i : Nat
  program_ready_i : Nat
  task_setup_ready_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("exec_session_i", Val.mk 1 i.exec_session_i), ("transport_only_i", Val.mk 1 i.transport_only_i),
   ("invalidate_i", Val.mk 1 i.invalidate_i), ("legacy_eligible_i", Val.mk 1 i.legacy_eligible_i),
   ("slot_identity_match_i", Val.mk 1 i.slot_identity_match_i), ("slot_tables_live_i", Val.mk 1 i.slot_tables_live_i),
   ("program_ready_i", Val.mk 1 i.program_ready_i), ("task_setup_ready_i", Val.mk 1 i.task_setup_ready_i)]

def suite : List (List In) := []
private def on (n : Nat) := n % 2 == 1

-- This is a decision table, not an assertion that the upstream facts are trustworthy.
-- Rows: invalidate/transport -> neither; exec -> CU or neither; otherwise -> legacy or neither.
def observe (i : In) : List (String × Val) :=
  let decision : Bool × Bool :=
    if on i.invalidate_i || on i.transport_only_i then (false, false)
    else if on i.exec_session_i then
      (on i.slot_identity_match_i && on i.slot_tables_live_i && on i.program_ready_i && on i.task_setup_ready_i, false)
    else (false, on i.legacy_eligible_i)
  [("cu_entry_o", Val.mk 1 decision.1.toNat), ("legacy_entry_o", Val.mk 1 decision.2.toNat)]

def spec : Design Unit In := {name := "cu_entry_class_gate", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
