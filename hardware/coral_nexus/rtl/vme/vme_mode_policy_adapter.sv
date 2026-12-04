// vme_mode_policy_adapter.sv — C048 flat-pin wrapper around vme_decl_front.
//
// The production VME Core exports the settlement point as flat vectors
// (vmeSettle{Vl,Vtype,Mtype,...}); this adapter reconstructs the typed
// RVVConfigState the C045 front consumes and keeps the RVV include confined to
// one VME-owned module. Only the fields vme_decl_front actually reads are
// populated; the flat `prev_vl_nz` line is authoritative for the mset
// transition check.
`timescale 1ns/1ps
`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif
module vme_mode_policy_adapter
  import vme_policy_pkg::*;
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned N             = 4,
  parameter int unsigned CTX_BITS      = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned GEN_BITS      = 64,
  parameter int unsigned COUNTER_BITS  = 32
) (
  input  logic                                               clk_i,
  input  logic                                               rst_ni,

  // lifecycle
  input  logic [CONTEXT_COUNT-1:0]                           ctx_reset_i,
  input  logic [CONTEXT_COUNT-1:0][GEN_BITS-1:0]             ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_redirect_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_task_exit_i,
  input  logic [CONTEXT_COUNT-1:0]                           ctx_inside_asm_block_i,
  input  logic [N-1:0]                                       mode_check_inside_asm_block_i,
  input  logic [N-1:0]                                       mode_check_inside_valid_i,
  input  logic [N-1:0]                                       mode_check_range_missing_i,

  // sealed policy + C044 lease
  input  slot_policy_t                                       ctx_policy_i [CONTEXT_COUNT],
  input  logic [CONTEXT_COUNT-1:0][2:0]                      lease_phase_i,
  input  logic [CONTEXT_COUNT-1:0]                           e1_grant_i,
  input  logic [CONTEXT_COUNT-1:0]                           lease_fault_valid_i,
  input  logic [CONTEXT_COUNT-1:0][4:0]                      lease_fault_code_i,

  // software declarations / END
  input  logic [CONTEXT_COUNT-1:0]                           decl_wr_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]                      decl_wr_kind_i,
  input  logic [CONTEXT_COUNT-1:0][7:0]                      decl_wr_chain_id_i,
  input  logic [CONTEXT_COUNT-1:0]                           end_accept_i,

  // E2
  input  logic [N-1:0]                                       e2_accept_valid_i,
  input  logic [N-1:0][CTX_BITS-1:0]                         e2_accept_ctx_i,
  input  logic [N-1:0][3:0]                                  e2_accept_op_class_i,
  input  logic [N-1:0]                                       e2_accept_is_tile_i,
  input  logic [CONTEXT_COUNT-1:0]                           e2_parked_accept_err_i,

  // settlement point, flat
  input  logic [N-1:0]                                       mc_inst_valid_i,
  input  logic [N-1:0][3:0]                                  mc_op_class_i,
  input  logic [N-1:0][CTX_BITS-1:0]                         mc_ctx_i,
  input  logic [N-1:0][3:0]                                  mc_tile_idx_i,
  input  logic [N-1:0][1:0]                                  mc_seed_kind_i,
  input  logic [N-1:0][2:0]                                  mc_frm_i,
  input  logic [N-1:0]                                       mc_clamp_viol_i,
  input  logic [N-1:0]                                       mc_mset_is_tn_i,
  input  logic [N-1:0]                                       mc_prev_vl_nz_i,
  input  logic [N-1:0]                                       mc_settle_fire_i,
  input  logic [N-1:0][31:0]                                 mc_vtype_i,
  input  logic [N-1:0][31:0]                                 mc_mtype_i,
  output logic [N-1:0]                                       mode_policy_reject_o,

  output logic [CONTEXT_COUNT-1:0]                           ctx_fault_pulse_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_failed_o,
  output logic [CONTEXT_COUNT-1:0][5:0]                      ctx_fault_code_o,
  output logic [CONTEXT_COUNT-1:0][3:0]                      ctx_fault_group_o,
  output logic [CONTEXT_COUNT-1:0][3:0]                      ctx_mode_state_o,
  output logic [CONTEXT_COUNT-1:0][15:0]                     ctx_tile_seeded_o,
  output logic [CONTEXT_COUNT-1:0][POL_MAX_CHAINS-1:0][1:0]  ctx_chain_state_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_drain_active_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_pending_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]                      ctx_pending_kind_o,
  output logic [CONTEXT_COUNT-1:0][7:0]                      ctx_pending_chain_id_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_end_accepted_o,
  output logic [CONTEXT_COUNT-1:0]                           ctx_open_chain_any_o,
  output logic [CONTEXT_COUNT-1:0][7:0]                      ctx_final_drain_wl_o,

  output logic [COUNTER_BITS-1:0]                            pmu_mode_check_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_trans_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_restore_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_mode_reject_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_first_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_continue_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_final_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_chain_single_ff_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_drain_op_cnt_o,
  output logic [7:0][COUNTER_BITS-1:0]                       pmu_fault_group_cnt_o,
  output logic [COUNTER_BITS-1:0]                            pmu_redirect_sticky_cnt_o
);

  RVVConfigState mc_state [N-1:0];

  always_comb begin
    for (int i = 0; i < N; i++) begin
      mc_state[i] = '0;
      // Same field mapping the RVV front end publishes: vtype[8]=altfmt,
      // [7]=vma, [6]=vta, [5:3]=vsew, [2:0]=vlmul; mtype[23:10]=tm,
      // [7:5]=tk, [1:0]=mtwiden.
      mc_state[i].altfmt    = mc_vtype_i[i][8];
      mc_state[i].ma        = mc_vtype_i[i][7];
      mc_state[i].ta        = mc_vtype_i[i][6];
      mc_state[i].sew       = RVVSEW'(mc_vtype_i[i][5:3]);
      mc_state[i].lmul_orig = RVVLMUL'(mc_vtype_i[i][2:0]);
      mc_state[i].tm        = mc_mtype_i[i][23:10];
      mc_state[i].tk        = mc_mtype_i[i][7:5];
      mc_state[i].mtwiden   = mc_mtype_i[i][1:0];
    end
  end

  vme_decl_front #(
    .CONTEXT_COUNT (CONTEXT_COUNT),
    .N             (N),
    .CTX_BITS      (CTX_BITS),
    .GEN_BITS      (GEN_BITS),
    .COUNTER_BITS  (COUNTER_BITS)
  ) u_decl_front (
    .clk_i                     (clk_i),
    .rst_ni                    (rst_ni),
    .ctx_reset_i               (ctx_reset_i),
    .ctx_gen_i                 (ctx_gen_i),
    .ctx_redirect_i            (ctx_redirect_i),
    .ctx_cancel_i              (ctx_cancel_i),
    .ctx_task_exit_i           (ctx_task_exit_i),
    .ctx_inside_asm_block_i    (ctx_inside_asm_block_i),
    .mode_check_inside_asm_block_i (mode_check_inside_asm_block_i),
    .mode_check_inside_valid_i     (mode_check_inside_valid_i),
    .mode_check_range_missing_i    (mode_check_range_missing_i),
    .ctx_policy_i              (ctx_policy_i),
    .lease_phase_i             (lease_phase_i),
    .e1_grant_i                (e1_grant_i),
    .lease_fault_valid_i       (lease_fault_valid_i),
    .lease_fault_code_i        (lease_fault_code_i),
    .decl_wr_valid_i           (decl_wr_valid_i),
    .decl_wr_kind_i            (decl_wr_kind_i),
    .decl_wr_chain_id_i        (decl_wr_chain_id_i),
    .end_accept_i              (end_accept_i),
    .e2_accept_valid_i         (e2_accept_valid_i),
    .e2_accept_ctx_i           (e2_accept_ctx_i),
    .e2_accept_op_class_i      (e2_accept_op_class_i),
    .e2_accept_is_tile_i       (e2_accept_is_tile_i),
    .e2_parked_accept_err_i    (e2_parked_accept_err_i),
    .mode_check_inst_valid_i   (mc_inst_valid_i),
    .mode_check_op_class_i     (mc_op_class_i),
    .mode_check_state_i        (mc_state),
    .mode_check_ctx_i          (mc_ctx_i),
    .mode_check_tile_idx_i     (mc_tile_idx_i),
    .mode_check_seed_kind_i    (mc_seed_kind_i),
    .mode_check_frm_i          (mc_frm_i),
    .mode_check_clamp_viol_i   (mc_clamp_viol_i),
    .mode_check_mset_is_tn_i   (mc_mset_is_tn_i),
    .mode_check_prev_vl_nz_i   (mc_prev_vl_nz_i),
    .mode_check_settle_fire_i  (mc_settle_fire_i),
    .mode_policy_reject_o      (mode_policy_reject_o),
    .ctx_fault_pulse_o         (ctx_fault_pulse_o),
    .ctx_failed_o              (ctx_failed_o),
    .ctx_fault_code_o          (ctx_fault_code_o),
    .ctx_fault_group_o         (ctx_fault_group_o),
    .ctx_mode_state_o          (ctx_mode_state_o),
    .ctx_tile_seeded_o         (ctx_tile_seeded_o),
    .ctx_chain_state_o         (ctx_chain_state_o),
    .ctx_drain_active_o        (ctx_drain_active_o),
    .ctx_pending_valid_o       (ctx_pending_valid_o),
    .ctx_pending_kind_o        (ctx_pending_kind_o),
    .ctx_pending_chain_id_o    (ctx_pending_chain_id_o),
    .ctx_end_accepted_o        (ctx_end_accepted_o),
    .ctx_open_chain_any_o      (ctx_open_chain_any_o),
    .ctx_final_drain_wl_o      (ctx_final_drain_wl_o),
    .pmu_mode_check_cnt_o      (pmu_mode_check_cnt_o),
    .pmu_mode_trans_cnt_o      (pmu_mode_trans_cnt_o),
    .pmu_mode_restore_cnt_o    (pmu_mode_restore_cnt_o),
    .pmu_mode_reject_cnt_o     (pmu_mode_reject_cnt_o),
    .pmu_chain_first_cnt_o     (pmu_chain_first_cnt_o),
    .pmu_chain_continue_cnt_o  (pmu_chain_continue_cnt_o),
    .pmu_chain_final_cnt_o     (pmu_chain_final_cnt_o),
    .pmu_chain_single_ff_cnt_o (pmu_chain_single_ff_cnt_o),
    .pmu_drain_op_cnt_o        (pmu_drain_op_cnt_o),
    .pmu_fault_group_cnt_o     (pmu_fault_group_cnt_o),
    .pmu_redirect_sticky_cnt_o (pmu_redirect_sticky_cnt_o)
  );

endmodule
