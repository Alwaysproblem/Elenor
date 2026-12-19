// V4-07: final combinational eligibility and unwired-capability gate for one resolved Task/slot pair.
// Inputs must be live facts for the SAME identity. This leaf does not derive them or start the core.
module cu_v4_entry_gate (
  input  wire exec_session_i,
  input  wire transport_only_i,
  input  wire invalidate_i,
  input  wire legacy_eligible_i,
  input  wire slot_identity_match_i,
  input  wire table_complete_i,
  input  wire table_struct_ok_i,
  input  wire unwired_cap_i,
  input  wire program_ready_i,
  input  wire w1_ticket_ready_i,
  input  wire frame_gen_match_i,
  input  wire bindings_sp_ok_i,
  output wire slot_supported_o,
  output wire cu_entry_o,
  output wire legacy_entry_o
);
  wire enabled = !transport_only_i && !invalidate_i;
  assign slot_supported_o = exec_session_i && table_complete_i &&
                            table_struct_ok_i && !unwired_cap_i;
  assign cu_entry_o = enabled && slot_supported_o && slot_identity_match_i &&
                      program_ready_i && w1_ticket_ready_i &&
                      frame_gen_match_i && bindings_sp_ok_i;
  assign legacy_entry_o = enabled && !exec_session_i && legacy_eligible_i;
endmodule
