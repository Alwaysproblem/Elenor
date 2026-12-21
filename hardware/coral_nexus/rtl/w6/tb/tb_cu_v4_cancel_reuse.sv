// V4-16 (AT-07): Standalone Verilator TB for production V4-16 cancel/reset/reuse RTL:
//   1. tile_ctrl_endpoint + cu_v4_late_echo_gate + ctrl_fwd_consumer:
//      - stale/unmatched CANCEL_TASK routed to reset_endpoint (`stale_cancel_route:`)
//      - conflicting CANCEL_TASK (live TaskKey, wrong ctx_gen) raises cancel_fault_o (`cancel_conflict:`)
//      - pre-START T_AUTHORIZED CANCEL_TASK latches locally (`auth_cancel:`)
//      - stale/bad-meta RETIRE dropped & counted (`retire_meta_guard:`)
//      - POISON cleared strictly on exact cycle-T RESUME_DONE ACK fire (`run_begin_t1:`)
//      - same-cycle RESUME_DONE + new POISON keeps poison_q==1 (`same_cycle_poison:`)
//      - post-resume duplicate RESUME_DONE replay never clears new POISON (`dup_resume_poison:`)
//   2. install_service + program_bridge + l1_program_port:
//      - quiescence-gated reset_invalidate_i, partial-slot epoch bump (Slot 0 bumped, Slot 1 kept),
//        PROGRAM_INVALIDATE(E) non-eviction of E+1, mid-ST_RECV/parked in_valid zero C039_ASSERT
//   3. cu_exec_tables:
//      - same-edge reset_invalidate_i priority advances expected_epoch without latching revoked
//        (`tables_same_edge_inv:`), unauthorized drop still revokes (`tables_unauth_revoke:`)
//   4. event_table:
//      - source-1 wire_comp_refused_o fires without cu_comp_refused_o (`wire_ev_refuse:`)
//      - EV_DONE immutability across MARK_EVENTS (`ev_done_immutable:`)
`timescale 1ns/1ps
`include "cu_r5_slice.svh"
`include "cu_v4_slice.svh"
module tb_cu_v4_cancel_reuse;
  import c029_params_pkg::*;
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c040_endpoint_pkg::*;
  import cu_r5_slice_pkg::*;
  import cu_v4_slice_pkg::*;
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  localparam int unsigned C = 2;
  localparam int unsigned FRAME_W = 1088;
  localparam word_t TILE_ID_CONST = 64'd0;
  localparam word_t PROG_ID_A = 64'd1, PROG_ID_B = 64'd2, PROG_VER = 64'd1, PROG_EP0 = 64'd5;
  localparam word_t HASH0 = 64'h1111_1111_1111_1111, HASH1 = 64'h2222_2222_2222_2222;
  localparam word_t HASH2 = 64'h3333_3333_3333_3333, HASH3 = 64'h4444_4444_4444_4444;
  localparam [255:0] PKG_A = {HASH3, HASH2, HASH1, HASH0};
  localparam [255:0] PKG_B = {64'h8888_8888_8888_8888, 64'h7777_7777_7777_7777,
                              64'h6666_6666_6666_6666, 64'h5555_5555_5555_5555};
  // sha256(32 zero bytes) = 66687aad f862bd77 6c8fc18b 8e9f8e20 08971485 6ee233b3 902a591d 0d5f2925
  // Little-endian byte packing: byte i at [8*i +: 8]
  localparam [255:0] ZERO32_SHA =
      256'h25295f0d_1d592a90_b333e26e_85149708_208e9f8e_8bc18f6c_77bd62f8_ad7a6866;
  localparam word_t RESV_BYTES = 64'd2048, STRIPE_BYTES = 64'd64;

  logic clk = 1'b0, rst_n = 1'b0;
  integer checks;

  task automatic tick;
    #2; clk = 1'b1; #2; clk = 1'b0; #1;
  endtask

  task automatic ck(input bit ok, input string msg);
    checks++;
    if (!ok) begin
      $fatal(1, "V4_16_ASSERT %s checks=%0d", msg, checks);
    end
  endtask

  function automatic logic [FRAME_W-1:0] sw(
    input logic [FRAME_W-1:0] f, input int unsigned idx, input word_t v
  );
    logic [FRAME_W-1:0] r;
    r = f;
    r[idx*64 +: 64] = v;
    return r;
  endfunction

  function automatic word_t ffw(input logic [2175:0] flat, input int ch, input int unsigned idx);
    return flat[ch*FRAME_W + idx*64 +: 64];
  endfunction

  // =========================================================================
  // SUB-DUT 1: tile_ctrl_endpoint + cu_v4_late_echo_gate + ctrl_fwd_consumer
  // =========================================================================
  logic [1:0] ep_g2t_valid = '0, ep_t2g_ready = '0;
  logic [9:0] ep_g2t_words = '0;
  logic [2175:0] ep_g2t_frame = '0;
  wire [1:0] ep_g2t_ready, ep_t2g_valid;
  wire [9:0] ep_t2g_words;
  wire [2175:0] ep_t2g_frame;
  wire [1:0] ep_fwd_valid, ep_fwd_ready;
  wire [9:0] ep_fwd_words;
  wire [2175:0] ep_fwd_frame;
  wire [C-1:0] ep_inv_valid, ep_ctx_accepted, ep_ctx_cancelled;
  logic [C-1:0] ep_inv_ack_q = '0;
  wire [C*64-1:0] ep_place_arena_gen;
  wire [2:0] ep_t2g_evt_rpt;
  wire ep_proto_err, ep_reset_active, ep_reset_done, ep_reset_resume_fire;
  wire ep_cancel_fault, ep_reset_req_reject;
  wire word_t ep_stale_cancels, ep_stale_retires;
  wire fc_poisoned, fc_gate_open;
  logic [C-1:0] ep_backend_drained = {C{1'b1}};
  logic ep_ret_valid = 1'b0;
  owner_t ep_ret_owner = '0;

  // Test hook to drive a same-cycle CTRL POISON directly on ctrl_fwd_consumer on exact cycle T
  logic arm_same_cycle_poison = 1'b0;
  wire inject_fwd_poison = arm_same_cycle_poison && ep_reset_resume_fire;
  logic [1:0] fwd_v_mux;
  logic [9:0] fwd_w_mux;
  logic [2175:0] fwd_f_mux;
  logic [FRAME_W-1:0] poison_frame_const;
  always_comb begin
    poison_frame_const = '0;
    poison_frame_const[0*64 +: 64] = 64'(CN_MSG_POISON);
    poison_frame_const[1*64 +: 64] = 64'(CN_WORDS_POISON);
    fwd_v_mux = ep_fwd_valid;
    fwd_w_mux = ep_fwd_words;
    fwd_f_mux = ep_fwd_frame;
    if (inject_fwd_poison) begin
      fwd_v_mux[0] = 1'b1;
      fwd_w_mux[0 +: 5] = 5'(CN_HEADER_WORDS + CN_WORDS_POISON);
      fwd_f_mux[0 +: FRAME_W] = poison_frame_const;
    end
  end

  always_ff @(posedge clk) begin
    if (!rst_n) ep_inv_ack_q <= '0;
    else ep_inv_ack_q <= ep_inv_valid;
  end

  tile_ctrl_endpoint #(.CONTEXT_COUNT(C), .TILE_ID(TILE_ID_CONST)) u_ep (
    .clk(clk), .rst_n(rst_n),
    .g2t_valid_i(ep_g2t_valid), .g2t_ready_o(ep_g2t_ready),
    .g2t_words_flat_i(ep_g2t_words), .g2t_frame_flat_i(ep_g2t_frame),
    .t2g_valid_o(ep_t2g_valid), .t2g_ready_i(ep_t2g_ready),
    .t2g_words_flat_o(ep_t2g_words), .t2g_frame_flat_o(ep_t2g_frame),
    .fwd_valid_o(ep_fwd_valid), .fwd_ready_i(ep_fwd_ready),
    .fwd_words_flat_o(ep_fwd_words), .fwd_frame_flat_o(ep_fwd_frame),
    .task_ret_valid_i(ep_ret_valid), .task_ret_owner_i(ep_ret_owner),
    .task_ret_ready_o(), .task_ret_reject_o(),
    .backend_drained_i(ep_backend_drained), .backend_drained_generation_i({64'd20, 64'd10}),
    .launch_pending_i('0), .w6_idle_i({C{1'b1}}), .w4_old_inflight_i('0),
    .region_ended_i({C{1'b1}}), .w4_closed_i({C{1'b1}}),
    .phase_req_valid_i('0), .phase_req_ready_o(), .phase_req_owner_i('0), .phase_req_direction_i('0),
    .phase_probe_o(),
    .program_ready_i({C{1'b1}}), .fetch_gate_open_i({C{1'b1}}),
    .profile_generation_i(64'd1),
    .group_poisoned_i(fc_poisoned), .reset_fault_ref_i(64'd0),
    .clear_ingress_valid_o(), .clear_ingress_ready_i(1'b1),
    .drain_evidence_i(5'h1f), .post_event_clear_i(1'b1),
    .mark_events_o(), .mark_count_i(64'd0),
    .invalidate_valid_o(), .invalidate_ready_i(1'b1),
    .refs_zero_i(1'b1), .abandon_ready_i(1'b1), .abandon_events_o(),
    .rebuild_valid_o(), .rebuild_ready_i(1'b1),
    .issue_frozen_o(), .reset_active_o(ep_reset_active), .reset_done_o(ep_reset_done),
    .reset_failure_o(), .reset_ref_o(),
    .is_quiescent_snapshot_o(), .stale_cancels_o(ep_stale_cancels),
    .cancel_fault_o(ep_cancel_fault), .reset_req_reject_o(ep_reset_req_reject),
    .fault_abort_valid_i(1'b0), .fault_abort_owner_i('0), .fault_abort_status_i(TS_ERROR),
    .fault_abort_ref_i(64'd0), .fault_abort_ready_o(),
    .inv_valid_o(ep_inv_valid), .inv_ready_i({C{1'b1}}),
    .inv_bank_o(), .inv_addr_o(), .inv_len_o(),
    .inv_ack_i(ep_inv_ack_q), .inv_rej_i('0), .inv_rej_code_i('0),
    .inv_alloc_o(), .inv_gen_o(),
    .place_valid_o(), .place_ctx_generation_o(), .place_arena_generation_o(ep_place_arena_gen),
    .place_bank_base_o(), .place_bank_bytes_o(),
    .place_reserved_bytes_o(), .place_stripe_bytes_o(),
    .ctx_ledger_state_o(), .ctx_frame_state_o(),
    .launch_closed_o(), .launch_desc_flat_o(), .launch_count_o(), .launch_program_flat_o(),
    .ctx_final_committed_o(), .ctx_accepted_o(ep_ctx_accepted),
    .ctx_executable_o(), .ctx_cancelled_o(ep_ctx_cancelled),
    .cu_exec_session_i(1'b1), .cu_finish_ok_i({C{1'b1}}), .cu_old_terminal_o(),
    .cu_final_valid_o(), .cu_final_key_o(),
    .cu_v4_lu_fire_i('0), .cu_v4_lu_phase_gen_i('0), .cu_v4_lu_pairs_i('0),
    .cu_v4_lu_valid_o(), .cu_v4_lu_ready_i(1'b1),
    .cu_v4_lu_schema_ver_o(), .cu_v4_lu_launch_gen_o(), .cu_v4_lu_root_launch_gen_o(),
    .cu_v4_lu_dispatch_ord_o(), .cu_v4_lu_task_id_o(), .cu_v4_lu_ctx_handle_o(),
    .cu_v4_lu_tile_id_o(), .cu_v4_lu_ctx_slot_o(), .cu_v4_lu_ctx_gen_o(),
    .cu_v4_lu_prog_epoch_o(), .cu_v4_lu_frame_gen_o(), .cu_v4_lu_phase_gen_o(),
    .cu_v4_lu_ticket_key_o(), .cu_v4_lu_release_seq_o(), .cu_v4_lu_granted_pairs_o(),
    .cu_v4_lu_released_pairs_o(), .cu_v4_lu_released_terms_o(),
    .reset_resume_fire_o(ep_reset_resume_fire),
    .cu_v4_stale_retires_o(ep_stale_retires),
    .ctx_owner_o(),
    .ctx_retired_o(), .ctx_retired_slot_o(), .ctx_retired_generation_o(), .ctx_retired_arena_o(),
    .ticket_live_o(), .pool_version_o(), .proto_error_o(ep_proto_err), .proto_error_tix_o(),
    .silent_drop_o(), .owner_error_o(), .ledger_busy_o(), .report_fire_o(),
    .report_kind_o(), .report_version_o(), .report_arena_o(),
    .t2g_ctrl_kind_o(), .t2g_evt_kind_o(), .t2g_evt_rpt_o(ep_t2g_evt_rpt)
  );

  ctrl_fwd_consumer #(.CONTEXT_COUNT(C), .PROG_SLOTS(2), .TILE_ID(TILE_ID_CONST)) u_fwd (
    .clk(clk), .rst_n(rst_n),
    .reset_resume_fire_i(ep_reset_resume_fire),
    .fwd_valid_i(fwd_v_mux), .fwd_ready_o(ep_fwd_ready),
    .fwd_words_flat_i(fwd_w_mux), .fwd_frame_flat_i(fwd_f_mux),
    .resp_valid_o(), .resp_ready_i(1'b1), .resp_words_o(), .resp_frame_o(),
    .group_poisoned_o(fc_poisoned), .gate_open_o(fc_gate_open),
    .fault_ack_valid_o(), .fault_ack_tile_o(),
    .notify_comp_o(), .notify_valid_o(), .notify_ready_i(1'b1),
    .query_count_o(), .gate_count_o(), .poison_count_o(), .faultack_count_o(),
    .notify_count_o(), .dropped_unsupported_o(), .unsupported_seen_o()
  );

  // =========================================================================
  // SUB-DUT 2: install_service + program_bridge + l1_program_port
  // =========================================================================
  logic pb_g2t_valid = 1'b0, pb_t2g_ready = 1'b0;
  logic [4:0] pb_g2t_words = '0;
  logic [FRAME_W-1:0] pb_g2t_frame = '0;
  wire pb_g2t_ready, pb_t2g_valid;
  wire [4:0] pb_t2g_words;
  wire [FRAME_W-1:0] pb_t2g_frame;
  wire pb_is_g2t_v, pb_is_g2t_r, pb_is_t2g_v, pb_is_t2g_r;
  wire [63:0] pb_is_g2t_w, pb_is_t2g_w, is_ack_hnd, pb_hnd;
  wire is_ack_hnd_v, pb_hnd_v;
  wire [1:0] pb_ident_valid, is_resident, is_ready, is_slot_valid;
  wire [127:0] pb_ident_pid, pb_ident_ver, pb_ident_epoch, pb_ident_addr;
  wire [511:0] pb_ident_hash;
  wire is_ins_v, is_ins_r, is_rsp_v, is_rsp_r;
  wire [31:0] is_ins_addr, is_ins_data;
  wire [3:0] is_ins_be;
  wire [7:0] is_ins_pid, is_rsp_pid;
  wire [63:0] is_ins_ep, is_rsp_ep;
  wire [2:0] is_rsp_code;
  wire is_fault, is_reset_inv_ready, pb_reset_inv_ready;
  wire [1:0] is_reset_inv_slot, is_reset_inv_mask;
  logic is_reset_inv = 1'b0;
  logic is_setup_v = 1'b0;
  wire is_setup_r;
  logic [63:0] is_su_pid = '0, is_su_ver = '0, is_su_ep = '0, is_su_slot = '0;
  logic [63:0] is_su_base = '0, is_su_len = '0;
  logic [255:0] is_su_pkg = '0, is_su_dig = '0;

  program_bridge #(.SLOTS(2), .SLOT_BYTES(4096)) u_pb (
    .clk(clk), .rst_n(rst_n),
    .g2t_valid_i(pb_g2t_valid), .g2t_ready_o(pb_g2t_ready),
    .g2t_words_i(pb_g2t_words), .g2t_frame_i(pb_g2t_frame),
    .t2g_valid_o(pb_t2g_valid), .t2g_ready_i(pb_t2g_ready),
    .t2g_words_o(pb_t2g_words), .t2g_frame_o(pb_t2g_frame),
    .is_g2t_valid_o(pb_is_g2t_v), .is_g2t_ready_i(pb_is_g2t_r), .is_g2t_word_o(pb_is_g2t_w),
    .is_t2g_valid_i(pb_is_t2g_v), .is_t2g_ready_o(pb_is_t2g_r), .is_t2g_word_i(pb_is_t2g_w),
    .ack_handle_valid_i(is_ack_hnd_v), .ack_handle_i(is_ack_hnd),
    .program_handle_valid_o(pb_hnd_v), .program_handle_o(pb_hnd),
    .slot_ident_valid_o(pb_ident_valid), .slot_ident_pid_o(pb_ident_pid),
    .slot_ident_ver_o(pb_ident_ver), .slot_ident_hash_o(pb_ident_hash),
    .slot_ident_epoch_o(pb_ident_epoch), .slot_ident_addr_o(pb_ident_addr),
    .reset_invalidate_i(is_reset_inv), .reset_inv_ready_o(pb_reset_inv_ready),
    .invariant_error_o()
  );

  install_service #(
    .SLOTS(2), .SLOT_BYTES(4096), .SRAM_BYTES(8192), .SETUP_SLOTS(8),
    .WORD_BYTES(4), .LINE_BYTES(32), .PROG_ID_W(8), .EPOCH_W(64)
  ) u_is (
    .clk(clk), .rst_n(rst_n),
    .setup_valid_i(is_setup_v), .setup_ready_o(is_setup_r),
    .setup_program_id_i(is_su_pid), .setup_version_i(is_su_ver),
    .setup_package_hash_i(is_su_pkg), .setup_program_epoch_i(is_su_ep),
    .setup_slot_i(is_su_slot), .setup_text_base_i(is_su_base),
    .setup_text_len_i(is_su_len), .setup_text_digest_i(is_su_dig),
    .g2t_valid_i(pb_is_g2t_v), .g2t_ready_o(pb_is_g2t_r), .g2t_word_i(pb_is_g2t_w),
    .t2g_valid_o(pb_is_t2g_v), .t2g_ready_i(pb_is_t2g_r), .t2g_word_o(pb_is_t2g_w),
    .ack_handle_valid_o(is_ack_hnd_v), .ack_handle_o(is_ack_hnd),
    .ins_valid_o(is_ins_v), .ins_ready_i(is_ins_r),
    .ins_addr_o(is_ins_addr), .ins_data_o(is_ins_data), .ins_be_o(is_ins_be),
    .ins_prog_id_o(is_ins_pid), .ins_epoch_o(is_ins_ep),
    .ins_rsp_valid_i(is_rsp_v), .ins_rsp_ready_o(is_rsp_r),
    .ins_rsp_code_i(is_rsp_code), .ins_rsp_prog_id_i(is_rsp_pid), .ins_rsp_epoch_i(is_rsp_ep),
    .exec_ref_inc_i(1'b0), .exec_ref_dec_i(1'b0),
    .exec_ref_prog_id_i(8'd0), .exec_ref_epoch_i(64'd0),
    .fetch_addr_i(32'd0), .fetch_allow_o(),
    .state_o(), .resident_o(is_resident), .ready_o(is_ready), .slot_valid_o(is_slot_valid),
    .fault_o(is_fault), .fault_seen_o(), .fault_code_o(),
    .read_req_count_o(), .resp_bytes_o(), .ins_beats_o(), .install_count_o(),
    .warm_hit_count_o(), .inv_count_o(),
    .reset_invalidate_i(is_reset_inv), .reset_inv_ready_o(is_reset_inv_ready),
    .reset_inv_slot_o(is_reset_inv_slot), .reset_inv_mask_o(is_reset_inv_mask)
  );

  // Minimal compliant install response peer (1-cycle I_OK echo on every install beat).
  logic rsp_v_q = 1'b0;
  logic [7:0] rsp_pid_q = '0;
  logic [63:0] rsp_ep_q = '0;
  assign is_ins_r = !rsp_v_q;
  assign is_rsp_v = rsp_v_q;
  assign is_rsp_code = 3'd0; // I_OK
  assign is_rsp_pid = rsp_pid_q;
  assign is_rsp_ep = rsp_ep_q;
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      rsp_v_q <= 1'b0; rsp_pid_q <= '0; rsp_ep_q <= '0;
    end else begin
      if (is_ins_v && is_ins_r) begin
        rsp_v_q <= 1'b1; rsp_pid_q <= is_ins_pid; rsp_ep_q <= is_ins_ep;
      end else if (is_rsp_v && is_rsp_r) begin
        rsp_v_q <= 1'b0;
      end
    end
  end

  // =========================================================================
  // SUB-DUT 3: cu_exec_tables (same-edge reset_invalidate_i priority)
  // =========================================================================
  logic tbl_setup = 1'b0, tbl_valid = 1'b0, tbl_reset_inv = 1'b0;
  logic [1:0] tbl_reset_inv_slot = '0;
  logic [10:0] tbl_idx = '0, tbl_count = '0;
  logic [63:0] tbl_word = '0, tbl_cam_ep = PROG_EP0;
  logic [1:0] tbl_cam_valid = '0;
  wire tbl_ready, tbl_fault;
  wire [1:0] tbl_active, tbl_supported;

  cu_exec_tables #(.INSTANCES(1)) u_tbl (
    .clk(clk), .rst_n(rst_n), .exec_i(1'b1),
    .setup_fire_i(tbl_setup), .setup_pid_i(PROG_ID_A), .setup_ver_i(PROG_VER),
    .setup_epoch_i(PROG_EP0), .setup_addr_i(64'd0), .setup_hash_i(PKG_A),
    .valid_i(tbl_valid), .ready_o(tbl_ready), .slot_i(1'b0),
    .index_i(tbl_idx), .count_i(tbl_count), .word_i(tbl_word),
    .resident_i(tbl_cam_valid), .ready_i(tbl_cam_valid), .ident_valid_i(tbl_cam_valid),
    .pid_i({64'd2, PROG_ID_A}), .ver_i({PROG_VER, PROG_VER}),
    .epoch_i({PROG_EP0, tbl_cam_ep}), .addr_i({64'd4096, 64'd0}),
    .hash_i({PKG_B, PKG_A}),
    .active_o(tbl_active), .fault_o(tbl_fault),
    .query_slot_i(1'b0), .query_action_i(5'd0),
    .action_o(), .binding_o(), .action_valid_o(),
    .frame_o(), .stack_top_o(), .bindings_o(), .actions_o(), .pairs_o(),
    .stack_low_o(), .operations_o(), .views_o(), .chains_o(),
    .operation_o(), .operation_valid_o(), .operations(), .phase_ordinal_o(),
    .query_view_i(5'd0), .view_o(), .view_valid_o(),
    .query_chain_i(4'd0), .chain_o(), .chain_valid_o(),
    .reset_invalidate_i(tbl_reset_inv), .reset_inv_slot_i(tbl_reset_inv_slot),
    .last_use_enable_o(), .last_use_phase_o(), .source_lock_counts_o(),
    .last_use_wait_mask_o(), .table_complete_o(), .table_struct_ok_o(),
    .table_unwired_o(), .source_locks_o(), .chain_binds_o(),
    .supported_o(tbl_supported),
    .move_inbound_i(1'b1), .move_offset_i(32'd0), .move_len_i(32'd0),
    .move_pc_i(32'd0), .move_view_ok_o(),
    .sources_o(), .stream_o(),
    .inbound_events_o(), .outbound_events_o(), .chain_ordinal_o()
  );

  // =========================================================================
  // SUB-DUT 4: event_table (wire_comp_refused_o vs cu_comp_refused_o + EV_DONE)
  // =========================================================================
  logic ev_alloc_v = 1'b0, ev_mark = 1'b0;
  event_key_t ev_alloc_k = '0, ev_query_k = '0;
  logic [1:0] ev_comp_v = '0;
  completion_t [1:0] ev_comp_d = '0;
  wire ev_cu_stored, ev_cu_refused, ev_wire_refused;
  wire word_t ev_mark_cnt;
  event_view_t ev_query_v;

  event_table #(
    .CONTEXT_COUNT(2), .FRONTIER(8), .OPERANDS(1), .SOURCES(2),
    .COUNTER_BITS(16), .TILE_ID(TILE_ID_CONST)
  ) u_ev (
    .clk_i(clk), .rst_ni(rst_n),
    .cu_alloc_can_o(), .cu_cancel_i('0), .cu_cancel_ctx_i('0),
    .cu_comp_stored_o(ev_cu_stored), .cu_comp_refused_o(ev_cu_refused),
    .cu_comp_collision_o(), .cu_live_events_o(),
    .wire_comp_refused_o(ev_wire_refused),
    .alloc_valid_i(ev_alloc_v), .alloc_key_i(ev_alloc_k),
    .alloc_kind_i(EV_KIND_TRANSFER_DONE), .alloc_producer_i(CU_ACTION_PRODUCER),
    .alloc_future_i(64'd1), .alloc_ready_o(), .alloc_reject_o(),
    .comp_valid_i(ev_comp_v), .comp_i(ev_comp_d), .comp_ready_o(),
    .wait_valid_i(1'b0), .wait_all_i(1'b0), .wait_count_i(64'd1), .wait_ctx_i('0),
    .wait_keys_i('0), .wait_ready_o(), .wait_reject_o(),
    .direct_ok_o(), .direct_fail_o(), .park_o(), .armed_o(), .wake_ok_o(), .wake_fail_o(),
    .fault_valid_i(1'b0), .fault_ctx_i('0),
    .query_key_i(ev_query_k), .query_o(ev_query_v),
    .counts_o(), .counts_seen_o(),
    .mark_events_i(ev_mark), .mark_count_o(ev_mark_cnt),
    .abandon_events_i(1'b0), .abandon_ready_o(), .live_events_o()
  );

  // =========================================================================
  // Helpers for Endpoint & Install Service
  // =========================================================================
  int unsigned g2t_seq, pb_seq;
  word_t pl [0:15];
  word_t rx_m, rx_w [0:12];
  logic [2:0] rx_rpt_kind;

  task automatic clear_pl;
    for (int i = 0; i < 16; i++) pl[i] = 64'd0;
  endtask

  task automatic fill_key(input word_t lgen, input int c, input word_t tid);
    pl[0] = lgen; pl[1] = lgen; pl[2] = 64'(c); pl[3] = tid; pl[4] = 64'(c);
  endtask

  task automatic send_ctrl(input word_t mtype, input int unsigned nwords);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, mtype);
    f = sw(f, 1, 64'(nwords));
    f = sw(f, 2, 64'(g2t_seq));
    g2t_seq++;
    for (int unsigned i = 0; i < nwords; i++) f = sw(f, 4 + i, pl[i]);
    ep_g2t_frame[0 +: FRAME_W] = f;
    ep_g2t_words[0 +: 5] = 5'(CN_HEADER_WORDS + nwords);
    ep_g2t_valid[0] = 1'b1;
    #1;
    while (!ep_g2t_ready[0]) tick();
    tick();
    ep_g2t_valid[0] = 1'b0;
  endtask

  task automatic recv_ep(input int ch);
    int guard;
    guard = 0;
    while (!ep_t2g_valid[ch] && guard < 160) begin tick(); guard++; end
    ck(ep_t2g_valid[ch], "ep_recv: timeout waiting for T2G frame");
    rx_m = ffw(ep_t2g_frame, ch, 0);
    rx_rpt_kind = ep_t2g_evt_rpt;
    for (int i = 0; i < 13; i++) rx_w[i] = ffw(ep_t2g_frame, ch, 4 + i);
    ep_t2g_ready[ch] = 1'b1;
    tick();
    ep_t2g_ready[ch] = 1'b0;
  endtask

  task automatic admit_slot(
    input word_t lgen, input int c, input word_t tid, input word_t txn,
    input word_t gen, input word_t pver
  );
    clear_pl(); fill_key(lgen, c, tid); pl[5] = txn; pl[6] = 64'd0; pl[7] = pver;
    send_ctrl(64'(CN_MSG_TASK_PLAN), CN_WORDS_TASK_PLAN);
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "admit: PLAN ACK");

    clear_pl(); fill_key(lgen, c, tid);
    pl[5] = txn; pl[6] = 64'(c); pl[7] = gen; pl[8] = pver; pl[9] = RESV_BYTES; pl[10] = STRIPE_BYTES;
    send_ctrl(64'(CN_MSG_TASK_COMMIT), CN_WORDS_TASK_COMMIT);
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_HOLD_READY, "admit: HOLD ACK");
    recv_ep(1);
    ck(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_rpt_kind == RPT_HOLD, "admit: RPT_HOLD");

    clear_pl();
    pl[0] = PROG_ID_A; pl[1] = PROG_VER;
    pl[2] = HASH0; pl[3] = HASH1; pl[4] = HASH2; pl[5] = HASH3;
    pl[6] = PROG_EP0; pl[7] = txn; pl[8] = 64'(c); pl[9] = gen; pl[10] = 64'd0;
    send_ctrl(64'(CN_MSG_TASK_BIND), CN_WORDS_TASK_BIND);
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "admit: BIND ACK");

    clear_pl(); fill_key(lgen, c, tid); pl[5] = txn; pl[6] = 64'(c); pl[7] = gen;
    send_ctrl(64'(CN_MSG_TASK_COMMIT_FINAL), CN_WORDS_TASK_COMMIT_FINAL);
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "admit: FINAL ACK");
    recv_ep(1);
    ck(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_rpt_kind == RPT_FINAL, "admit: RPT_FINAL");
    repeat (2) tick();
    ck(ep_ctx_accepted[c], "admit: ctx_accepted");
  endtask

  task automatic run_reset_phase(input int ph, input word_t rgen, input bit poison_on_ack);
    int guard;
    arm_same_cycle_poison = poison_on_ack;
    clear_pl(); pl[0] = 64'(ph); pl[1] = rgen;
    send_ctrl(64'(CN_MSG_RESET_PHASE_REQ), CN_WORDS_RESET_PHASE_REQ);
    // Drain any TASK_COMPLETION / RESOURCE_UPDATE frames while waiting for RESET_PHASE_ACK
    guard = 0;
    while (guard < 240) begin
      if (ep_t2g_valid[1]) begin
        ep_t2g_ready[1] = 1'b1; tick(); ep_t2g_ready[1] = 1'b0;
      end else if (ep_t2g_valid[0]) begin
        rx_m = ffw(ep_t2g_frame, 0, 0);
        for (int i = 0; i < 13; i++) rx_w[i] = ffw(ep_t2g_frame, 0, 4 + i);
        if (rx_m == 64'(CN_MSG_RESET_PHASE_ACK)) begin
          ck(rx_w[0] == 64'(ph) && rx_w[1] == rgen, "reset_ack: phase/gen match");
          ep_t2g_ready[0] = 1'b1;
          tick();
          ep_t2g_ready[0] = 1'b0;
          arm_same_cycle_poison = 1'b0;
          return;
        end else begin
          ep_t2g_ready[0] = 1'b1; tick(); ep_t2g_ready[0] = 1'b0;
        end
      end else begin
        tick();
      end
      guard++;
    end
    arm_same_cycle_poison = 1'b0;
    ck(1'b0, "reset_ack: timeout waiting for RESET_PHASE_ACK");
  endtask

  task automatic send_pb(input word_t mtype, input int unsigned nwords);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, mtype);
    f = sw(f, 1, 64'(nwords));
    f = sw(f, 2, 64'(pb_seq));
    pb_seq++;
    for (int unsigned i = 0; i < nwords; i++) f = sw(f, 4 + i, pl[i]);
    pb_g2t_frame = f;
    pb_g2t_words = 5'(CN_HEADER_WORDS + nwords);
    pb_g2t_valid = 1'b1;
    #1;
    while (!pb_g2t_ready) tick();
    tick();
    pb_g2t_valid = 1'b0;
  endtask

  task automatic send_pb_blob4();
    // 32 zero bytes = 4 words
    pb_g2t_frame = '0;
    pb_g2t_words = 5'd4;
    pb_g2t_valid = 1'b1;
    #1;
    while (!pb_g2t_ready) tick();
    tick();
    pb_g2t_valid = 1'b0;
  endtask

  task automatic recv_pb(output word_t mtype, output word_t hnd_out);
    int guard;
    guard = 0;
    while (!pb_t2g_valid && guard < 400) begin tick(); guard++; end
    ck(pb_t2g_valid, "pb_recv: timeout");
    mtype = pb_t2g_frame[0 +: 64];
    hnd_out = pb_hnd;
    pb_t2g_ready = 1'b1;
    tick();
    pb_t2g_ready = 1'b0;
  endtask

  task automatic cold_install_32b(
    input word_t pid, input [255:0] pkg, input word_t ep, input word_t slot_addr
  );
    word_t mt, hnd;
    clear_pl();
    pl[0] = pid; pl[1] = PROG_VER;
    pl[2] = pkg[0 +: 64]; pl[3] = pkg[64 +: 64]; pl[4] = pkg[128 +: 64]; pl[5] = pkg[192 +: 64];
    pl[6] = ep; pl[7] = slot_addr;
    send_pb(64'(CN_MSG_PROGRAM_INSTALL), CN_WORDS_PROGRAM_INSTALL);
    recv_pb(mt, hnd);
    ck(mt == 64'(CN_MSG_PROGRAM_READ_REQ), "install: expected READ_REQ");
    clear_pl();
    pl[0] = pid; pl[1] = PROG_VER;
    pl[2] = pkg[0 +: 64]; pl[3] = pkg[64 +: 64]; pl[4] = pkg[128 +: 64]; pl[5] = pkg[192 +: 64];
    pl[6] = ep; pl[7] = 64'd32;
    send_pb(64'(CN_MSG_PROGRAM_READ_RESP), CN_WORDS_PROGRAM_READ_RESP);
    send_pb_blob4();
    recv_pb(mt, hnd);
    ck(mt == 64'(CN_MSG_PROGRAM_INSTALL_ACK), "install: expected INSTALL_ACK");
    clear_pl();
    pl[0] = pid; pl[1] = PROG_VER;
    pl[2] = pkg[0 +: 64]; pl[3] = pkg[64 +: 64]; pl[4] = pkg[128 +: 64]; pl[5] = pkg[192 +: 64];
    pl[6] = ep; pl[7] = hnd;
    send_pb(64'(CN_MSG_PROGRAM_READY), CN_WORDS_PROGRAM_READY);
    repeat (20) tick();
  endtask

  // Minimal valid V4 1-chain VRF table (112 words, matching tb_cu_v4_tables.sv one_chain_v4).
  function automatic word_t one_chain_v4_word(input int pos);
    int row_num, field_no;
    if (pos < 13) begin
      case (pos)
        0: return 64'd8192;
        3, 4, 7, 8: return 64'd1;
        5, 6: return 64'd3;
        default: return 64'd0;
      endcase
    end
    if (pos < 16) begin
      case (pos - 13)
        0: return 64'd1;
        2: return 64'd256;
        default: return 64'd0;
      endcase
    end
    if (pos < 58) begin
      row_num = (pos - 16) / 14;
      field_no = (pos - 16) % 14;
      if (field_no == 12) return 64'(row_num);
      if (row_num == 0) return field_no == 0 ? 64'd1 : (field_no == 8 ? 64'd256 : 64'd0);
      if (row_num == 1) return 64'(field_no == 2 || field_no == 9);
      if (field_no == 3) return 64'd1;
      if (field_no == 13) return 64'd2;
      return 64'd0;
    end
    if (pos < 82) begin
      row_num = (pos - 58) / 8;
      field_no = (pos - 58) % 8;
      case (field_no)
        0: return 64'd0;
        1, 2, 3: return 64'(field_no == 1 + row_num);
        4: return 64'(4 + row_num * 4);
        5: return 64'(8 + row_num * 4);
        6: return row_num == 1 ? 64'd16450 : 64'd16417;
        default: return row_num == 1 ? 64'd457 : 64'd210;
      endcase
    end
    if (pos < 88) begin
      case (pos - 82)
        1: return 64'd256;
        3: return 64'd4096;
        4, 5: return 64'd1;
        default: return 64'd0;
      endcase
    end
    case (pos - 88)
      3: return 64'd16;
      4: return 64'd16;
      5: return 64'd32;
      6: return 64'hffff;
      7: return 64'hffff;
      default: return 64'd0;
    endcase
  endfunction

  task automatic stream_min_v4_table();
    tbl_setup = 1'b1; tick(); tbl_setup = 1'b0;
    tbl_count = 11'd112;
    for (int i = 0; i < 112; i++) begin
      tbl_valid = 1'b1;
      tbl_idx = 11'(i);
      tbl_word = one_chain_v4_word(i);
      #1;
      ck(tbl_ready, "tables: stream ready");
      tick();
    end
    tbl_valid = 1'b0;
  endtask

  word_t c_fault_seen;
  word_t mt_tmp, hnd_tmp;
  word_t arena0;

  initial begin
    checks = 0;
    g2t_seq = 0;
    pb_seq = 0;
    rst_n = 1'b0;
    repeat (3) tick();
    rst_n = 1'b1;
    repeat (2) tick();

    // =======================================================================
    // TEST 1: Endpoint + cu_v4_late_echo_gate + ctrl_fwd_consumer
    // =======================================================================
    clear_pl(); pl[0] = 64'd1;
    send_ctrl(64'(CN_MSG_RUN_BEGIN), CN_WORDS_RUN_BEGIN);
    repeat (2) tick();

    // Admit ctx0 (lgen=1, tid=100, gen=10)
    admit_slot(64'd1, 0, 64'd100, 64'd1, 64'd10, 64'd0);
    arena0 = ep_place_arena_gen[0 +: 64];

    // 1a. Stale/unmatched CANCEL_TASK (settled old gen) -> stale_cancels_o increments, ctx0 unaffected!
    clear_pl(); fill_key(64'd1, 0, 64'd999); pl[5] = 64'd0; pl[6] = 64'd3;
    send_ctrl(64'(CN_MSG_CANCEL_TASK), CN_WORDS_CANCEL_TASK);
    repeat (3) tick();
    ck(ep_stale_cancels == 64'd1, "stale_cancel_route: unmatched old-gen CANCEL_TASK must increment stale_cancels_o");
    ck(ep_ctx_accepted[0] && !ep_ctx_cancelled[0], "stale_cancel_route: live ctx0 must remain unaffected");

    // 1b. Conflicting CANCEL_TASK (live TaskKey, wrong ctx_gen=9 != 10) -> cancel_fault_o pulses, ctx0 unaffected!
    c_fault_seen = 64'd0;
    clear_pl(); fill_key(64'd1, 0, 64'd100); pl[5] = 64'd0; pl[6] = 64'd9;
    begin : conflict_send
      logic [FRAME_W-1:0] f;
      f = '0;
      f = sw(f, 0, 64'(CN_MSG_CANCEL_TASK));
      f = sw(f, 1, 64'(CN_WORDS_CANCEL_TASK));
      f = sw(f, 2, 64'(g2t_seq));
      g2t_seq++;
      for (int i = 0; i < CN_WORDS_CANCEL_TASK; i++) f = sw(f, 4 + i, pl[i]);
      ep_g2t_frame[0 +: FRAME_W] = f;
      ep_g2t_words[0 +: 5] = 5'(CN_HEADER_WORDS + CN_WORDS_CANCEL_TASK);
      ep_g2t_valid[0] = 1'b1;
      #1;
      while (!ep_g2t_ready[0]) tick();
      tick();
      ep_g2t_valid[0] = 1'b0;
      for (int k = 0; k < 4; k++) begin
        #1;
        if (ep_cancel_fault) c_fault_seen = c_fault_seen + 64'd1;
        tick();
      end
    end
    ck(c_fault_seen == 64'd1, "cancel_conflict: mismatched ctx_gen on live TaskKey must pulse cancel_fault_o");
    ck(ep_ctx_accepted[0] && !ep_ctx_cancelled[0], "cancel_conflict: mismatched ctx_gen must NOT cancel live ctx0");

    // 1c. Stale/bad-meta RETIRE (before RETIRE_READY, wrong tile_id / wrong ctx_gen) -> stale_retires_o++
    clear_pl(); fill_key(64'd1, 0, 64'd100);
    pl[5] = TILE_ID_CONST; pl[6] = 64'd0; pl[7] = 64'd10; pl[8] = arena0;
    send_ctrl(64'(CN_MSG_RETIRE), CN_WORDS_RETIRE);
    repeat (2) tick();
    ck(ep_stale_retires == 64'd1 && ep_ctx_accepted[0], "retire_meta_guard: RETIRE before RETIRE_READY must drop and count");

    // Trigger RETIRE_READY on ctx0 via task_ret_valid_i
    ep_ret_owner.ctx = '{tile_id: TILE_ID_CONST, ctx_slot: 64'd0, ctx_generation: 64'd10};
    ep_ret_owner.task_key = '{launch_generation: 64'd1, root_launch_generation: 64'd1,
                              dispatch_ordinal: 64'd0, task_id: 64'd100, context_handle: 64'd0};
    ep_ret_valid = 1'b1; tick(); ep_ret_valid = 1'b0;
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_RETIRE_READY), "retire_meta_guard: expected RETIRE_READY");

    // Now send RETIRE with wrong ctx_gen (9 != 10) -> MUST drop (kills v4-16-drop-ctx-gen-eq!)
    clear_pl(); fill_key(64'd1, 0, 64'd100);
    pl[5] = TILE_ID_CONST; pl[6] = 64'd0; pl[7] = 64'd9; pl[8] = arena0;
    send_ctrl(64'(CN_MSG_RETIRE), CN_WORDS_RETIRE);
    repeat (2) tick();
    ck(ep_stale_retires == 64'd2 && ep_ctx_accepted[0], "retire_meta_guard: old ctx_gen RETIRE must drop");

    // Send RETIRE with wrong arena_gen -> MUST drop (kills v4-16-drop-retire-meta!)
    clear_pl(); fill_key(64'd1, 0, 64'd100);
    pl[5] = TILE_ID_CONST; pl[6] = 64'd0; pl[7] = 64'd10; pl[8] = arena0 + 64'd99;
    send_ctrl(64'(CN_MSG_RETIRE), CN_WORDS_RETIRE);
    repeat (2) tick();
    ck(ep_stale_retires == 64'd3 && ep_ctx_accepted[0], "retire_meta_guard: wrong arena RETIRE must drop");

    // Now send valid matched RETIRE for ctx0 -> TASK_COMPLETION retires ctx0 cleanly (live_i==0)
    clear_pl(); fill_key(64'd1, 0, 64'd100);
    pl[5] = TILE_ID_CONST; pl[6] = 64'd0; pl[7] = 64'd10; pl[8] = arena0;
    send_ctrl(64'(CN_MSG_RETIRE), CN_WORDS_RETIRE);
    recv_ep(0);
    ck(rx_m == 64'(CN_MSG_TASK_COMPLETION), "retire_meta_guard: valid matched RETIRE must emit TASK_COMPLETION");
    repeat (3) tick();
    ck(!ep_ctx_accepted[0], "retire_meta_guard: ctx0 must be cleared after valid RETIRE");

    // 1d. Send wire POISON -> poison_q latches 1; run 7-phase RESET(run_gen=1);
    // verify poison_q clears on RESUME_DONE ACK fire AND cycle T+1 RUN_BEGIN(2) succeeds!
    clear_pl(); send_ctrl(64'(CN_MSG_POISON), CN_WORDS_POISON);
    repeat (3) tick();
    ck(fc_poisoned == 1'b1, "run_begin_t1: POISON must latch group_poisoned_o");

    for (int ph = 0; ph < 6; ph++) begin
      run_reset_phase(ph, 64'd1, 1'b0);
      ck(fc_poisoned == 1'b1, "run_begin_t1: poison must stay latched before RESUME_DONE");
    end
    run_reset_phase(6, 64'd1, 1'b0);
    #1;
    ck(ep_reset_done == 1'b1 && fc_poisoned == 1'b0, "run_begin_t1: poison_q must clear atomically at cycle T RESUME_DONE");

    // Cycle T+1 back-to-back RUN_BEGIN(2)!
    clear_pl(); pl[0] = 64'd2;
    send_ctrl(64'(CN_MSG_RUN_BEGIN), CN_WORDS_RUN_BEGIN);
    repeat (2) tick();
    ck(ep_reset_done == 1'b0, "run_begin_t1: back-to-back RUN_BEGIN(2) on cycle T+1 must be accepted");

    // 1e. Second reset (run_gen=2): inject new POISON on the EXACT same cycle T as RESUME_DONE ACK fire!
    clear_pl(); send_ctrl(64'(CN_MSG_POISON), CN_WORDS_POISON);
    repeat (3) tick();
    for (int ph = 0; ph < 6; ph++) run_reset_phase(ph, 64'd2, 1'b0);
    run_reset_phase(6, 64'd2, 1'b1);
    #1;
    ck(fc_poisoned == 1'b1, "same_cycle_poison: same-cycle RESUME_DONE + new POISON must keep poison_q==1");

    // 1f. Duplicate post-resume RESUME_DONE replay while ep_reset_done==1 MUST NOT clear poison_q!
    run_reset_phase(6, 64'd2, 1'b0);
    #1;
    ck(fc_poisoned == 1'b1, "dup_resume_poison: post-resume duplicate RESUME_DONE replay must NOT clear poison_q");
    ck(!ep_proto_err, "ep_clean: zero proto_error_o");

    // =======================================================================
    // TEST 2: install_service + program_bridge partial-slot invalidate + stale PROGRAM_INVALIDATE
    // =======================================================================
    // Load trusted setups for Slot 0 (pid=1, base=0, ep=5) and Slot 1 (pid=2, base=4096, ep=5)
    is_setup_v = 1'b1;
    is_su_pid = PROG_ID_A; is_su_ver = PROG_VER; is_su_ep = PROG_EP0;
    is_su_slot = 64'd0; is_su_base = 64'd0; is_su_len = 64'd32;
    is_su_pkg = PKG_A; is_su_dig = ZERO32_SHA;
    tick();
    is_su_pid = PROG_ID_B; is_su_ver = PROG_VER; is_su_ep = PROG_EP0;
    is_su_slot = 64'd4096; is_su_base = 64'd4096; is_su_len = 64'd32;
    is_su_pkg = PKG_B; is_su_dig = ZERO32_SHA;
    tick();
    is_setup_v = 1'b0;

    // Cold-install ONLY Slot 0 at ep=5 (leave Slot 1 uninstalled!)
    cold_install_32b(PROG_ID_A, PKG_A, PROG_EP0, 64'd0);
    ck(is_resident == 2'b01 && is_ready == 2'b01 && pb_ident_valid == 2'b01, "inv_clear: Slot 0 resident/ready");
    ck(is_reset_inv_ready && pb_reset_inv_ready, "inv_clear: quiescent ready");
    ck(is_reset_inv_slot == 2'b01, "partial_slot_epoch: only Slot 0 active before invalidate");

    // Fire Phase 4 reset_invalidate_i for 1 cycle
    is_reset_inv = 1'b1; tick(); is_reset_inv = 1'b0;
    #1;
    ck(is_reset_inv_mask == 2'b01, "partial_slot_epoch: latched inv mask must be 2'b01");
    ck(is_resident == 2'b00 && is_ready == 2'b00 && pb_ident_valid == 2'b00, "inv_clear: residency & ident cleared");

    // Gen 2: Slot 0 cold-installs at ep=6 (E+1), Slot 1 STILL cold-installs at ep=5 (E)!
    cold_install_32b(PROG_ID_A, PKG_A, PROG_EP0 + 64'd1, 64'd0);
    cold_install_32b(PROG_ID_B, PKG_B, PROG_EP0, 64'd4096);
    ck(is_ready == 2'b11 && pb_ident_valid == 2'b11, "partial_slot_epoch: Slot 0(E+1) + Slot 1(E) both resident");

    // Stale PROGRAM_INVALIDATE(Slot 0, ep=5) while Slot 0 holds ep=6 -> no-op ACK, Slot 0 stays ready!
    clear_pl();
    pl[0] = PROG_ID_A; pl[1] = PROG_VER;
    pl[2] = PKG_A[0 +: 64]; pl[3] = PKG_A[64 +: 64]; pl[4] = PKG_A[128 +: 64]; pl[5] = PKG_A[192 +: 64];
    pl[6] = PROG_EP0;
    send_pb(64'(CN_MSG_PROGRAM_INVALIDATE), CN_WORDS_PROGRAM_INVALIDATE);
    recv_pb(mt_tmp, hnd_tmp);
    ck(mt_tmp == 64'(CN_MSG_INVALIDATE_ACK), "stale_prog_inv: expected noop INVALIDATE_ACK");
    ck(is_ready[0] == 1'b1 && !is_fault, "stale_prog_inv: Slot 0 at E+1 must NOT be evicted by stale E invalidate");

    // =======================================================================
    // TEST 3: cu_exec_tables same-edge reset_invalidate_i priority vs unauthorized drop
    // =======================================================================
    stream_min_v4_table();
    tbl_cam_valid = 2'b01; tbl_cam_ep = PROG_EP0;
    repeat (2) tick();
    ck(tbl_active[0] == 1'b1, "tables_same_edge_inv: Slot 0 active at E");

    // Same-edge reset_invalidate_i while live_physical[0] is STILL 1 pre-edge!
    tbl_reset_inv = 1'b1; tbl_reset_inv_slot = 2'b01;
    tick();
    tbl_reset_inv = 1'b0; tbl_reset_inv_slot = 2'b00;
    tbl_cam_valid = 2'b00;
    repeat (2) tick();
    ck(tbl_active[0] == 1'b0, "tables_same_edge_inv: inactive while uninstalled");

    // Re-install at E+1 -> MUST reactivate (NOT revoked!)
    tbl_cam_valid = 2'b01; tbl_cam_ep = PROG_EP0 + 64'd1;
    repeat (2) tick();
    ck(tbl_active[0] == 1'b1 && !tbl_fault, "tables_same_edge_inv: Slot 0 must reactivate at E+1 without revoked latch");

    // Unauthorized drop WITHOUT reset_invalidate_i -> MUST latch revoked permanently
    tbl_cam_valid = 2'b00; repeat (2) tick();
    tbl_cam_valid = 2'b01; repeat (2) tick();
    ck(tbl_active[0] == 1'b0, "tables_unauth_revoke: unauthorized drop must permanently revoke slot");

    // =======================================================================
    // TEST 4: event_table wire_comp_refused_o (source 1) + EV_DONE immutability
    // =======================================================================
    ev_alloc_k = '{ctx: '{tile_id: TILE_ID_CONST, ctx_slot: 64'd0, ctx_generation: 64'd2},
                   local_event_id: 64'd1, event_generation: 64'd2, seq: 64'd1,
                   scope: EV_SCOPE_TASK_PRIVATE};
    ev_alloc_v = 1'b1; tick();
    ev_alloc_k.local_event_id = 64'd2; tick();
    ev_alloc_v = 1'b0;

    // Complete event 1 via source 0 -> EV_DONE
    ev_comp_d[0] = '{key: '{ctx: '{tile_id: TILE_ID_CONST, ctx_slot: 64'd0, ctx_generation: 64'd2},
                            local_event_id: 64'd1, event_generation: 64'd2, seq: 64'd1,
                            scope: EV_SCOPE_TASK_PRIVATE},
                     status: EV_DONE, producer_id: CU_ACTION_PRODUCER, error_code: 64'd0};
    ev_comp_v = 2'b01; #1;
    ck(ev_cu_stored && !ev_cu_refused && !ev_wire_refused, "wire_ev_refuse: source 0 EV_DONE");
    tick();
    ev_comp_v = 2'b00;

    // Inject stale old-gen wire EVENT_NOTIFY on source 1 -> wire_comp_refused_o==1, cu_comp_refused_o==0!
    ev_comp_d[1] = '{key: '{ctx: '{tile_id: TILE_ID_CONST, ctx_slot: 64'd0, ctx_generation: 64'd1},
                            local_event_id: 64'd2, event_generation: 64'd1, seq: 64'd1,
                            scope: EV_SCOPE_TASK_PRIVATE},
                     status: EV_DONE, producer_id: 64'h2_0000_0001, error_code: 64'd0};
    ev_comp_v = 2'b10; #1;
    ck(ev_wire_refused == 1'b1 && ev_cu_refused == 1'b0,
       "wire_ev_refuse: source 1 stale notify must assert wire_comp_refused_o without cu_comp_refused_o");
    tick();
    ev_comp_v = 2'b00;

    // Pulse MARK_EVENTS: event 2 (EV_PENDING) -> EV_RESET (count=1), event 1 stays EV_DONE!
    ev_mark = 1'b1; tick(); ev_mark = 1'b0; tick();
    ev_query_k = ev_comp_d[0].key; #1;
    ck(ev_mark_cnt == 64'd1 && ev_query_v.live && ev_query_v.status == EV_DONE,
       "ev_done_immutable: EV_DONE must remain EV_DONE across MARK_EVENTS");

    $display("V4_16_PASS tb_cu_v4_cancel_reuse checks=%0d", checks);
    $finish;
  end
endmodule
