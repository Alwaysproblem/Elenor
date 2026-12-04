// vme_program_policy_adapter.sv — Reusable trusted C039 install + C045 policy/chain
// enforcement adapter (W3-03 / C045).
//
// Closes the actual production hardware install chain required by C045:
//   Trusted Loader/ProgramService setup + policy stream
//     -> C040e `program_bridge` <-> C039 `install_service` (real SHA-256) <-> C030 `l1_program_port`
//     -> C045 `vme_policy_store` (strictly activated only upon install_service resident+ready
//        AND program_bridge PROGRAM_INSTALL_ACK-verified slot identity, immediately fail-closed
//        on PROGRAM_INVALIDATE / bad digest)
//     -> C045 `vme_decl_front` (per-Context mode/transition/restore/seed/chain/drain/F1..F8
//        settlement-point enforcement toward post-0302 `RvvCore` and C044 `vme_region_lease`).
//
// Designed for direct instantiation by future G3 oneTile tops (C046/C053) as well as
// C045 unit verification (`tb_vme_policy.sv`), so policy/chain consumers are never bench-only.
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module vme_program_policy_adapter
  import c034_reset_pkg::*;
  import vme_policy_pkg::*;
  import vme_region_pkg::*;
#(
  parameter int unsigned SLOTS             = 2,
  parameter int unsigned SLOT_BYTES        = 4096,
  parameter int unsigned SRAM_BYTES        = 8192,
  parameter int unsigned SETUP_SLOTS       = 8,
  parameter int unsigned CONTEXT_COUNT     = 2,
  parameter int unsigned N                 = 4,
  parameter int unsigned FETCH_OUTSTANDING = 2,
  parameter int unsigned CTX_BITS          = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned SLOT_W            = (SLOTS <= 1) ? 1 : $clog2(SLOTS)
) (
  input  logic                                    clk_i,
  input  logic                                    rst_ni,

  // ---- 1. C040e PROGRAM channel wire frames (G2T / T2G) ----
  input  logic                                    g2t_valid_i,
  output logic                                    g2t_ready_o,
  input  logic [4:0]                              g2t_words_i,
  input  logic [1087:0]                           g2t_frame_i,

  output logic                                    t2g_valid_o,
  input  logic                                    t2g_ready_i,
  output logic [4:0]                              t2g_words_o,
  output logic [1087:0]                           t2g_frame_o,

  output logic                                    program_handle_valid_o,
  output logic [63:0]                             program_handle_o,
  output logic                                    bridge_invariant_error_o,

  // ---- 2. Trusted C039 install_service setup beat (Loader-verified only) ----
  input  logic                                    setup_valid_i,
  output logic                                    setup_ready_o,
  input  logic [63:0]                             setup_program_id_i,
  input  logic [63:0]                             setup_version_i,
  input  logic [255:0]                            setup_package_hash_i,
  input  logic [63:0]                             setup_program_epoch_i,
  input  logic [63:0]                             setup_slot_i,
  input  logic [63:0]                             setup_text_base_i,
  input  logic [63:0]                             setup_text_len_i,
  input  logic [255:0]                            setup_text_digest_i,

  // ---- 3. Trusted C045 Loader policy setup word stream (identity-bound) ----
  input  logic                                    policy_load_valid_i,
  output logic                                    policy_load_ready_o,
  input  logic [63:0]                             load_program_id_i,
  input  logic [63:0]                             load_version_i,
  input  logic [255:0]                            load_package_hash_i,
  input  logic [63:0]                             load_program_epoch_i,
  input  logic [63:0]                             load_slot_addr_i,
  input  logic [63:0]                             policy_load_word_i,

  // ---- 4. C030 instruction fetch & exec-ref hooks ----
  input  logic                                    exec_ref_inc_i,
  input  logic                                    exec_ref_dec_i,
  input  logic [7:0]                              exec_ref_prog_id_i,
  input  logic [31:0]                             exec_ref_epoch_i,
  input  logic [31:0]                             fetch_addr_i,
  output logic                                    fetch_allow_o,

  input  logic                                    fet_valid_i [CONTEXT_COUNT],
  output logic                                    fet_ready_o [CONTEXT_COUNT],
  input  logic [56:0]                             fet_key_i   [CONTEXT_COUNT],
  input  logic [31:0]                             fet_addr_i  [CONTEXT_COUNT],
  input  logic [7:0]                              fet_len_i   [CONTEXT_COUNT],
  output logic                                    fet_rsp_valid_o,
  input  logic                                    fet_rsp_ready_i,
  output logic [56:0]                             fet_rsp_key_o,
  output logic [255:0]                            fet_rsp_data_o,
  output logic                                    fet_rsp_fault_o,
  output logic [2:0]                              fet_rsp_code_o,
  output logic                                    prog_port_invariant_error_o,

  // ---- 5. Per-Context active slot & lifecycle ----
  input  logic [CONTEXT_COUNT-1:0]                ctx_slot_valid_i,
  input  logic [CONTEXT_COUNT-1:0][SLOT_W-1:0]    ctx_slot_i,
  input  logic [CONTEXT_COUNT-1:0]                ctx_reset_i,
  input  logic [CONTEXT_COUNT-1:0][63:0]          ctx_gen_i,
  input  logic [CONTEXT_COUNT-1:0]                ctx_redirect_i,
  input  logic [CONTEXT_COUNT-1:0]                ctx_cancel_i,
  input  logic [CONTEXT_COUNT-1:0]                ctx_task_exit_i,
  input  logic [CONTEXT_COUNT-1:0]                ctx_inside_asm_block_i,
  // C048 lane-granular classification from the sealed asm-range table.
  // Leave mode_check_inside_valid_i low for the legacy per-Context fan-out.
  input  logic [N-1:0]                            mode_check_inside_asm_block_i,
  input  logic [N-1:0]                            mode_check_inside_valid_i,
  input  logic [N-1:0]                            mode_check_range_missing_i,

  // ---- 6. C044 vme_region_lease + decl CSR interface ----
  input  logic [CONTEXT_COUNT-1:0][2:0]           lease_phase_i,
  input  logic [CONTEXT_COUNT-1:0]                e1_grant_i,
  input  logic [CONTEXT_COUNT-1:0]                lease_fault_valid_i,
  input  logic [CONTEXT_COUNT-1:0][4:0]           lease_fault_code_i,
  input  logic [CONTEXT_COUNT-1:0]                decl_wr_valid_i,
  input  logic [CONTEXT_COUNT-1:0][2:0]           decl_wr_kind_i,
  input  logic [CONTEXT_COUNT-1:0][7:0]           decl_wr_chain_id_i,
  input  logic [CONTEXT_COUNT-1:0]                end_accept_i,

  // ---- 7. Post-0302 RvvCore settlement-point & E2 interface ----
  input  logic [N-1:0]                            e2_accept_valid_i,
  input  logic [N-1:0][CTX_BITS-1:0]              e2_accept_ctx_i,
  input  logic [N-1:0][3:0]                       e2_accept_op_class_i,
  input  logic [N-1:0]                            e2_accept_is_tile_i,
  input  logic [CONTEXT_COUNT-1:0]                e2_parked_accept_err_i,

  input  logic [N-1:0]                            mode_check_inst_valid_i,
  input  logic [N-1:0][3:0]                       mode_check_op_class_i,
  input  RVVConfigState                           mode_check_state_i [N-1:0],
  input  logic [N-1:0][CTX_BITS-1:0]              mode_check_ctx_i,
  input  logic [N-1:0][3:0]                       mode_check_tile_idx_i,
  input  logic [N-1:0][1:0]                       mode_check_seed_kind_i,
  input  logic [N-1:0][2:0]                       mode_check_frm_i,
  input  logic [N-1:0]                            mode_check_clamp_viol_i,
  input  logic [N-1:0]                            mode_check_mset_is_tn_i,
  input  logic [N-1:0]                            mode_check_prev_vl_nz_i,
  input  logic [N-1:0]                            mode_check_settle_fire_i,
  output logic [N-1:0]                            mode_policy_reject_o,

  // ---- 8. Residency, policy, C046 drain/wait, fault & A7 PMU observability ----
  output logic [SLOTS-1:0]                        is_resident_o,
  output logic [SLOTS-1:0]                        is_ready_o,
  output logic [SLOTS-1:0]                        is_slot_valid_o,
  output logic                                    is_fault_o,
  output logic                                    is_fault_seen_o,
  output logic [63:0]                             is_fault_code_o,

  output logic [SLOTS-1:0]                        slot_policy_active_o,
  output logic [SLOTS-1:0]                        slot_is_vme_o,
  output logic [SLOTS-1:0][7:0]                   slot_drain_wl_o,
  output logic [SLOTS-1:0][15:0]                  slot_wait_ev_mask_o,
  output logic                                    policy_load_fault_o,
  output logic [SLOTS-1:0]                        policy_missing_fault_o,

  output logic [CONTEXT_COUNT-1:0]                ctx_fault_pulse_o,
  output logic [CONTEXT_COUNT-1:0]                ctx_failed_o,
  output logic [CONTEXT_COUNT-1:0][5:0]           ctx_fault_code_o,
  output logic [CONTEXT_COUNT-1:0][3:0]           ctx_fault_group_o,
  output logic [CONTEXT_COUNT-1:0][3:0]           ctx_mode_state_o,
  output logic [CONTEXT_COUNT-1:0][15:0]          ctx_tile_seeded_o,
  output logic [CONTEXT_COUNT-1:0][POL_MAX_CHAINS-1:0][1:0] ctx_chain_state_o,
  output logic [CONTEXT_COUNT-1:0]                ctx_drain_active_o,
  output logic [CONTEXT_COUNT-1:0]                ctx_pending_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]           ctx_pending_kind_o,
  output logic [CONTEXT_COUNT-1:0][7:0]           ctx_pending_chain_id_o,
  output logic [CONTEXT_COUNT-1:0]                ctx_end_accepted_o,
  output logic [CONTEXT_COUNT-1:0]                ctx_open_chain_any_o,
  output logic [CONTEXT_COUNT-1:0][7:0]           ctx_final_drain_wl_o,

  output logic [31:0]                             pmu_policy_install_cnt_o,
  output logic [31:0]                             pmu_policy_invalidate_cnt_o,
  output logic [31:0]                             pmu_mode_check_cnt_o,
  output logic [31:0]                             pmu_mode_trans_cnt_o,
  output logic [31:0]                             pmu_mode_restore_cnt_o,
  output logic [31:0]                             pmu_mode_reject_cnt_o,
  output logic [31:0]                             pmu_chain_first_cnt_o,
  output logic [31:0]                             pmu_chain_continue_cnt_o,
  output logic [31:0]                             pmu_chain_final_cnt_o,
  output logic [31:0]                             pmu_chain_single_ff_cnt_o,
  output logic [31:0]                             pmu_drain_op_cnt_o,
  output logic [7:0][31:0]                        pmu_fault_group_cnt_o,
  output logic [31:0]                             pmu_redirect_sticky_cnt_o
);

  // ---- Internal bridge <-> install_service <-> l1_program_port wires ----
  logic                  pb_is_g2t_valid, pb_is_g2t_ready;
  logic [63:0]           pb_is_g2t_word;
  logic                  pb_is_t2g_valid, pb_is_t2g_ready;
  logic [63:0]           pb_is_t2g_word;
  logic                  is_ack_hnd_valid;
  logic [63:0]           is_ack_hnd;
  logic [SLOTS-1:0]      ident_valid;
  logic [SLOTS*64-1:0]   ident_pid, ident_ver, ident_epoch, ident_addr;
  logic [SLOTS*256-1:0]  ident_hash;

  logic                  ins_valid, ins_ready;
  logic [31:0]           ins_addr, ins_data;
  logic [3:0]            ins_be;
  logic [7:0]            ins_pid, ins_rsp_pid;
  logic [31:0]           ins_epoch, ins_rsp_epoch;
  logic                  ins_rsp_valid, ins_rsp_ready;
  logic [2:0]            ins_rsp_code;

  slot_policy_t          ctx_policy [CONTEXT_COUNT];

  program_bridge #(
    .SLOTS      (SLOTS),
    .SLOT_BYTES (SLOT_BYTES)
  ) u_program_bridge (
    .clk                    (clk_i),
    .rst_n                  (rst_ni),
    .g2t_valid_i            (g2t_valid_i),
    .g2t_ready_o            (g2t_ready_o),
    .g2t_words_i            (g2t_words_i),
    .g2t_frame_i            (g2t_frame_i),
    .t2g_valid_o            (t2g_valid_o),
    .t2g_ready_i            (t2g_ready_i),
    .t2g_words_o            (t2g_words_o),
    .t2g_frame_o            (t2g_frame_o),
    .is_g2t_valid_o         (pb_is_g2t_valid),
    .is_g2t_ready_i         (pb_is_g2t_ready),
    .is_g2t_word_o          (pb_is_g2t_word),
    .is_t2g_valid_i         (pb_is_t2g_valid),
    .is_t2g_ready_o         (pb_is_t2g_ready),
    .is_t2g_word_i          (pb_is_t2g_word),
    .ack_handle_valid_i     (is_ack_hnd_valid),
    .ack_handle_i           (is_ack_hnd),
    .program_handle_valid_o (program_handle_valid_o),
    .program_handle_o       (program_handle_o),
    .slot_ident_valid_o     (ident_valid),
    .slot_ident_pid_o       (ident_pid),
    .slot_ident_ver_o       (ident_ver),
    .slot_ident_hash_o      (ident_hash),
    .slot_ident_epoch_o     (ident_epoch),
    .slot_ident_addr_o      (ident_addr),
    .invariant_error_o      (bridge_invariant_error_o)
  );

  install_service #(
    .SLOTS       (SLOTS),
    .SLOT_BYTES  (SLOT_BYTES),
    .SRAM_BYTES  (SRAM_BYTES),
    .SETUP_SLOTS (SETUP_SLOTS),
    .WORD_BYTES  (4),
    .LINE_BYTES  (32),
    .ADDR_W      (32),
    .PROG_ID_W   (8),
    .EPOCH_W     (32)
  ) u_install_service (
    .clk                   (clk_i),
    .rst_n                 (rst_ni),
    .setup_valid_i         (setup_valid_i),
    .setup_ready_o         (setup_ready_o),
    .setup_program_id_i    (setup_program_id_i),
    .setup_version_i       (setup_version_i),
    .setup_package_hash_i  (setup_package_hash_i),
    .setup_program_epoch_i (setup_program_epoch_i),
    .setup_slot_i          (setup_slot_i),
    .setup_text_base_i     (setup_text_base_i),
    .setup_text_len_i      (setup_text_len_i),
    .setup_text_digest_i   (setup_text_digest_i),
    .g2t_valid_i           (pb_is_g2t_valid),
    .g2t_ready_o           (pb_is_g2t_ready),
    .g2t_word_i            (pb_is_g2t_word),
    .t2g_valid_o           (pb_is_t2g_valid),
    .t2g_ready_i           (pb_is_t2g_ready),
    .t2g_word_o            (pb_is_t2g_word),
    .ack_handle_valid_o    (is_ack_hnd_valid),
    .ack_handle_o          (is_ack_hnd),
    .ins_valid_o           (ins_valid),
    .ins_ready_i           (ins_ready),
    .ins_addr_o            (ins_addr),
    .ins_data_o            (ins_data),
    .ins_be_o              (ins_be),
    .ins_prog_id_o         (ins_pid),
    .ins_epoch_o           (ins_epoch),
    .ins_rsp_valid_i       (ins_rsp_valid),
    .ins_rsp_ready_o       (ins_rsp_ready),
    .ins_rsp_code_i        (ins_rsp_code),
    .ins_rsp_prog_id_i     (ins_rsp_pid),
    .ins_rsp_epoch_i       (ins_rsp_epoch),
    .exec_ref_inc_i        (exec_ref_inc_i),
    .exec_ref_dec_i        (exec_ref_dec_i),
    .exec_ref_prog_id_i    (exec_ref_prog_id_i),
    .exec_ref_epoch_i      (exec_ref_epoch_i),
    .fetch_addr_i          (fetch_addr_i),
    .fetch_allow_o         (fetch_allow_o),
    .state_o               (),
    .resident_o            (is_resident_o),
    .ready_o               (is_ready_o),
    .slot_valid_o          (is_slot_valid_o),
    .fault_o               (is_fault_o),
    .fault_seen_o          (is_fault_seen_o),
    .fault_code_o          (is_fault_code_o),
    .read_req_count_o      (),
    .resp_bytes_o          (),
    .ins_beats_o           (),
    .install_count_o       (),
    .warm_hit_count_o      (),
    .inv_count_o           ()
  );

  l1_program_port #(
    .CONTEXT_COUNT     (CONTEXT_COUNT),
    .FETCH_OUTSTANDING (FETCH_OUTSTANDING),
    .SRAM_BYTES        (SRAM_BYTES),
    .FETCH_BYTES       (32),
    .WORD_BYTES        (4),
    .INS_RSP_DEPTH     (4),
    .REF_SLOTS         (SETUP_SLOTS),
    .PROG_ID_W         (8),
    .EPOCH_W           (32),
    .GEN_W             (16),
    .SEQ_W             (8),
    .ADDR_W            (32)
  ) u_l1_program_port (
    .clk               (clk_i),
    .rst_n             (rst_ni),
    .ins_valid         (ins_valid),
    .ins_ready         (ins_ready),
    .ins_addr          (ins_addr),
    .ins_data          (ins_data),
    .ins_be            (ins_be),
    .ins_prog_id       (ins_pid),
    .ins_epoch         (ins_epoch),
    .ins_rsp_valid     (ins_rsp_valid),
    .ins_rsp_ready     (ins_rsp_ready),
    .ins_rsp_code      (ins_rsp_code),
    .ins_rsp_prog_id   (ins_rsp_pid),
    .ins_rsp_epoch     (ins_rsp_epoch),
    .fet_valid         (fet_valid_i),
    .fet_ready         (fet_ready_o),
    .fet_key           (fet_key_i),
    .fet_addr          (fet_addr_i),
    .fet_len           (fet_len_i),
    .rsp_valid         (fet_rsp_valid_o),
    .rsp_ready         (fet_rsp_ready_i),
    .rsp_key           (fet_rsp_key_o),
    .rsp_data          (fet_rsp_data_o),
    .rsp_fault         (fet_rsp_fault_o),
    .rsp_code          (fet_rsp_code_o),
    .ref_inc_valid     (exec_ref_inc_i),
    .ref_dec_valid     (exec_ref_dec_i),
    .ref_prog_id       (exec_ref_prog_id_i),
    .ref_epoch         (exec_ref_epoch_i),
    .fetch_accepted_o  (),
    .rsp_delivered_o   (),
    .install_beats_o   (),
    .port_busy_o       (),
    .bound_hits_o      (),
    .inf_o             (),
    .invariant_error_o (prog_port_invariant_error_o)
  );

  vme_policy_store #(
    .SLOTS         (SLOTS),
    .SETUP_SLOTS   (SETUP_SLOTS),
    .CONTEXT_COUNT (CONTEXT_COUNT),
    .SLOT_W        (SLOT_W)
  ) u_vme_policy_store (
    .clk_i                       (clk_i),
    .rst_ni                      (rst_ni),
    .policy_load_valid_i         (policy_load_valid_i),
    .policy_load_ready_o         (policy_load_ready_o),
    .load_program_id_i           (load_program_id_i),
    .load_version_i              (load_version_i),
    .load_package_hash_i         (load_package_hash_i),
    .load_program_epoch_i        (load_program_epoch_i),
    .load_slot_addr_i            (load_slot_addr_i),
    .policy_load_word_i          (policy_load_word_i),
    .is_resident_i               (is_resident_o),
    .is_ready_i                  (is_ready_o),
    .is_slot_valid_i             (is_slot_valid_o),
    .slot_ident_valid_i          (ident_valid),
    .slot_ident_pid_i            (ident_pid),
    .slot_ident_ver_i            (ident_ver),
    .slot_ident_hash_i           (ident_hash),
    .slot_ident_epoch_i          (ident_epoch),
    .slot_ident_addr_i           (ident_addr),
    .ctx_slot_valid_i            (ctx_slot_valid_i),
    .ctx_slot_i                  (ctx_slot_i),
    .ctx_policy_o                (ctx_policy),
    .slot_policy_active_o        (slot_policy_active_o),
    .slot_is_vme_o               (slot_is_vme_o),
    .slot_drain_wl_o             (slot_drain_wl_o),
    .slot_wait_ev_mask_o         (slot_wait_ev_mask_o),
    .policy_load_fault_o         (policy_load_fault_o),
    .policy_missing_fault_o      (policy_missing_fault_o),
    .pmu_policy_install_cnt_o    (pmu_policy_install_cnt_o),
    .pmu_policy_invalidate_cnt_o (pmu_policy_invalidate_cnt_o)
  );

  vme_decl_front #(
    .CONTEXT_COUNT (CONTEXT_COUNT),
    .N             (N),
    .CTX_BITS      (CTX_BITS)
  ) u_vme_decl_front (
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
    .ctx_policy_i              (ctx_policy),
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
    .mode_check_inst_valid_i   (mode_check_inst_valid_i),
    .mode_check_op_class_i     (mode_check_op_class_i),
    .mode_check_state_i        (mode_check_state_i),
    .mode_check_ctx_i          (mode_check_ctx_i),
    .mode_check_tile_idx_i     (mode_check_tile_idx_i),
    .mode_check_seed_kind_i    (mode_check_seed_kind_i),
    .mode_check_frm_i          (mode_check_frm_i),
    .mode_check_clamp_viol_i   (mode_check_clamp_viol_i),
    .mode_check_mset_is_tn_i   (mode_check_mset_is_tn_i),
    .mode_check_prev_vl_nz_i   (mode_check_prev_vl_nz_i),
    .mode_check_settle_fire_i  (mode_check_settle_fire_i),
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
