// V4-11: pure Verilog-2005 combinational unified external/local source-lock
// authorization, ordinary-VLE bypass, response verification, last-reader
// release, and age-gated store-block leaf. Wired directly inside
// cu_v4_operand_ingress and proved by LeanHardware (check_leaf.py).
module cu_v4_source_lock_gate (
  input  wire ctx_current_i,
  input  wire req_fire_i,
  input  wire in_preload_pc_i,
  input  wire side_kind_i,
  input  wire lock_valid_i,
  input  wire lock_kind_i,
  input  wire lock_done_now_i,
  input  wire deps_met_i,
  input  wire deps_latched_i,
  input  wire lock_active_i,
  input  wire rem_nz_i,
  input  wire overlap_conflict_i,
  input  wire ext_valid_i,
  input  wire ext_waited_i,
  input  wire ext_unclaimed_i,
  input  wire ext_ver_match_i,
  input  wire ext_unclaimed_active_phase_i,
  input  wire local_row_cov_i,
  input  wire geom_win_ok_i,
  input  wire store_older_i,
  input  wire fill_fire_i,
  input  wire rem_is_one_i,
  output wire bypass_o,
  output wire req_auth_o,
  output wire req_fault_o,
  output wire rsp_auth_o,
  output wire release_o,
  output wire store_block_o
);
  wire kind_match = lock_valid_i && (side_kind_i == lock_kind_i);
  wire ext_can_cont = lock_active_i && rem_nz_i && ext_valid_i && ext_ver_match_i && deps_latched_i;
  wire ext_can_init = !lock_active_i && !lock_done_now_i && !overlap_conflict_i &&
                      ext_valid_i && ext_waited_i && ext_unclaimed_i && deps_met_i;
  wire ext_req_ok = !lock_kind_i && (ext_can_cont || ext_can_init);

  wire loc_can_cont = lock_active_i && rem_nz_i && deps_latched_i;
  wire loc_can_init = !lock_active_i && !lock_done_now_i && !overlap_conflict_i && deps_met_i;
  wire loc_req_ok = lock_kind_i && (loc_can_cont || loc_can_init);

  wire req_ok = kind_match && geom_win_ok_i && (ext_req_ok || loc_req_ok);

  assign bypass_o      = req_fire_i && ctx_current_i && !in_preload_pc_i;
  assign req_auth_o    = req_fire_i && ctx_current_i && in_preload_pc_i && req_ok;
  assign req_fault_o   = req_fire_i && ctx_current_i && in_preload_pc_i && !req_ok;
  assign rsp_auth_o    = ctx_current_i && kind_match && lock_active_i && rem_nz_i &&
                         deps_latched_i &&
                         (!lock_kind_i ? (ext_valid_i && ext_ver_match_i) : local_row_cov_i);
  assign release_o     = fill_fire_i && lock_active_i && rem_is_one_i;
  assign store_block_o = ctx_current_i &&
                         (lock_active_i ? (!lock_kind_i || !store_older_i)
                                        : (!lock_kind_i && !lock_done_now_i &&
                                           ext_unclaimed_active_phase_i));
endmodule
