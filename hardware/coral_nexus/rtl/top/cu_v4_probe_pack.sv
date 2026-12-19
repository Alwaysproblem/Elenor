// V4-08: purely combinational read-only §6 probe classifier leaf for one physical PE block
// and its instance's 10 canonical stall bits (cu_v4_control_and_probe.yaml).
// Zero clock, zero state, zero functional fanout.
module cu_v4_probe_pack (
  input  wire       pe_valid_i,
  input  wire       pe_flush_i,
  input  wire       pe_cancel_i,
  input  wire       pe_bf16_i,
  input  wire       pe_mask_nz_i,
  input  wire       pe_preload_i,
  input  wire       st_no_parent_i,
  input  wire       st_missing_row_i,
  input  wire       st_am_seed_i,
  input  wire       st_issue_i,
  input  wire       st_rs_rob_i,
  input  wire       st_return_i,
  input  wire       st_vrf_lsu_i,
  input  wire       st_bank_i,
  input  wire       st_mfe_i,
  input  wire       st_credit_i,
  output wire       effective_work_o,
  output wire       source_delivery_preload_o,
  output wire       source_delivery_vrf_o,
  output wire       diag_zero_or_cancel_o,
  output wire [9:0] stall_bits_o,
  output wire       any_stall_o
);
  assign effective_work_o = pe_valid_i && !pe_flush_i && !pe_cancel_i &&
                            pe_bf16_i && pe_mask_nz_i;
  assign source_delivery_preload_o = effective_work_o && pe_preload_i;
  assign source_delivery_vrf_o = effective_work_o && !pe_preload_i;
  assign diag_zero_or_cancel_o = pe_valid_i && !effective_work_o;
  assign stall_bits_o = {
    st_credit_i,
    st_mfe_i,
    st_bank_i,
    st_vrf_lsu_i,
    st_return_i,
    st_rs_rob_i,
    st_issue_i,
    st_am_seed_i,
    st_missing_row_i,
    st_no_parent_i
  };
  assign any_stall_o = |stall_bits_o;
endmodule
