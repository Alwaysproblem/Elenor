// tb_chain_decl.sv — C045 (W3-03) Seed/chain declaration, post-FINAL drain
// whitelist, END ordering, and full F1..F8 positive+negative testbench.
//
// Instantiates REAL hardware across the full region/policy/chain stack:
//   * C045 `vme_policy_store` (loaded from Python Loader-compiled policy words)
//   * C044 `vme_region_lease` (E1 grant/park, E2 consume, W6 ack-gated release)
//   * C033 `event_table`      (W6 reliable EV_KIND_REGION_DONE / EV_ERROR store)
//   * C045 `vme_decl_front`   (mode/transition, seed/chain, drain WL, F1..F8)
//   * Post-0302 `RvvCore`     (`ZVT_ON` + `ZVE32F_ON`)
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_chain_decl;
  import c033_event_pkg::*;
  import vme_policy_pkg::*;
  import vme_region_pkg::*;

  `include "c045_loader_bundle.svh"

  localparam int unsigned CTX      = 2;
  localparam int unsigned CTX_BITS = 1;
  localparam int unsigned N        = 4;
  localparam int unsigned SLOTS    = 2;
  localparam word_t W3_PROD_ID     = 64'h0000_0000_0000_0003;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  initial begin
    #20_000_000;
    $fatal(1, "C045_ASSERT tb_chain_decl watchdog");
  end

  // =========================================================================
  // 1. REAL vme_policy_store (Slot 0 = reference multi-tile chain policy)
  // =========================================================================
  logic         pol_load_valid = 1'b0, pol_load_ready;
  logic [63:0]  pol_load_word  = '0;
  logic [SLOTS-1:0]      sim_res = 2'b00;
  logic [SLOTS*64-1:0]   sim_pid, sim_ver, sim_ep, sim_addr;
  logic [SLOTS*256-1:0]  sim_hash;
  slot_policy_t          ctx_policy [CTX];
  logic [SLOTS-1:0]      slot_pol_active;

  always_comb begin
    sim_pid  = '0; sim_ver = '0; sim_ep = '0; sim_addr = '0; sim_hash = '0;
    sim_pid[0*64 +: 64]   = PROG_PID[4];
    sim_ver[0*64 +: 64]   = PROG_VER[4];
    sim_ep[0*64 +: 64]    = PROG_EPOCH[4];
    sim_addr[0*64 +: 64]  = PROG_SLOT_ADDR[4];
    sim_hash[0*256 +: 256] = PROG_PKG_HASH[4];
  end

  vme_policy_store #(
    .SLOTS(SLOTS), .SETUP_SLOTS(4), .CONTEXT_COUNT(CTX)
  ) u_policy_store (
    .clk_i(clk), .rst_ni(rst_n),
    .policy_load_valid_i(pol_load_valid), .policy_load_ready_o(pol_load_ready),
    .load_program_id_i(PROG_PID[4]), .load_version_i(PROG_VER[4]),
    .load_package_hash_i(PROG_PKG_HASH[4]), .load_program_epoch_i(PROG_EPOCH[4]),
    .load_slot_addr_i(PROG_SLOT_ADDR[4]), .policy_load_word_i(pol_load_word),
    .is_resident_i(sim_res), .is_ready_i(sim_res), .is_slot_valid_i(sim_res),
    .slot_ident_valid_i(sim_res), .slot_ident_pid_i(sim_pid),
    .slot_ident_ver_i(sim_ver), .slot_ident_hash_i(sim_hash),
    .slot_ident_epoch_i(sim_ep), .slot_ident_addr_i(sim_addr),
    .ctx_slot_valid_i(2'b11), .ctx_slot_i('{1'b0, 1'b0}),
    .ctx_policy_o(ctx_policy),
    .slot_policy_active_o(slot_pol_active), .slot_is_vme_o(),
    .slot_drain_wl_o(), .slot_wait_ev_mask_o(),
    .policy_load_fault_o(), .policy_missing_fault_o(),
    .pmu_policy_install_cnt_o(), .pmu_policy_invalidate_cnt_o()
  );

  // =========================================================================
  // 2. REAL post-0302 RvvCore + C044 vme_region_lease + C033 event_table + C045 vme_decl_front
  // =========================================================================
  logic [CTX_BITS-1:0]      ctx_select = '0;
  logic [CTX-1:0]           ctx_reset = '0;
  logic [CTX-1:0]           ctx_flush = '0;
  logic [CTX-1:0]           ctx_cancel = '0;
  logic [CTX-1:0]           ctx_redirect = '0;
  logic [CTX-1:0]           ctx_task_exit = '0;
  logic [CTX-1:0][63:0]     ctx_gen_64 = '{64'd1, 64'd1};
  logic [CTX-1:0][15:0]     ctx_gen_16;
  always_comb for (int c = 0; c < CTX; c++) ctx_gen_16[c] = ctx_gen_64[c][15:0];

  logic [2:0]               frm = 3'd0;
  logic [N-1:0]             inst_valid = '0;
  RVVInstruction [N-1:0]    inst_data;
  logic [N-1:0]             inst_ready;
  logic [(2*N)-1:0]         reg_read_valid;
  logic [(2*N)-1:0][31:0]   reg_read_data;
  logic [N-1:0][31:0]       freg_read_data;
  logic [N-1:0][31:0]       next_rs1 = '0, next_rs2 = '0;

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      reg_read_valid <= '0; reg_read_data <= '0; freg_read_data <= '0;
    end else begin
      for (int i = 0; i < N; i++) begin
        reg_read_valid[2*i]     <= 1'b1;
        reg_read_valid[2*i + 1] <= 1'b1;
        reg_read_data[2*i]      <= next_rs1[i];
        reg_read_data[2*i + 1]  <= next_rs2[i];
        freg_read_data[i]       <= 32'd0;
      end
    end
  end

  logic                     trap_valid_o;
  logic [2:0]               trap_reason_o;
  logic [N-1:0]             mc_inst_valid, mc_clamp_viol, mc_is_tn, mc_prev_vl_nz, mc_settle_fire;
  logic [N-1:0][3:0]        mc_op_class, mc_tile_idx, e2_op_class;
  logic [N-1:0][1:0]        mc_seed_kind;
  logic [N-1:0][2:0]        mc_frm;
  RVVConfigState            mc_state [N-1:0];
  logic [N-1:0][CTX_BITS-1:0] mc_ctx;
  logic [N-1:0]             e2_valid, e2_is_tile;
  logic [N-1:0][CTX_BITS-1:0] e2_ctx;
  logic [CTX-1:0]           e2_parked_err;
  logic [N-1:0]             policy_reject;

  // Lease signals
  logic                     lease_rst_n = 1'b0;
  logic [CTX-1:0]           decl_wr_vld = '0;
  logic [CTX-1:0][2:0]      decl_wr_kind = '0;
  logic [CTX-1:0][7:0]      decl_wr_cid = '0;
  logic [CTX-1:0][2:0]      lease_decl_kind;
  logic [CTX-1:0]           end_accept = '0;
  logic [CTX-1:0]           e1_req_vld = '0;
  logic [CTX-1:0]           e1_grant, e1_park, e1_allow;
  logic [CTX-1:0][63:0]     e1_grant_rid;
  logic [CTX-1:0]           op_settle_vld = '0;
  logic [CTX-1:0][2:0]      op_settle_cnt = '0;
  logic [CTX-1:0]           state_free = '0, rdone_req = '0;
  logic [CTX-1:0]           w6_rdone_vld, w6_rdone_ack, w6_fail_vld, w6_fail_ack;
  logic [CTX-1:0][63:0]     w6_rdone_id, w6_rdone_gen, w6_fail_id, w6_fail_gen;
  logic [CTX-1:0][4:0]      w6_fail_code;
  logic [CTX-1:0][2:0]      lease_phase;
  logic [CTX-1:0]           lease_fault_vld;
  logic [CTX-1:0][4:0]      lease_fault_code;
  logic [CTX-1:0]           lease_waiter_bmap;
  logic [CTX-1:0][6:0]      lease_unsettled;
  logic [CTX-1:0]           df_fault_pulse, df_failed;
  logic [CTX-1:0][5:0]      df_fault_code;
  logic [CTX-1:0][3:0]      df_fault_group;
  logic [CTX-1:0][15:0]     df_tile_seeded;
  logic [CTX-1:0][POL_MAX_CHAINS-1:0][1:0] df_chain_state;
  logic [CTX-1:0]           df_drain_active, df_end_accepted, df_open_chain_any;

  // Map PDECL_CHAIN_FIRST_FINAL (6) -> DECL_CHAIN_FINAL (5) for vme_region_lease
  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      lease_decl_kind[c] = (decl_wr_kind[c] == PDECL_CHAIN_FIRST_FINAL)
                           ? DECL_CHAIN_FINAL : decl_wr_kind[c];
    end
  end

  logic [CTX-1:0]       lease_e2_vld;
  logic [CTX-1:0][2:0]  lease_e2_cnt;
  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      int cnt;
      cnt = 0;
      for (int i = 0; i < N; i++) begin
        if (e2_valid[i] && e2_is_tile[i] && (int'(e2_ctx[i]) == c)) cnt++;
      end
      lease_e2_vld[c] = (cnt > 0);
      lease_e2_cnt[c] = cnt[2:0];
    end
  end

  RvvCore #(
    .N(N), .CONTEXT_COUNT(CTX), .CTX_BITS(CTX_BITS)
  ) u_rvv (
    .clk(clk), .rstn(rst_n),
    .ctx_select(ctx_select), .ctx_reset(ctx_reset),
    .vstart_update_valid('0), .vstart_update_data('0),
    .vxrm(2'b00), .vxsat(1'b0), .frm(frm),
    .flush(1'b0), .ctx_flush(ctx_flush), .ctx_cancel(ctx_cancel), .ctx_gen(ctx_gen_16),
    .inst_valid(inst_valid), .inst_data(inst_data), .inst_ready(inst_ready),
    .reg_read_valid(reg_read_valid), .reg_read_data(reg_read_data),
    .freg_read_data(freg_read_data),
    .async_rd_ready(1'b1), .async_frd_ready(1'b1),
    .uop_lsu_ready_lsu2rvv('1),
    .uop_lsu_valid_lsu2rvv('0), .uop_lsu_addr_lsu2rvv('0),
    .uop_lsu_wdata_lsu2rvv('0), .uop_lsu_last_lsu2rvv('0),
    .uop_lsu_ff_tail_index_lsu2rvv('0),
    .vcsr_ready(1'b1),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtRdy_i(1'b1),
`endif
    .mode_check_state_o(mc_state),
    .mode_check_ctx_o(mc_ctx),
    .mode_policy_reject_i(policy_reject),
    .trap_valid_o(trap_valid_o), .trap_data_o(), .trap_reason_o(trap_reason_o),
    .e1_region_parked_i(lease_waiter_bmap | e1_park),
    .e2_accept_valid_o(e2_valid), .e2_accept_ctx_o(e2_ctx),
    .e2_accept_is_tile_o(e2_is_tile), .e2_parked_accept_err_o(e2_parked_err),
    .mode_check_inst_valid_o(mc_inst_valid),
    .mode_check_op_class_o(mc_op_class),
    .mode_check_tile_idx_o(mc_tile_idx),
    .mode_check_seed_kind_o(mc_seed_kind),
    .mode_check_frm_o(mc_frm),
    .mode_check_clamp_viol_o(mc_clamp_viol),
    .mode_check_mset_is_tn_o(mc_is_tn),
    .mode_check_prev_vl_nz_o(mc_prev_vl_nz),
    .mode_check_settle_fire_o(mc_settle_fire),
    .e2_accept_op_class_o(e2_op_class)
  );

  vme_region_lease #(
    .CONTEXT_COUNT(CTX), .INSTANCES(1)
  ) u_lease (
    .clk_i(clk), .rst_ni(lease_rst_n),
    .ctx_gen_i(ctx_gen_64), .ctx_advance_gen_i('0),
    .ctx_redirect_i(ctx_redirect), .ctx_cancel_i(ctx_cancel),
    .ctx_fault_i(df_fault_pulse),
    .decl_wr_valid_i(decl_wr_vld), .decl_wr_kind_i(lease_decl_kind),
    .decl_wr_chain_id_i(decl_wr_cid),
    .end_accept_i(end_accept),
    .e1_req_valid_i(e1_req_vld), .e1_head_op_seq_i('{64'd1, 64'd1}),
    .e1_mode_snapshot_i('{64'd0, 64'd0}),
    .e1_grant_o(e1_grant), .e1_park_o(e1_park), .e1_allow_o(e1_allow),
    .e1_grant_inst_o(), .e1_grant_region_id_o(e1_grant_rid),
    .e2_accept_valid_i(lease_e2_vld), .e2_accept_count_i(lease_e2_cnt),
    .op_settle_valid_i(op_settle_vld), .op_settle_count_i(op_settle_cnt),
    .state_free_i(state_free), .region_done_req_i(rdone_req),
    .w6_region_done_valid_o(w6_rdone_vld), .w6_region_done_id_o(w6_rdone_id),
    .w6_region_done_gen_o(w6_rdone_gen), .w6_region_done_ack_i(w6_rdone_ack),
    .w6_fail_term_valid_o(w6_fail_vld), .w6_fail_term_id_o(w6_fail_id),
    .w6_fail_term_gen_o(w6_fail_gen), .w6_fail_term_code_o(w6_fail_code),
    .w6_fail_term_ack_i(w6_fail_ack),
    .region_busy_o(), .region_ended_o(), .wake_pulse_o(),
    .wake_inst_o(), .wake_region_id_o(),
    .obligations_closed_o(), .ctx_reusable_o(), .reuse_blocked_o(),
    .fault_valid_o(lease_fault_vld), .fault_code_o(lease_fault_code),
    .phase_o(lease_phase), .pending_valid_o(), .pending_kind_o(),
    .accepted_unsettled_o(lease_unsettled), .ctx_region_id_o(),
    .state_free_seen_o(), .drain_record_active_o(), .drain_record_gen_o(),
    .waiter_bitmap_o(lease_waiter_bmap), .waiter_count_o(),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(), .waiter_gen_o(),
    .inst_busy_o(), .inst_owner_o(), .inst_owner_gen_o(),
    .inst_region_id_o(), .inst_last_grant_o(),
    .pmu_grant_cnt_o(), .pmu_park_cnt_o(), .pmu_wake_cnt_o(),
    .pmu_state_free_cnt_o(), .pmu_region_done_cnt_o(), .pmu_fail_term_cnt_o(),
    .pmu_fault_cnt_o(), .pmu_consume_cnt_o(), .pmu_redirect_clear_cnt_o(),
    .pmu_grant_settled_cnt_o()
  );

  // REAL C033 W6 event_table
  logic              ev_alloc_vld = 1'b0, ev_alloc_rdy, ev_alloc_rej;
  event_key_t        ev_alloc_key;
  logic [1:0]        ev_alloc_kind;
  word_t             ev_alloc_prod, ev_alloc_fut;
  logic [1:0]        ev_comp_vld, ev_comp_rdy;
  completion_t [1:0] ev_comp;
  event_key_t        ev_query_key;
  event_view_t       ev_query;

  always_comb begin
    for (int c = 0; c < CTX; c++) begin
      ev_comp[c] = '0;
      if (w6_rdone_vld[c]) begin
        ev_comp_vld[c]                    = 1'b1;
        ev_comp[c].key.ctx.tile_id        = 64'd0;
        ev_comp[c].key.ctx.ctx_slot       = word_t'(c);
        ev_comp[c].key.ctx.ctx_generation = w6_rdone_gen[c];
        ev_comp[c].key.local_event_id     = w6_rdone_id[c];
        ev_comp[c].key.event_generation   = 64'd1;
        ev_comp[c].key.seq                = 64'd0;
        ev_comp[c].key.scope              = EV_SCOPE_TASK_PRIVATE;
        ev_comp[c].status                 = EV_DONE;
        ev_comp[c].producer_id            = W3_PROD_ID;
      end else if (w6_fail_vld[c]) begin
        ev_comp_vld[c]                    = 1'b1;
        ev_comp[c].key.ctx.tile_id        = 64'd0;
        ev_comp[c].key.ctx.ctx_slot       = word_t'(c);
        ev_comp[c].key.ctx.ctx_generation = w6_fail_gen[c];
        ev_comp[c].key.local_event_id     = w6_fail_id[c];
        ev_comp[c].key.event_generation   = 64'd1;
        ev_comp[c].key.seq                = 64'd0;
        ev_comp[c].key.scope              = EV_SCOPE_TASK_PRIVATE;
        ev_comp[c].status                 = EV_ERROR;
        ev_comp[c].producer_id            = W3_PROD_ID;
        ev_comp[c].error_code             = {59'd0, w6_fail_code[c]};
      end else begin
        ev_comp_vld[c] = 1'b0;
      end
      w6_rdone_ack[c] = w6_rdone_vld[c] && ev_comp_rdy[c];
      w6_fail_ack[c]  = w6_fail_vld[c]  && ev_comp_rdy[c];
    end
  end

  event_table #(
    .CONTEXT_COUNT(CTX), .FRONTIER(8), .OPERANDS(2), .SOURCES(2),
    .COUNTER_BITS(16), .TILE_ID(64'd0)
  ) u_w6_ev (
    .clk_i(clk), .rst_ni(lease_rst_n),
    .alloc_valid_i(ev_alloc_vld), .alloc_key_i(ev_alloc_key),
    .alloc_kind_i(ev_alloc_kind), .alloc_producer_i(ev_alloc_prod),
    .alloc_future_i(ev_alloc_fut), .alloc_ready_o(ev_alloc_rdy), .alloc_reject_o(ev_alloc_rej),
    .comp_valid_i(ev_comp_vld), .comp_i(ev_comp), .comp_ready_o(ev_comp_rdy),
    .wait_valid_i(1'b0), .wait_all_i(1'b0), .wait_ctx_i('0),
    .wait_count_i('0), .wait_keys_i('0), .wait_ready_o(), .wait_reject_o(),
    .direct_ok_o(), .direct_fail_o(), .park_o(), .armed_o(),
    .wake_ok_o(), .wake_fail_o(),
    .fault_valid_i(1'b0), .fault_ctx_i('0),
    .query_key_i(ev_query_key), .query_o(ev_query),
    .counts_o(), .counts_seen_o(),
    .mark_events_i(1'b0), .mark_count_o(),
    .abandon_events_i(1'b0), .abandon_ready_o(), .live_events_o()
  );

  logic [31:0] pmu_mchk, pmu_cfirst, pmu_ccont, pmu_cfin, pmu_csff, pmu_drain, pmu_redir;
  logic [7:0][31:0] pmu_fgrp;

  vme_decl_front #(
    .CONTEXT_COUNT(CTX), .N(N)
  ) u_decl_front (
    .clk_i(clk), .rst_ni(rst_n),
    .ctx_reset_i(ctx_reset), .ctx_gen_i(ctx_gen_64),
    .ctx_redirect_i(ctx_redirect), .ctx_cancel_i(ctx_cancel),
    .ctx_task_exit_i(ctx_task_exit), .ctx_inside_asm_block_i('0),
    .mode_check_inside_asm_block_i('0), .mode_check_inside_valid_i('0), .mode_check_range_missing_i('0),
    .ctx_policy_i(ctx_policy),
    .lease_phase_i(lease_phase), .e1_grant_i(e1_grant),
    .lease_fault_valid_i(lease_fault_vld), .lease_fault_code_i(lease_fault_code),
    .decl_wr_valid_i(decl_wr_vld), .decl_wr_kind_i(decl_wr_kind),
    .decl_wr_chain_id_i(decl_wr_cid), .end_accept_i(end_accept),
    .e2_accept_valid_i(e2_valid), .e2_accept_ctx_i(e2_ctx),
    .e2_accept_op_class_i(e2_op_class), .e2_accept_is_tile_i(e2_is_tile),
    .e2_parked_accept_err_i(e2_parked_err),
    .mode_check_inst_valid_i(mc_inst_valid),
    .mode_check_op_class_i(mc_op_class),
    .mode_check_state_i(mc_state),
    .mode_check_ctx_i(mc_ctx),
    .mode_check_tile_idx_i(mc_tile_idx),
    .mode_check_seed_kind_i(mc_seed_kind),
    .mode_check_frm_i(mc_frm),
    .mode_check_clamp_viol_i(mc_clamp_viol),
    .mode_check_mset_is_tn_i(mc_is_tn),
    .mode_check_prev_vl_nz_i(mc_prev_vl_nz),
    .mode_check_settle_fire_i(mc_settle_fire),
    .mode_policy_reject_o(policy_reject),
    .ctx_fault_pulse_o(df_fault_pulse), .ctx_failed_o(df_failed),
    .ctx_fault_code_o(df_fault_code), .ctx_fault_group_o(df_fault_group),
    .ctx_mode_state_o(), .ctx_tile_seeded_o(df_tile_seeded),
    .ctx_chain_state_o(df_chain_state), .ctx_drain_active_o(df_drain_active),
    .ctx_pending_valid_o(), .ctx_pending_kind_o(), .ctx_pending_chain_id_o(),
    .ctx_end_accepted_o(df_end_accepted), .ctx_open_chain_any_o(df_open_chain_any),
    .ctx_final_drain_wl_o(),
    .pmu_mode_check_cnt_o(pmu_mchk), .pmu_mode_trans_cnt_o(),
    .pmu_mode_restore_cnt_o(), .pmu_mode_reject_cnt_o(),
    .pmu_chain_first_cnt_o(pmu_cfirst), .pmu_chain_continue_cnt_o(pmu_ccont),
    .pmu_chain_final_cnt_o(pmu_cfin), .pmu_chain_single_ff_cnt_o(pmu_csff),
    .pmu_drain_op_cnt_o(pmu_drain), .pmu_fault_group_cnt_o(pmu_fgrp),
    .pmu_redirect_sticky_cnt_o(pmu_redir)
  );

  // =========================================================================
  // 3. Encoders & Helpers
  // =========================================================================
  int trap_cnt = 0;
  always @(posedge clk) if (rst_n && trap_valid_o) trap_cnt <= trap_cnt + 1;

  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction
  function automatic logic [24:0] enc_vtmv_tv();
    return {6'b010111, 1'b1, 5'd4, 5'd1, 3'b110, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vtmv_vt(input logic [4:0] vd);
    return {6'b010000, 1'b1, 5'b11111, 5'd1, 3'b110, vd};
  endfunction
  function automatic logic [24:0] enc_vtle();
    return {3'b000, 4'b1001, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vtfmm(input logic [3:0] tile);
    return {6'b111100, 1'b1, 5'd4, 5'd2, 3'b001, {tile, 1'b0}};
  endfunction
  function automatic logic [24:0] enc_vfncvtbf16(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b010010, 1'b1, vs2, 5'b11101, 3'b001, vd};
  endfunction
  function automatic logic [24:0] enc_vse16(input logic [4:0] vs3);
    return {3'b000, 1'b0, 2'b00, 1'b1, 5'd0, 5'd1, 3'b101, vs3};
  endfunction
  function automatic logic [24:0] enc_vadd_vv(input logic [4:0] vd, input logic [4:0] vs2, input logic [4:0] vs1);
    return {6'b000000, 1'b1, vs2, vs1, 3'b000, vd};
  endfunction

  task automatic step_clk(input int ncyc = 1);
    for (int k = 0; k < ncyc; k++) @(posedge clk);
  endtask

  task automatic fresh_subcase();
    @(negedge clk);
    lease_rst_n   = 1'b0;
    ctx_reset     = '1;
    decl_wr_vld   = '0;
    end_accept    = '0;
    e1_req_vld    = '0;
    op_settle_vld = '0;
    state_free    = '0;
    rdone_req     = '0;
    ctx_redirect  = '0;
    ctx_task_exit = '0;
    inst_valid    = '0;
    step_clk(2);
    @(negedge clk);
    lease_rst_n = 1'b1;
    ctx_reset   = '0;
    step_clk(2);
  endtask

  task automatic alloc_w6_ev(input int c, input logic [63:0] rid);
    @(negedge clk);
    ev_alloc_vld                    = 1'b1;
    ev_alloc_key                    = '0;
    ev_alloc_key.ctx.tile_id        = 64'd0;
    ev_alloc_key.ctx.ctx_slot       = word_t'(c);
    ev_alloc_key.ctx.ctx_generation = ctx_gen_64[c];
    ev_alloc_key.local_event_id     = rid;
    ev_alloc_key.event_generation   = 64'd1;
    ev_alloc_key.seq                = 64'd0;
    ev_alloc_key.scope              = EV_SCOPE_TASK_PRIVATE;
    ev_alloc_kind                   = EV_KIND_REGION_DONE;
    ev_alloc_prod                   = W3_PROD_ID;
    ev_alloc_fut                    = 64'd1;
    #1;
    if (ev_alloc_rej) $fatal(1, "C045_ASSERT W6 event_table rejected alloc for rid=%0d", rid);
    @(posedge clk);
    @(negedge clk);
    ev_alloc_vld = 1'b0;
    @(posedge clk);
  endtask

  task automatic arm_decl(input int c, input logic [2:0] kind, input logic [7:0] cid = 8'd0);
    @(negedge clk);
    decl_wr_vld[c]  = 1'b1;
    decl_wr_kind[c] = kind;
    decl_wr_cid[c]  = cid;
    @(posedge clk);
    @(negedge clk);
    decl_wr_vld[c]  = 1'b0;
    @(posedge clk);
  endtask

  logic [31:0] seq_ctr = 32'd1;
  task automatic issue_one(
    input int c,
    input RVVOpCode opc,
    input logic [24:0] bits,
    input logic [31:0] rs1,
    input logic [31:0] rs2,
    input logic [2:0]  use_frm = 3'd0
  );
    @(negedge clk);
    ctx_select           = CTX_BITS'(c);
    frm                  = use_frm;
    inst_valid           = '0;
    inst_valid[0]        = 1'b1;
    inst_data[0].pc      = {seq_ctr[29:0], 2'b00};
    inst_data[0].opcode  = opc;
    inst_data[0].bits    = bits;
    inst_data[0].rob_tag = {32'd0, seq_ctr[30:0], c[0]};
    next_rs1[0]          = rs1;
    next_rs2[0]          = rs2;
    seq_ctr              = seq_ctr + 32'd1;
    do @(posedge clk); while (!inst_ready[0]);
    @(negedge clk);
    inst_valid = '0;
    step_clk(2);
  endtask

  // Open a clean region on Context c: mset(FP32) + arm REGION_START + E1 grant + W6 alloc
  task automatic open_region(input int c, output logic [63:0] rid_out);
    issue_one(c, RVV, enc_msetmtype(), 32'd16417, 32'd210); // FP32-MAC
    arm_decl(c, PDECL_REGION_START, 8'd0);
    @(negedge clk);
    e1_req_vld[c] = 1'b1;
    #1;
    rid_out = e1_grant_rid[c];
    @(posedge clk);
    @(negedge clk);
    e1_req_vld[c] = 1'b0;
    alloc_w6_ev(c, rid_out);
  endtask

  task automatic settle_all_ops(input int c);
    while (lease_unsettled[c] > 7'd0) begin
      @(negedge clk);
      op_settle_vld[c] = 1'b1;
      op_settle_cnt[c] = 3'd1;
      @(posedge clk);
      @(negedge clk);
      op_settle_vld[c] = 1'b0;
      @(posedge clk);
    end
  endtask

  task automatic close_region_clean(input int c);
    settle_all_ops(c);
    @(negedge clk); end_accept[c] = 1'b1; @(posedge clk);
    @(negedge clk); end_accept[c] = 1'b0; @(posedge clk);
    @(negedge clk); state_free[c] = 1'b1; @(posedge clk);
    @(negedge clk); state_free[c] = 1'b0; @(posedge clk);
    @(negedge clk); rdone_req[c]  = 1'b1; @(posedge clk);
    @(negedge clk); rdone_req[c]  = 1'b0;
    step_clk(4);
  endtask

  // =========================================================================
  // 4. Test Cases & F1..F8 Paired Verifications
  // =========================================================================
  bit p01, p02, p03, p04, p05;
  bit c1_final_no_rel, c1_drain_ok, c1_end_no_rel, c1_done_ok;
  bit c2_sff_pos, c2_unseed_zero_neg, c2_unseed_partial_neg;
  bit c3_cont_no_first, c3_dup_first, c3_fin_no_first, c3_end_open;
  bit c3_acc_after_fin, c3_drain_wl_viol, c3_seed_after_fin;
  bit c4_f1_neg, c4_f2_armed, c4_f2_nested, c4_f3_touch, c4_f3_order, c4_f4_no_end, c4_f4_pre_done;
  bit c5_f5_redir_no_rebind, c5_f6_chain_mismatch, c5_f6_start_mismatch, c5_f6_unk, c5_f8_narrow, c5_a7_obs;

  initial begin
    rst_n = 1'b0;
    lease_rst_n = 1'b0;
    step_clk(5);
    rst_n = 1'b1;
    step_clk(2);

    // Load sealed reference multi-tile chain policy (PROG index 4) into Slot 0
    for (int k = 0; k < PROG_POL_LEN[4]; k++) begin
      @(negedge clk);
      pol_load_valid = 1'b1;
      pol_load_word  = PROG_POL_WORDS[4][k];
      do @(posedge clk); while (!pol_load_ready);
    end
    @(negedge clk);
    pol_load_valid = 1'b0;
    sim_res        = 2'b01; // Slot 0 resident & ready
    step_clk(3);
    if (!slot_pol_active[0]) $fatal(1, "C045_ASSERT slot 0 policy failed to activate");

    // -----------------------------------------------------------------------
    // Case 01: Full chain lifecycle (vtzero/vtmv/vtle seed -> FIRST -> CONTINUE
    //          -> FINAL -> drain whitelist -> END -> state_free -> region_done)
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid;
      int t0;
      fresh_subcase();
      t0 = trap_cnt;
      open_region(0, rid);
      // Seed chain 0 dst group (mt0 + mt1) via vtzero & vtmv.t.v, and chain 1 (mt2) via vtle
      issue_one(0, RVV,  enc_vtzero(4'd0), 32'd0, 32'd0);               // consumes REGION_START, seeds mt0
      issue_one(0, RVV,  enc_vtmv_tv(),    {1'b0, 4'd1, 27'd0}, 32'd0); // seeds mt1
      issue_one(0, LOAD, enc_vtle(),       32'd0, {1'b0, 4'd2, 27'd0}); // seeds mt2
      // Switch FP32-MAC -> BF16-MAC-TK1
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      // Chain 0: FIRST -> CONTINUE -> FINAL
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      arm_decl(0, PDECL_CHAIN_CONTINUE, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd1), 32'd0, 32'd0);
      arm_decl(0, PDECL_CHAIN_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      // FINAL MUST NOT release lease and MUST NOT auto-drain!
      c1_final_no_rel = (lease_phase[0] == PHASE_ACTIVE) && df_drain_active[0] &&
                        (df_chain_state[0][0] == CHAIN_ST_FINALIZED) && !df_failed[0];
      // Controlled drain whitelist: BF16->FP32 + vtmv.v.t + vfncvtbf16(frm=0) + vse16
      issue_one(0, RVV,   enc_msetmtype(), 32'd16417, 32'd210);
      issue_one(0, RVV,   enc_vtmv_vt(5'd4), {1'b0, 4'd0, 27'd0}, 32'd0);
      issue_one(0, RVV,   enc_vfncvtbf16(5'd8, 5'd4), 32'd0, 32'd0, 3'd0);
      issue_one(0, STORE, enc_vse16(5'd8), 32'd0, 32'd0);
      c1_drain_ok = (trap_cnt == t0) && !df_failed[0] && (pmu_drain >= 32'd3);
      // Settle ops & END: END MUST NOT release!
      settle_all_ops(0);
      @(negedge clk); end_accept[0] = 1'b1; @(posedge clk);
      @(negedge clk); end_accept[0] = 1'b0; step_clk(2);
      c1_end_no_rel = (lease_phase[0] == PHASE_END_DRAIN) && df_end_accepted[0];
      // state_free -> region_done -> W6 EV_DONE ack -> PHASE_REGION_DONE
      @(negedge clk); state_free[0] = 1'b1; @(posedge clk);
      @(negedge clk); state_free[0] = 1'b0; @(posedge clk);
      @(negedge clk); rdone_req[0]  = 1'b1; @(posedge clk);
      @(negedge clk); rdone_req[0]  = 1'b0; step_clk(4);
      ev_query_key                    = '0;
      ev_query_key.ctx.ctx_slot       = 64'd0;
      ev_query_key.ctx.ctx_generation = ctx_gen_64[0];
      ev_query_key.local_event_id     = rid;
      ev_query_key.event_generation   = 64'd1;
      ev_query_key.scope              = EV_SCOPE_TASK_PRIVATE;
      #1;
      c1_done_ok = (lease_phase[0] == PHASE_REGION_DONE) && (ev_query.status == EV_DONE);
      p01 = c1_final_no_rel && c1_drain_ok && c1_end_no_rel && c1_done_ok;
    end

    // -----------------------------------------------------------------------
    // Case 02: Single-step FIRST|FINAL positive + unseeded & partial-seeded negatives
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid;
      int t0;
      // Positive: single-step FIRST|FINAL on chain 0 with BOTH mt0 & mt1 seeded
      fresh_subcase();
      t0 = trap_cnt;
      open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      c2_sff_pos = (trap_cnt == t0) && !df_failed[0] && df_drain_active[0] &&
                   (df_chain_state[0][0] == CHAIN_ST_FINALIZED);
      close_region_clean(0);
      c2_sff_pos = c2_sff_pos && (lease_phase[0] == PHASE_REGION_DONE);

      // Negative A: CHAIN_FIRST on chain 1 (mt2) with NO seed -> PFLT_UNSEEDED_DST_TILE (F7)
      fresh_subcase();
      open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0); // seeds mt0 only (consumes START)
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd1); // chain 1 needs mt2!
      issue_one(0, RVV, enc_vtfmm(4'd2), 32'd0, 32'd0);
      c2_unseed_zero_neg = (trap_cnt > t0) && df_failed[0] &&
                           (df_fault_code[0] == PFLT_UNSEEDED_DST_TILE) &&
                           (df_fault_group[0] == FGRP_F7);

      // Negative B: Single-step FIRST|FINAL on chain 0 (needs mt0+mt1) when ONLY mt0 seeded!
      fresh_subcase();
      open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0); // only mt0 seeded, mt1 UNSEEDED!
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_FIRST_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      c2_unseed_partial_neg = (trap_cnt > t0) && df_failed[0] &&
                              (df_fault_code[0] == PFLT_UNSEEDED_DST_TILE) &&
                              (df_fault_group[0] == FGRP_F7);

      p02 = c2_sff_pos && c2_unseed_zero_neg && c2_unseed_partial_neg;
    end

    // -----------------------------------------------------------------------
    // Case 03: All F7 chain order & post-FINAL drain whitelist negatives
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid;
      int t0;
      // (a) CONTINUE without FIRST
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_CONTINUE, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      c3_cont_no_first = (trap_cnt > t0) && (df_fault_code[0] == PFLT_CONTINUE_WITHOUT_FIRST);

      // (b) Duplicate FIRST
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd1), 32'd0, 32'd0);
      c3_dup_first = (trap_cnt > t0) && (df_fault_code[0] == PFLT_DUPLICATE_FIRST);

      // (c) FINAL without FIRST
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      c3_fin_no_first = (trap_cnt > t0) && (df_fault_code[0] == PFLT_FINAL_WITHOUT_FIRST);

      // (d) END with open chain (missing FINAL)
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      @(negedge clk); end_accept[0] = 1'b1; @(posedge clk);
      @(negedge clk); end_accept[0] = 1'b0; step_clk(2);
      c3_end_open = df_failed[0] && (df_fault_code[0] == PFLT_END_WITH_OPEN_CHAIN);

      // (e) Accumulate after FINAL
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_CONTINUE, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      c3_acc_after_fin = (trap_cnt > t0) && (df_fault_code[0] == PFLT_ACCUMULATE_AFTER_FINAL);

      // (f) Non-whitelist vector op (`vadd.vv`) after FINAL during drain window
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vadd_vv(5'd4, 5'd2, 5'd1), 32'd0, 32'd0);
      c3_drain_wl_viol = (trap_cnt > t0) && (df_fault_code[0] == PFLT_DRAIN_WHITELIST_VIOL);

      // (g) Tile write (`vtzero mt0`) on finalized chain tile after FINAL
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(), {1'b0, 4'd1, 27'd0}, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), 32'd16418, 32'd457);
      arm_decl(0, PDECL_CHAIN_FIRST_FINAL, 8'd0);
      issue_one(0, RVV, enc_vtfmm(4'd0), 32'd0, 32'd0);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c3_seed_after_fin = (trap_cnt > t0) && (df_fault_code[0] == PFLT_ACCUMULATE_AFTER_FINAL);

      p03 = c3_cont_no_first && c3_dup_first && c3_fin_no_first && c3_end_open &&
            c3_acc_after_fin && c3_drain_wl_viol && c3_seed_after_fin;
    end

    // -----------------------------------------------------------------------
    // Case 04: F1, F2, F3, F4 negative proofs (paired with Case 01 positive!)
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid;
      int t0;
      // F1: touch without binding (PHASE_IDLE)
      fresh_subcase();
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c4_f1_neg = (trap_cnt > t0) && df_failed[0] &&
                  (df_fault_code[0] == PFLT_TOUCH_WITHOUT_BINDING) &&
                  (df_fault_group[0] == FGRP_F1);

      // F2a: ARMED_CONFLICT (second csrw while ARMED)
      fresh_subcase();
      arm_decl(0, PDECL_REGION_START, 8'd0);
      arm_decl(0, PDECL_REGION_START, 8'd0);
      c4_f2_armed = df_failed[0] && (df_fault_code[0] == PFLT_ARMED_CONFLICT) &&
                    (df_fault_group[0] == FGRP_F2);

      // F2b: NESTED_START (REGION_START while ACTIVE)
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      arm_decl(0, PDECL_REGION_START, 8'd0);
      c4_f2_nested = df_failed[0] && (df_fault_code[0] == PFLT_NESTED_START) &&
                     (df_fault_group[0] == FGRP_F2);

      // F3a: TOUCH_AFTER_END
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      settle_all_ops(0);
      @(negedge clk); end_accept[0] = 1'b1; @(posedge clk);
      @(negedge clk); end_accept[0] = 1'b0; step_clk(2);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c4_f3_touch = (trap_cnt > t0) && df_failed[0] &&
                    (df_fault_code[0] == PFLT_TOUCH_AFTER_END) &&
                    (df_fault_group[0] == FGRP_F3);

      // F3b: Ordering violation (state_free before END)
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      @(negedge clk); state_free[0] = 1'b1; @(posedge clk);
      @(negedge clk); state_free[0] = 1'b0; step_clk(2);
      c4_f3_order = df_failed[0] && (df_fault_code[0] == PFLT_ORDERING_VIOL) &&
                    (df_fault_group[0] == FGRP_F3);

      // F4a: Task exit without END
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      @(negedge clk); ctx_task_exit[0] = 1'b1; @(posedge clk);
      @(negedge clk); ctx_task_exit[0] = 1'b0; step_clk(2);
      c4_f4_no_end = df_failed[0] && (df_fault_code[0] == PFLT_EXIT_WITHOUT_END) &&
                     (df_fault_group[0] == FGRP_F4);

      // F4b: Task exit after END before region_done
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      settle_all_ops(0);
      @(negedge clk); end_accept[0] = 1'b1; @(posedge clk);
      @(negedge clk); end_accept[0] = 1'b0; step_clk(1);
      @(negedge clk); ctx_task_exit[0] = 1'b1; @(posedge clk);
      @(negedge clk); ctx_task_exit[0] = 1'b0; step_clk(2);
      c4_f4_pre_done = df_failed[0] && (df_fault_code[0] == PFLT_EXIT_BEFORE_REGION_DONE) &&
                       (df_fault_group[0] == FGRP_F4);

      p04 = c4_f1_neg && c4_f2_armed && c4_f2_nested && c4_f3_touch &&
            c4_f3_order && c4_f4_no_end && c4_f4_pre_done;
    end

    // -----------------------------------------------------------------------
    // Case 05: F5 (redirect between decl & target + sticky count + F1 no rebind),
    //          F6 (target class mismatch & unknown kind), F8 (narrow frm), & A7 OBS
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid;
      int t0;
      logic [31:0] redir0;
      // F5: Arm REGION_START -> redirect fires -> pending cleared + sticky count++ ->
      // subsequent vtzero does NOT silently rebind, triggers F1 TOUCH_WITHOUT_BINDING!
      fresh_subcase();
      redir0 = pmu_redir;
      issue_one(0, RVV, enc_msetmtype(), 32'd16417, 32'd210);
      arm_decl(0, PDECL_REGION_START, 8'd0);
      @(negedge clk); ctx_redirect[0] = 1'b1; @(posedge clk);
      @(negedge clk); ctx_redirect[0] = 1'b0; step_clk(1);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      c5_f5_redir_no_rebind = (pmu_redir == redir0 + 32'd1) &&
                              (trap_cnt > t0) && df_failed[0] &&
                              (df_fault_code[0] == PFLT_TOUCH_WITHOUT_BINDING);

      // F6a: CHAIN_FIRST landing on vtmv.v.t (wrong target class!) -> PFLT_TARGET_CLASS_MISMATCH
      fresh_subcase(); open_region(0, rid);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      t0 = trap_cnt;
      arm_decl(0, PDECL_CHAIN_FIRST, 8'd0);
      issue_one(0, RVV, enc_vtmv_vt(5'd4), {1'b0, 4'd0, 27'd0}, 32'd0);
      c5_f6_chain_mismatch = (trap_cnt > t0) && df_failed[0] &&
                             (df_fault_code[0] == PFLT_TARGET_CLASS_MISMATCH) &&
                             (df_fault_group[0] == FGRP_F6);

      // F6b: REGION_START landing on vtmv.v.t -> PFLT_TARGET_CLASS_MISMATCH
      fresh_subcase(); open_region(0, rid);
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vtmv_vt(5'd4), {1'b0, 4'd0, 27'd0}, 32'd0);
      c5_f6_start_mismatch = (trap_cnt > t0) && df_failed[0] &&
                             (df_fault_code[0] == PFLT_TARGET_CLASS_MISMATCH) &&
                             (df_fault_group[0] == FGRP_F6);

      // F6c: Unknown declaration kind (7) -> PFLT_UNKNOWN_KIND
      fresh_subcase();
      arm_decl(0, PDECL_UNKNOWN, 8'd0);
      c5_f6_unk = df_failed[0] && (df_fault_code[0] == PFLT_UNKNOWN_KIND) &&
                  (df_fault_group[0] == FGRP_F6);

      // F8: Narrowing vfncvtbf16 with frm=2 (RDN != 0) -> PFLT_NARROW_ILLEGAL_FRM
      fresh_subcase();
      t0 = trap_cnt;
      issue_one(0, RVV, enc_vfncvtbf16(5'd8, 5'd4), 32'd0, 32'd0, 3'd2);
      c5_f8_narrow = (trap_cnt > t0) && df_failed[0] &&
                     (df_fault_code[0] == PFLT_NARROW_ILLEGAL_FRM) &&
                     (df_fault_group[0] == FGRP_F8);

      // A7 OBS check: ALL 8 fault groups F1..F8 observed & counted + chain/drain/redirect counters
      c5_a7_obs = (pmu_fgrp[0] > 0) && (pmu_fgrp[1] > 0) && (pmu_fgrp[2] > 0) &&
                  (pmu_fgrp[3] > 0) && (pmu_fgrp[4] > 0) && (pmu_fgrp[5] > 0) &&
                  (pmu_fgrp[6] > 0) && (pmu_fgrp[7] > 0) &&
                  (pmu_redir > 0) && (pmu_cfirst > 0) && (pmu_ccont > 0) &&
                  (pmu_cfin > 0) && (pmu_csff > 0) && (pmu_drain >= 3) && (pmu_mchk > 0);

      p05 = c5_f5_redir_no_rebind && c5_f6_chain_mismatch && c5_f6_start_mismatch &&
            c5_f6_unk && c5_f8_narrow && c5_a7_obs;
    end

    // Emit structured JSON report
    begin
      bit all_ok;
      all_ok = p01 && p02 && p03 && p04 && p05;
      $display("===C045_CHAIN_JSON_BEGIN===");
      $display("{");
      $display("  \"overall_pass\": %s,", all_ok ? "true" : "false");
      $display("  \"cases\": {");
      $display("    \"01_chain_full_lifecycle_pos\": {\"pass\": %s, \"final_no_rel\": %s, \"drain_ok\": %s, \"end_no_rel\": %s, \"done_ok\": %s},",
               p01 ? "true" : "false", c1_final_no_rel ? "true" : "false", c1_drain_ok ? "true" : "false",
               c1_end_no_rel ? "true" : "false", c1_done_ok ? "true" : "false");
      $display("    \"02_single_step_first_final_and_seed\": {\"pass\": %s, \"sff_pos\": %s, \"unseed_zero_neg\": %s, \"unseed_partial_neg\": %s},",
               p02 ? "true" : "false", c2_sff_pos ? "true" : "false",
               c2_unseed_zero_neg ? "true" : "false", c2_unseed_partial_neg ? "true" : "false");
      $display("    \"03_f7_chain_order_and_drain_wl\": {\"pass\": %s, \"cont_no_first\": %s, \"dup_first\": %s, \"fin_no_first\": %s, \"end_open\": %s, \"acc_after_fin\": %s, \"drain_wl_viol\": %s, \"seed_after_fin\": %s},",
               p03 ? "true" : "false", c3_cont_no_first ? "true" : "false", c3_dup_first ? "true" : "false",
               c3_fin_no_first ? "true" : "false", c3_end_open ? "true" : "false",
               c3_acc_after_fin ? "true" : "false", c3_drain_wl_viol ? "true" : "false",
               c3_seed_after_fin ? "true" : "false");
      $display("    \"04_f1_f2_f3_f4_pairs\": {\"pass\": %s, \"f1_neg\": %s, \"f2_armed\": %s, \"f2_nested\": %s, \"f3_touch\": %s, \"f3_order\": %s, \"f4_no_end\": %s, \"f4_pre_done\": %s},",
               p04 ? "true" : "false", c4_f1_neg ? "true" : "false", c4_f2_armed ? "true" : "false",
               c4_f2_nested ? "true" : "false", c4_f3_touch ? "true" : "false",
               c4_f3_order ? "true" : "false", c4_f4_no_end ? "true" : "false",
               c4_f4_pre_done ? "true" : "false");
      $display("    \"05_f5_f6_f8_and_a7_obs\": {\"pass\": %s, \"f5_redir_no_rebind\": %s, \"f6_chain_mismatch\": %s, \"f6_start_mismatch\": %s, \"f6_unk\": %s, \"f8_narrow\": %s, \"a7_obs\": %s}",
               p05 ? "true" : "false", c5_f5_redir_no_rebind ? "true" : "false",
               c5_f6_chain_mismatch ? "true" : "false", c5_f6_start_mismatch ? "true" : "false",
               c5_f6_unk ? "true" : "false", c5_f8_narrow ? "true" : "false",
               c5_a7_obs ? "true" : "false");
      $display("  },");
      $display("  \"pmu\": {");
      $display("    \"f1\": %0d, \"f2\": %0d, \"f3\": %0d, \"f4\": %0d, \"f5\": %0d, \"f6\": %0d, \"f7\": %0d, \"f8\": %0d,",
               int'(pmu_fgrp[0]), int'(pmu_fgrp[1]), int'(pmu_fgrp[2]), int'(pmu_fgrp[3]),
               int'(pmu_fgrp[4]), int'(pmu_fgrp[5]), int'(pmu_fgrp[6]), int'(pmu_fgrp[7]));
      $display("    \"redirect_sticky\": %0d, \"chain_first\": %0d, \"chain_continue\": %0d, \"chain_final\": %0d, \"chain_sff\": %0d, \"drain_ops\": %0d",
               int'(pmu_redir), int'(pmu_cfirst), int'(pmu_ccont), int'(pmu_cfin),
               int'(pmu_csff), int'(pmu_drain));
      $display("  }");
      $display("}");
      $display("===C045_CHAIN_JSON_END===");
      if (!all_ok) $fatal(1, "C045_ASSERT tb_chain_decl FAILED");
      $finish;
    end
  end
endmodule
