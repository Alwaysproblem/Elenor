// T004: final combinational eligibility for one resolved Task/slot pair.
// Inputs must be live facts for the SAME identity. This module does not derive them or start the core.
module cu_entry_class_gate (
  input  wire exec_session_i,
  input  wire transport_only_i,
  input  wire invalidate_i,
  input  wire legacy_eligible_i,
  input  wire slot_identity_match_i,
  input  wire slot_tables_live_i,
  input  wire program_ready_i,
  input  wire task_setup_ready_i,
  output wire cu_entry_o,
  output wire legacy_entry_o
);
  wire enabled = !transport_only_i && !invalidate_i;
  assign cu_entry_o = enabled && exec_session_i && slot_identity_match_i &&
                      slot_tables_live_i && program_ready_i && task_setup_ready_i;
  assign legacy_entry_o = enabled && !exec_session_i && legacy_eligible_i;
endmodule
