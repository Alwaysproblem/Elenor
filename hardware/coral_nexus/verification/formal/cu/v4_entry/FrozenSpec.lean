import SpecIR.Machine
namespace SpecIR.Gen

structure In where
  exec_session_i : Nat
  transport_only_i : Nat
  invalidate_i : Nat
  legacy_eligible_i : Nat
  slot_identity_match_i : Nat
  table_complete_i : Nat
  table_struct_ok_i : Nat
  unwired_cap_i : Nat
  program_ready_i : Nat
  w1_ticket_ready_i : Nat
  frame_gen_match_i : Nat
  bindings_sp_ok_i : Nat
  deriving Repr, Inhabited

def renderIn (i : In) : List (String × Val) :=
  [("exec_session_i", Val.mk 1 i.exec_session_i),
   ("transport_only_i", Val.mk 1 i.transport_only_i),
   ("invalidate_i", Val.mk 1 i.invalidate_i),
   ("legacy_eligible_i", Val.mk 1 i.legacy_eligible_i),
   ("slot_identity_match_i", Val.mk 1 i.slot_identity_match_i),
   ("table_complete_i", Val.mk 1 i.table_complete_i),
   ("table_struct_ok_i", Val.mk 1 i.table_struct_ok_i),
   ("unwired_cap_i", Val.mk 1 i.unwired_cap_i),
   ("program_ready_i", Val.mk 1 i.program_ready_i),
   ("w1_ticket_ready_i", Val.mk 1 i.w1_ticket_ready_i),
   ("frame_gen_match_i", Val.mk 1 i.frame_gen_match_i),
   ("bindings_sp_ok_i", Val.mk 1 i.bindings_sp_ok_i)]

def suite : List (List In) := []
private def on (n : Nat) := n % 2 == 1

-- V4-07 decision table for one resolved Task/slot pair.
-- slot_supported_o requires exec_session, complete & structurally valid table, and no unwired cap.
-- cu_entry_o additionally requires enabled (!transport_only && !invalidate), identity, ready, W1, gen, sp.
-- legacy_entry_o requires enabled && !exec_session && legacy_eligible (no silent downgrade).
def observe (i : In) : List (String × Val) :=
  let enabled : Bool := !on i.transport_only_i && !on i.invalidate_i
  let supported : Bool :=
    on i.exec_session_i && on i.table_complete_i && on i.table_struct_ok_i && !on i.unwired_cap_i
  let cu : Bool :=
    enabled && supported && on i.slot_identity_match_i && on i.program_ready_i &&
    on i.w1_ticket_ready_i && on i.frame_gen_match_i && on i.bindings_sp_ok_i
  let legacy : Bool := enabled && !on i.exec_session_i && on i.legacy_eligible_i
  [("slot_supported_o", Val.mk 1 supported.toNat),
   ("cu_entry_o", Val.mk 1 cu.toNat),
   ("legacy_entry_o", Val.mk 1 legacy.toNat)]

def spec : Design Unit In :=
  {name := "cu_v4_entry_gate", renderIn, machine := {init := (), step := fun _ _ => (), out := fun _ => observe}}
end SpecIR.Gen
