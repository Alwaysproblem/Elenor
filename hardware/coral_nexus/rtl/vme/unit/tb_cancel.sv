// tb_cancel.sv — C046 (W3-04) Real RvvCore + Zvt + C044 Lease + C033 Event Table +
// C031 LSU Cancel Settlement & N=1 Peer Continuation Testbench (3 Mandatory Groups).
//
// Verifies:
//   Group 1 (`cancel_g1_stop_new_launch`):
//     Context 0 holds VME lease (N=1), queues `vtzero mt4` + `vtfmm mt0` into ZVT_RS,
//     asserts `ctx_cancel[0]` before `vtfmm mt0` launches into `zvt_pe_array`.
//     Asserts: zero PE execution (`zvt_compute_done_o` never pulses for `vtfmm`),
//     `mt0` sentinel unchanged, `cn_ctx_zvt_fflags_o[0]==0`, `zvt_busy_o` returns 0,
//     and `vme_region_lease` settles via failure path (`EV_ERROR`, never `EV_DONE`).
//     Kills mutant `0401-cancel-allows-new-launch.patch`.
//
//   Group 2 (`cancel_g2_inflight_mt_lsu_isolation`):
//     Context 0 holds VME lease (N=1), preloads `mt0` sentinel `0x40000000`, launches
//     an in-flight `vtfmm mt0` (`Inf*0 -> qNaN + NV`) + active C031 LSU store, and
//     asserts `ctx_cancel[0]` AFTER `vtfmm` is deep in `zvt_pe_block`'s pipeline.
//     Asserts: `zvt_compute_done_o` pulses (proving op was truly in-flight),
//     `zvt_pe_block` suppresses MT write (`mt0` stays `0x40000000`, NOT `0x7FC00000`),
//     `cn_ctx_zvt_fflags_o[0]==0` and `cn_ctx_zvt_fflags_o[1]==0` (no cross-Context bleed),
//     C031 LSU finishes/isolates cleanly (`lsu_inv_err==0`), `vme_region_lease` releases
//     ONLY via fail-terminal (`EV_ERROR`, never `EV_DONE`), then wakes parked Context 1.
//     Kills mutant `0401-cancel-allows-mt-write.patch`.
//
//   Group 3 (`cancel_g3_n1_peer_rvv_continues`):
//     N=1: Context 0 owns VME and enters cancel drain; Context 1 does NOT claim concurrent
//     VME occupancy, continues eligible RVV work (`vfncvtbf16.f.f.w` `nar_snan` -> `0x7FC0`,
//     `cn_ctx_fflags_o[1]=0x10`) concurrently during Context 0's cancel drain with zero
//     flag bleed into Context 0; once Context 0 settles via `EV_ERROR`, Context 1 acquires
//     VME (N=1) and runs BF16 `vtfmm` (`1.0*2.0 -> 0x40000000`) cleanly.
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_cancel;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c033_event_pkg::*;
  import vme_region_pkg::*;

  localparam int unsigned CTX      = 2;
  localparam int unsigned CTX_BITS = 1;
  localparam int unsigned N        = 4;
  localparam logic [63:0] W3_PROD_ID = 64'h0000_0000_0000_0304;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  initial begin
    #30_000_000;
    $fatal(1, "C046_ASSERT tb_cancel watchdog");
  end

  // =========================================================================
  // 1. REAL post-0401 RvvCore
  // =========================================================================
  logic [CTX_BITS-1:0]      ctx_select = '0;
  logic [CTX-1:0]           ctx_reset = '0;
  logic [CTX-1:0]           ctx_flush = '0;
  logic [CTX-1:0]           ctx_cancel = '0;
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
      reg_read_valid <= '0;
      reg_read_data  <= '0;
      freg_read_data <= '0;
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

  logic                     async_rd_valid;
  logic [31:0]              async_rd_data;
  logic [`ROB_TAG_WIDTH-1:0] async_rd_tag;
  logic                     rvv_idle;
  logic [CTX-1:0][4:0]      cn_ctx_fflags_o;
  logic [CTX-1:0][4:0]      cn_ctx_zvt_fflags_o;
  logic                     zvt_compute_done_o;
  logic                     zvt_state_committed_o;
  logic                     zvt_busy_o;
  logic [N-1:0]             e2_valid, e2_is_tile;
  logic [N-1:0][CTX_BITS-1:0] e2_ctx;

  // Lease signals
  logic                     lease_rst_n = 1'b0;
  logic [CTX-1:0]           decl_wr_vld = '0;
  logic [CTX-1:0][2:0]      decl_wr_kind = '0;
  logic [CTX-1:0][7:0]      decl_wr_cid = '0;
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
  logic [CTX-1:0]           lease_waiter_bmap;
  logic [0:0][0:0]          inst_owner;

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
    .async_rd_valid(async_rd_valid), .async_rd_addr(),
    .async_rd_data(async_rd_data), .async_rd_tag(async_rd_tag),
    .async_rd_ready(1'b1), .async_frd_ready(1'b1),
    .uop_lsu_ready_lsu2rvv('1),
    .uop_lsu_valid_lsu2rvv('0), .uop_lsu_addr_lsu2rvv('0),
    .uop_lsu_wdata_lsu2rvv('0), .uop_lsu_last_lsu2rvv('0),
    .uop_lsu_ff_tail_index_lsu2rvv('0),
    .vcsr_ready(1'b1),
    .rvv_idle(rvv_idle),
    .trap_valid_o(), .trap_data_o(), .trap_reason_o(),
    .cn_ctx_fflags_o(cn_ctx_fflags_o), .cn_ctx_vxsat_o(),
    .e1_region_parked_i('0),
    .e2_accept_valid_o(e2_valid), .e2_accept_ctx_o(e2_ctx),
    .e2_accept_is_tile_o(e2_is_tile),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtRdy_i(1'b1),
    .cn_ctx_zvt_fflags_o(cn_ctx_zvt_fflags_o),
    .zvt_compute_done_o(zvt_compute_done_o),
    .zvt_state_committed_o(zvt_state_committed_o),
    .zvt_busy_o(zvt_busy_o),
`endif
    .mode_policy_reject_i('0)
  );

  vme_region_lease #(
    .CONTEXT_COUNT(CTX), .INSTANCES(1)
  ) u_lease (
    .clk_i(clk), .rst_ni(lease_rst_n),
    .ctx_gen_i(ctx_gen_64), .ctx_advance_gen_i('0),
    .ctx_redirect_i('0), .ctx_cancel_i(ctx_cancel), .ctx_fault_i('0),
    .decl_wr_valid_i(decl_wr_vld), .decl_wr_kind_i(decl_wr_kind),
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
    .fault_valid_o(), .fault_code_o(),
    .phase_o(), .pending_valid_o(), .pending_kind_o(),
    .accepted_unsettled_o(), .ctx_region_id_o(),
    .state_free_seen_o(), .drain_record_active_o(), .drain_record_gen_o(),
    .waiter_bitmap_o(lease_waiter_bmap), .waiter_count_o(),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(), .waiter_gen_o(),
    .inst_busy_o(), .inst_owner_o(inst_owner), .inst_owner_gen_o(),
    .inst_region_id_o(), .inst_last_grant_o(),
    .pmu_grant_cnt_o(), .pmu_park_cnt_o(), .pmu_wake_cnt_o(),
    .pmu_state_free_cnt_o(), .pmu_region_done_cnt_o(), .pmu_fail_term_cnt_o(),
    .pmu_fault_cnt_o(), .pmu_consume_cnt_o(), .pmu_redirect_clear_cnt_o(),
    .pmu_grant_settled_cnt_o()
  );

  logic              ev_alloc_vld = 1'b0, ev_alloc_rdy, ev_alloc_rej;
  event_key_t        ev_alloc_key;
  logic [1:0]        ev_alloc_kind;
  word_t             ev_alloc_prod, ev_alloc_fut;
  logic [1:0]        ev_comp_vld, ev_comp_rdy;
  c033_event_pkg::completion_t [1:0] ev_comp;
  event_key_t        ev_query_key;
  event_view_t       ev_query;

  int rdone_emitted_c0 = 0;
  int fail_emitted_c0 = 0;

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

  // REAL C031 lsu_mslot for Group 2 active LSU + cancel isolation check
  logic [CTX-1:0]  lsu_req_valid = '0, lsu_req_ready;
  request_t        lsu_req [CTX];
  logic [CTX-1:0]  lsu_rsp_valid, lsu_rsp_ready = '0;
  c031_lsu_pkg::completion_t lsu_rsp [CTX];
  logic [CTX-1:0]  lsu_cancel = '0;
  logic [15:0]     lsu_cancel_gen [CTX];
  logic            cfg_valid = 1'b0, cfg_ready, cfg_reject;
  logic [31:0]     cfg_ctx = '0;
  logic [15:0]     cfg_gen = 16'd1;
  window_t         cfg_win [SLOT_COUNT];
  cache_port_request_t cp_req = '0;
  cache_response_t cache_rsp [CTX];
  spm_request_t    spm_req [CTX];
  logic            lsu_inv_err;

  lsu_mslot #(
    .CONTEXT_COUNT(CTX), .WINDOW_COUNT(SLOT_COUNT)
  ) u_c031_lsu (
    .clk(clk), .rst_n(rst_n),
    .req_valid_i(lsu_req_valid), .req_ready_o(lsu_req_ready), .req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid), .rsp_ready_i(lsu_rsp_ready), .rsp_o(lsu_rsp),
    .cancel_i(lsu_cancel), .cancel_generation_i(lsu_cancel_gen),
    .config_valid_i(cfg_valid), .config_ready_o(cfg_ready), .config_reject_o(cfg_reject),
    .config_context_i(cfg_ctx), .config_generation_i(cfg_gen), .config_windows_i(cfg_win),
    .issue_enable_i(1'b1), .cp_i(cp_req), .cp_o(), .cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_ack_o(), .profile_reject_o(), .bank_profile_o(),
    .cache_req_valid_o(), .cache_req_ready_i('1), .cache_req_o(),
    .cache_rsp_valid_i('0), .cache_rsp_ready_o(), .cache_rsp_i(cache_rsp),
    .spm_req_i(spm_req), .spm_rsp_o(),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i('0), .inv_ready_o(), .inv_bank_i('0), .inv_addr_i('0), .inv_len_i('0),
    .inv_ack_o(), .inv_rej_o(), .inv_rej_code_o(),
    .outstanding_o(), .accepted_o(), .terminal_o(),
    .wait_bank_o(), .wait_mshr_o(), .stale_o(),
    .spm_accepted_o(), .spm_terminal_o(), .bank_busy_o(),
    .invariant_error_o(lsu_inv_err)
  );

  // Monitors
  logic [31:0] last_xrf [2];
  int          xrf_cnt [2];
  int          zvt_done_cnt = 0;

  always @(posedge clk) begin
    if (rst_n) begin
      if (async_rd_valid) begin
        automatic int oc = int'(async_rd_tag[0]);
        last_xrf[oc] <= async_rd_data;
        xrf_cnt[oc]  <= xrf_cnt[oc] + 1;
      end
      if (zvt_compute_done_o) zvt_done_cnt <= zvt_done_cnt + 1;
      if (w6_rdone_vld[0] && w6_rdone_ack[0]) rdone_emitted_c0 <= rdone_emitted_c0 + 1;
      if (w6_fail_vld[0]  && w6_fail_ack[0])  fail_emitted_c0  <= fail_emitted_c0 + 1;
    end
  end

  function automatic logic [24:0] enc_vsetivli(input logic [9:0] zimm10, input logic [4:0] uimm5);
    return {2'b11, zimm10, uimm5, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msettn();
    return {7'b1000100, 5'd0, 5'd1, 3'b111, 5'd3};
  endfunction
  function automatic logic [24:0] enc_vtzero(input logic [3:0] tile);
    return {6'b010000, 1'b1, 5'b11110, 5'd0, 3'b110, {tile, 1'b0}};
  endfunction
  function automatic logic [24:0] enc_vtmv_tv(input logic [4:0] vs2);
    return {6'b010111, 1'b1, vs2, 5'd1, 3'b110, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vtmv_vt(input logic [4:0] vd);
    return {6'b010000, 1'b1, 5'b11111, 5'd1, 3'b110, vd};
  endfunction
  function automatic logic [24:0] enc_vtfmm_bf16(input logic [3:0] tile);
    return {6'b111100, 1'b1, 5'd8, 5'd16, 3'b001, {tile, 1'b1}};
  endfunction
  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vmv_x_s(input logic [4:0] rd, input logic [4:0] vs2);
    return {6'b010000, 1'b1, vs2, 5'd0, 3'b010, rd};
  endfunction
  function automatic logic [24:0] enc_vfncvtbf16(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b010010, 1'b1, vs2, 5'b11101, 3'b001, vd};
  endfunction
  function automatic logic [31:0] mk_mtype(input logic [13:0] tm, input logic [2:0] tk, input logic [1:0] mtw);
    return {8'd0, tm, 2'd0, tk, 3'd0, mtw};
  endfunction
  function automatic logic [31:0] mk_tss(input logic [3:0] tile, input logic [3:0] row);
    return {1'b0, tile, 2'b00, 1'b0, 20'd0, row};
  endfunction

  logic [63:0] tag_seq = 64'd1;
  int          lsu_seq = 0;

  task automatic tick(input int n = 1);
    for (int k = 0; k < n; k++) begin @(posedge clk); #1; end
  endtask

  task automatic issue_one(
    input int          c,
    input RVVOpCode    op,
    input logic [24:0] bits,
    input logic [31:0] rs1 = 32'd0,
    input logic [31:0] rs2 = 32'd0
  );
    int g = 0;
    tag_seq++;
    ctx_select           = CTX_BITS'(c);
    next_rs1[0]          = rs1;
    next_rs2[0]          = rs2;
    inst_data            = '0;
    inst_data[0].rob_tag = {tag_seq[62:0], c[0]};
    inst_data[0].pc      = 32'h5000 + {tag_seq[15:0], 2'b00};
    inst_data[0].opcode  = op;
    inst_data[0].bits    = bits;
    inst_valid           = 4'b0001;
    while (!inst_ready[0] && g < 200) begin tick(1); g++; end
    if (g >= 200) $fatal(1, "C046_ASSERT cancel issue_one timeout");
    tick(1);
    inst_valid = '0;
  endtask

  task automatic wait_idle(input int max_cyc = 400);
    int g = 0;
    while ((!rvv_idle || zvt_busy_o) && g < max_cyc) begin tick(1); g++; end
    if (g >= max_cyc) $fatal(1, "C046_ASSERT cancel wait_idle timeout");
    tick(2);
  endtask

  task automatic read_xrf_elem0(input int c, input logic [4:0] vs2, output logic [31:0] val);
    int prev = xrf_cnt[c];
    int g = 0;
    issue_one(c, RVV, enc_vmv_x_s(5'd3, vs2), 32'd0, 32'd0);
    while (xrf_cnt[c] == prev && g < 200) begin tick(1); g++; end
    if (g >= 200) $fatal(1, "C046_ASSERT cancel read_xrf_elem0 timeout");
    val = last_xrf[c];
  endtask

  task automatic alloc_w6_ev(input int c, input logic [63:0] rid);
    int g = 0;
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
    ev_alloc_vld                    = 1'b1;
    while (!ev_alloc_rdy && g < 40) begin tick(1); g++; end
    tick(1);
    ev_alloc_vld = 1'b0;
  endtask

  bit g1_pass = 1'b0;
  bit g2_pass = 1'b0;
  bit g3_pass = 1'b0;

  initial begin
    logic [31:0] rd_val;
    logic [63:0] rid0, rid1;
    int done_before, rdone_b, fail_b, g;

    for (int c = 0; c < CTX; c++) begin
      lsu_req[c] = '0; cache_rsp[c] = '0; spm_req[c] = '0;
      lsu_cancel_gen[c] = 16'd0;
      last_xrf[c] = '0; xrf_cnt[c] = 0;
    end
    for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
    inst_data = '0;

    rst_n = 1'b0; lease_rst_n = 1'b0; tick(4);
    rst_n = 1'b1; lease_rst_n = 1'b1; tick(4);

    // Configure C031 L1 window for Context 0: [0x1000 .. 0x1FFF] RW
    cfg_ctx = 32'd0; cfg_gen = 16'd1;
    cfg_win[0].valid        = 1'b1;
    cfg_win[0].readable     = 1'b1;
    cfg_win[0].writable     = 1'b1;
    cfg_win[0].cached       = 1'b0;
    cfg_win[0].base         = 32'h0000_1000;
    cfg_win[0].size         = 32'h0000_1000;
    cfg_win[0].spm_base     = 32'h0000_1000;
    cfg_win[0].stripe_bytes = 32'd64;
    cfg_valid = 1'b1; while (!cfg_ready) tick(1); tick(1); cfg_valid = 1'b0; tick(2);
    // =======================================================================
    // Group 1: cancel_g1_stop_new_launch
    //   Queued vtfmm in ZVT_RS MUST NOT launch into zvt_pe_array after cancel!
    // =======================================================================
    begin
      lease_rst_n = 1'b0; ctx_reset = 2'b11; tick(2);
      lease_rst_n = 1'b1; ctx_reset = 2'b00; tick(2);
      rdone_b = rdone_emitted_c0; fail_b = fail_emitted_c0;

      // Ctx 0 acquires N=1 lease
      decl_wr_vld[0] = 1'b1; decl_wr_kind[0] = DECL_REGION_START; tick(1); decl_wr_vld[0] = 1'b0;
      e1_req_vld[0] = 1'b1; tick(1); rid0 = e1_grant_rid[0]; e1_req_vld[0] = 1'b0;
      alloc_w6_ev(0, rid0);

      // Preload mt0 row 0 with sentinel 0x3F800000 (1.0)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h3F80_0000, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      // Prepare BF16 operands (2.0 * 3.0 = 6.0 -> would turn mt0 into 7.0 if launched!)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_4000, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_4040, 32'd0);
      wait_idle(300);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;

      // Queue three vtzero mt4 ops (occupy zvt_ctrl for ~12+ cycles) + vtfmm mt0 right behind them
      // so all 4 uops of vtfmm mt0 are seated in u_zvt_rs before ctx_cancel[0] pulses!
      done_before = zvt_done_cnt;
      issue_one(0, RVV, enc_vtzero(4'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      // Wait until all 4 uops of vtfmm mt0 have dispatched into u_zvt_rs while vtzero mt4 runs
      tick(6);
      // Pulse ctx_cancel[0] before vtfmm mt0 reaches zvt_pe_array launch!
      ctx_cancel[0] = 1'b1; tick(1); ctx_cancel[0] = 1'b0;
      wait_idle(400);

      // Lease settles via failure path (state_free -> fail-terminal EV_ERROR, NEVER EV_DONE!)
      state_free[0] = 1'b1; tick(1); state_free[0] = 1'b0;
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd4; tick(1); op_settle_vld[0] = 1'b0;
      tick(6);

      // Read back mt0 row 0 -> MUST STILL BE 0x3F800000, and ZERO PE compute_done!
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      read_xrf_elem0(0, 5'd4, rd_val);
      wait_idle(200);

      g1_pass =
        (zvt_done_cnt == done_before) &&
        (rd_val === 32'h3F80_0000) &&
        (cn_ctx_zvt_fflags_o[0] === 5'd0) &&
        (fail_emitted_c0 == fail_b + 1) &&
        (rdone_emitted_c0 == rdone_b);
    end

    // =======================================================================
    // Group 2: cancel_g2_inflight_mt_lsu_isolation
    //   In-flight vtfmm (Inf*0 -> qNaN + NV) canceled mid-pipeline:
    //   MT write suppressed, NV suppressed, LSU isolated, lease -> EV_ERROR -> wakes Ctx 1!
    // =======================================================================
    begin
      lease_rst_n = 1'b0; ctx_reset = 2'b11; tick(2);
      lease_rst_n = 1'b1; ctx_reset = 2'b00; tick(2);
      rdone_b = rdone_emitted_c0; fail_b = fail_emitted_c0;

      // Ctx 0 acquires N=1 lease; Ctx 1 parks waiting for N=1
      decl_wr_vld[0] = 1'b1; decl_wr_kind[0] = DECL_REGION_START; tick(1); decl_wr_vld[0] = 1'b0;
      e1_req_vld[0] = 1'b1; tick(1); rid0 = e1_grant_rid[0]; e1_req_vld[0] = 1'b0;
      alloc_w6_ev(0, rid0);

      decl_wr_vld[1] = 1'b1; decl_wr_kind[1] = DECL_REGION_START; tick(1); decl_wr_vld[1] = 1'b0;
      e1_req_vld[1] = 1'b1; tick(1); e1_req_vld[1] = 1'b0;

      // Preload mt0 row 0 with sentinel 0x40000000 (2.0)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h4000_0000, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);

      // Load Inf * 0.0 -> would write qNaN (0x7FC00000) and raise NV=1!
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_7F80, 32'd0); // +Inf
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_0000, 32'd0); // 0.0
      wait_idle(300);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;

      // Start an active C031 LSU store concurrently + launch vtfmm mt0 into PE pipeline
      lsu_seq++;
      lsu_req[0]                      = '0;
      lsu_req[0].owner.ctx_slot       = 32'd0;
      lsu_req[0].owner.ctx_generation = ctx_gen_16[0];
      lsu_req[0].owner.owner_op_seq   = 32'(lsu_seq);
      lsu_req[0].address              = 32'h0000_1200;
      lsu_req[0].data                 = 32'hDEAD_BEEF;
      lsu_req[0].byte_count           = 3'd4;
      lsu_req[0].write                = 1'b1;
      lsu_req_valid[0]                = 1'b1;

      done_before = zvt_done_cnt;
      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      lsu_req_valid[0] = 1'b0;

      // Wait until zvt_busy_o rises (vtfmm has entered PE pipeline!), then 2 more cycles
      g = 0;
      while (!zvt_busy_o && g < 100) begin tick(1); g++; end
      tick(2);

      // Assert cancel mid-flight on BOTH RvvCore/Lease AND C031 LSU
      ctx_cancel[0]     = 1'b1;
      lsu_cancel[0]     = 1'b1;
      lsu_cancel_gen[0] = ctx_gen_16[0];
      tick(1);
      ctx_cancel[0]     = 1'b0;
      lsu_cancel[0]     = 1'b0;

      // Drain C031 LSU response (accepted op finishes/isolates cleanly)
      lsu_rsp_ready[0] = 1'b1;
      g = 0;
      while (!lsu_rsp_valid[0] && g < 100) begin tick(1); g++; end
      tick(1);
      lsu_rsp_ready[0] = 1'b0;

      wait_idle(400);

      // Finish lease fail-terminal settlement -> wakes parked Ctx 1
      state_free[0] = 1'b1; tick(1); state_free[0] = 1'b0;
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;
      tick(8);

      // Read back mt0 row 0 -> MUST STILL BE 0x40000000 (NOT qNaN 0x7FC00000)!
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      read_xrf_elem0(0, 5'd4, rd_val);
      wait_idle(200);

      g2_pass =
        (zvt_done_cnt > done_before) &&        // truly was in-flight in zvt_pe_block
        (rd_val === 32'h4000_0000) &&          // MT write suppressed!
        (cn_ctx_zvt_fflags_o[0] === 5'd0) &&   // in-flight NV suppressed!
        (cn_ctx_zvt_fflags_o[1] === 5'd0) &&   // no cross-Context flag bleed
        (lsu_inv_err === 1'b0) &&
        (fail_emitted_c0 == fail_b + 1) &&
        (rdone_emitted_c0 == rdone_b) &&       // NEVER masked as EV_DONE!
        (inst_owner[0] === 1'b1);              // parked Ctx 1 granted after fail-terminal!
    end

    // =======================================================================
    // Group 3: cancel_g3_n1_peer_rvv_continues
    //   N=1: Ctx 0 cancels VME; Ctx 1 does NOT claim concurrent VME, runs eligible
    //   RVV narrowing (`nar_snan`) concurrently during Ctx 0 drain, then acquires
    //   freed N=1 VME after Ctx 0 fail-terminal and produces exact BF16 KAT result.
    // =======================================================================
    begin
      logic [31:0] c1_rvv_out, c1_vme_out;
      lease_rst_n = 1'b0; ctx_reset = 2'b11; tick(2);
      lease_rst_n = 1'b1; ctx_reset = 2'b00; tick(2);
      rdone_b = rdone_emitted_c0; fail_b = fail_emitted_c0;
      frm = 3'd0;

      // Ctx 0 acquires N=1 lease
      decl_wr_vld[0] = 1'b1; decl_wr_kind[0] = DECL_REGION_START; tick(1); decl_wr_vld[0] = 1'b0;
      e1_req_vld[0] = 1'b1; tick(1); rid0 = e1_grant_rid[0]; e1_req_vld[0] = 1'b0;
      alloc_w6_ev(0, rid0);

      // Ctx 0 launches in-flight BF16 vtfmm (Inf*0) and enters cancel
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_7F80, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_0000, 32'd0);
      wait_idle(300);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;

      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      g = 0; while (!zvt_busy_o && g < 100) begin tick(1); g++; end
      ctx_cancel[0] = 1'b1; tick(1); ctx_cancel[0] = 1'b0;

      // CONCURRENTLY while Ctx 0 drains, Ctx 1 executes eligible RVV FP work (NO VME claim!)
      issue_one(1, RVV, enc_vsetivli(10'h0d1, 5'd4), 32'd0, 32'd0);
      issue_one(1, RVV, enc_vmv_v_x(5'd4), 32'h7F80_0001, 32'd0); // sNaN
      issue_one(1, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0);
      issue_one(1, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      wait_idle(400);
      read_xrf_elem0(1, 5'd24, c1_rvv_out);

      // Settle Ctx 0 fail-terminal (EV_ERROR, NEVER EV_DONE)
      state_free[0] = 1'b1; tick(1); state_free[0] = 1'b0;
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;
      tick(6);

      // Verify Ctx 1 RVV result + flag isolation BEFORE Ctx 1 touches VME
      // Now Ctx 1 acquires freed N=1 VME lease and runs BF16 KAT (1.0 * 2.0 = 2.0)
      decl_wr_vld[1] = 1'b1; decl_wr_kind[1] = DECL_REGION_START; tick(1); decl_wr_vld[1] = 1'b0;
      e1_req_vld[1] = 1'b1; tick(1); rid1 = e1_grant_rid[1]; e1_req_vld[1] = 1'b0;
      alloc_w6_ev(1, rid1);

      issue_one(1, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(1, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(1, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(1, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(1, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(1, RVV, enc_vmv_v_x(5'd8),  32'h0000_3F80, 32'd0);
      issue_one(1, RVV, enc_vmv_v_x(5'd16), 32'h0000_4000, 32'd0);
      issue_one(1, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      wait_idle(400);
      issue_one(1, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(1, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(1, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      read_xrf_elem0(1, 5'd4, c1_vme_out);
      wait_idle(200);

      g3_pass =
        (c1_rvv_out[15:0] === 16'h7FC0) &&
        (cn_ctx_fflags_o[1] === 5'b10000) &&    // Ctx 1 RVV NV preserved
        (cn_ctx_fflags_o[0] === 5'd0) &&        // Ctx 0 RVV clean
        (cn_ctx_zvt_fflags_o[0] === 5'd0) &&    // Ctx 0 canceled VME NV suppressed
        (cn_ctx_zvt_fflags_o[1] === 5'd0) &&    // Ctx 1 VME clean
        (fail_emitted_c0 == fail_b + 1) &&
        (rdone_emitted_c0 == rdone_b) &&
        (c1_vme_out === 32'h4000_0000);         // Ctx 1 subsequent VME KAT exact!
    end

    $display("C046_CANCEL_JSON_BEGIN");
    $display("{");
    $display("  \"cancel_g1_stop_new_launch_pass\": %s,", g1_pass ? "true" : "false");
    $display("  \"cancel_g2_inflight_mt_lsu_pass\": %s,", g2_pass ? "true" : "false");
    $display("  \"cancel_g3_n1_peer_rvv_pass\": %s,", g3_pass ? "true" : "false");
    $display("  \"overall_pass\": %s", (g1_pass && g2_pass && g3_pass) ? "true" : "false");
    $display("}");
    $display("C046_CANCEL_JSON_END");

    if (!g1_pass || !g2_pass || !g3_pass) begin
      $fatal(1, "C046_CANCEL_FAIL g1=%0b g2=%0b g3=%0b", g1_pass, g2_pass, g3_pass);
    end
    $finish;
  end
endmodule
