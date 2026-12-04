// tb_bf16_exec.sv — C046 (W3-04) Real RvvCore + Zvt BF16 KAT Execution, Tail 9x11,
// Controlled Drain & T-62 Reliable Completion Ordering Testbench.
//
// Consumes `c046_kat_vectors.svh` generated directly from C011 `known_vectors.json`
// (no fabricated bit values). Runs against REAL production hardware:
//   * Post-0401 `RvvCore` (`ZVT_ON` + `ZVTBF16FMM_ON` + `ZVE32F_ON` + `ZVFBFWMA_ON`)
//   * C044 `vme_region_lease` (`N=1`, `CONTEXT_COUNT=2`)
//   * C033 `event_table` (`EV_KIND_REGION_DONE`, reliable terminal record)
//   * C031 `lsu_mslot` + C029 `l1_bank` (real local LSU output leg -> L1)
//
// Verifies:
//   1. All 30 C011 cell / tk_sequence / ablation KAT vectors bitwise 0-tolerance
//      on real Zvt PE datapath (`vtfmm.alt.tvv`), checking exact FP32 bits,
//      VME-only OF/NV (`cn_ctx_zvt_fflags_o`), strict separation from RVV IEEE
//      flags (`cn_ctx_fflags_o == 0`), tk=2 vs 2x(tk=1) grouping difference,
//      and contrast against ablated models (truncate / internal RNE).
//   2. C011 `til_tail_9x11` (tm=9, tn=11, tk=2): 99 inside cells updated,
//      157 outside cells preserved at preloaded accumulator value.
//   3. Controlled Drain & T-62 Reliable Completion:
//      FINAL -> vtmv.v.t -> vfncvtbf16.f.f.w -> vse16.v (C031 lsu_mslot -> L1)
//      -> vtzero (state_free) -> vme_region_lease (region_done) -> C033 event_table.
//      Asserts strict cycle order:
//        compute_done <= state_committed <= output_visible <= state_free <= region_done <= event
//      and proves `state_free` does NOT transfer ownership to parked Context 1
//      until reliable `region_done` completes.
//
// Paired fail-first mutant target: `0401-t62-reorder-done-commit.patch` MUST FAIL here.
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_bf16_exec;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c033_event_pkg::*;
  import vme_region_pkg::*;

  `include "c046_kat_vectors.svh"

  localparam int unsigned CTX      = 2;
  localparam int unsigned CTX_BITS = 1;
  localparam int unsigned N        = 4;
  localparam logic [63:0] W3_PROD_ID = 64'h0000_0000_0000_0304;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  int cyc = 0;
  always @(posedge clk) begin
    if (!rst_n) cyc <= 0;
    else        cyc <= cyc + 1;
  end

  initial begin
    #40_000_000;
    $fatal(1, "C046_ASSERT tb_bf16_exec watchdog");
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
  logic [4:0]               async_rd_addr;
  logic [31:0]              async_rd_data;
  logic [`ROB_TAG_WIDTH-1:0] async_rd_tag;

  logic [`NUM_LSU-1:0]                    uop_lsu_valid_rvv2lsu;
  logic [`NUM_LSU-1:0]                    uop_lsu_vregfile_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][4:0]               uop_lsu_vregfile_addr_rvv2lsu;
  logic [`NUM_LSU-1:0][127:0]             uop_lsu_vregfile_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                    uop_lsu_v0_valid_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]              uop_lsu_v0_data_rvv2lsu;
  logic [`NUM_LSU-1:0]                    uop_lsu_ready_lsu2rvv = '0;
  logic [CTX-1:0]                         uop_lsu_ctx_ready_lsu2rvv = 2'b11;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_rvv2lsu;
  logic [`NUM_LSU-1:0][`ROB_TAG_WIDTH-1:0]       uop_lsu_rob_tag_rvv2lsu;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_rvv2lsu;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_rvv2lsu;
  logic [`NUM_LSU-1:0]                           uop_lsu_is_store_rvv2lsu;

  logic [`NUM_LSU-1:0]                    uop_lsu_valid_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][4:0]               uop_lsu_addr_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][127:0]             uop_lsu_wdata_lsu2rvv = '0;
  logic [`NUM_LSU-1:0]                    uop_lsu_last_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][$clog2(`VLENB):0]  uop_lsu_ff_tail_index_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_lsu2rvv = '0;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_lsu2rvv = '0;
  logic [`NUM_LSU-1:0]                           uop_lsu_txn_tag_valid_lsu2rvv = '0;
  logic [`NUM_LSU-1:0]                           uop_lsu_isolated_lsu2rvv = '0;
  logic [`NUM_LSU-1:0]                    uop_lsu_ready_rvv2lsu;

  logic                     rvv_idle;
  logic                     trap_valid_o;
  logic [2:0]               trap_reason_o;
  logic [CTX-1:0][4:0]      cn_ctx_fflags_o;
  logic [CTX-1:0]           cn_ctx_vxsat_o;
  logic [CTX-1:0][4:0]      cn_ctx_zvt_fflags_o;
  logic                     zvt_mode_fault_o;
  logic                     zvt_compute_done_o;
  logic                     zvt_state_committed_o;
  logic                     zvt_busy_o;
  logic                     vmeRtVld_o;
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
  logic [0:0]               inst_busy;
  logic [0:0][0:0]          inst_owner;
  logic [CTX-1:0]           wake_pulse;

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
    .async_rd_valid(async_rd_valid), .async_rd_addr(async_rd_addr),
    .async_rd_data(async_rd_data), .async_rd_tag(async_rd_tag),
    .async_rd_ready(1'b1), .async_frd_ready(1'b1),
    .uop_lsu_valid_rvv2lsu(uop_lsu_valid_rvv2lsu),
    .uop_lsu_vregfile_valid_rvv2lsu(uop_lsu_vregfile_valid_rvv2lsu),
    .uop_lsu_vregfile_addr_rvv2lsu(uop_lsu_vregfile_addr_rvv2lsu),
    .uop_lsu_vregfile_data_rvv2lsu(uop_lsu_vregfile_data_rvv2lsu),
    .uop_lsu_v0_valid_rvv2lsu(uop_lsu_v0_valid_rvv2lsu),
    .uop_lsu_v0_data_rvv2lsu(uop_lsu_v0_data_rvv2lsu),
    .uop_lsu_ready_lsu2rvv(uop_lsu_ready_lsu2rvv),
    .uop_lsu_ctx_ready_lsu2rvv(uop_lsu_ctx_ready_lsu2rvv),
    .uop_lsu_owner_id_rvv2lsu(uop_lsu_owner_id_rvv2lsu),
    .uop_lsu_rob_tag_rvv2lsu(uop_lsu_rob_tag_rvv2lsu),
    .uop_lsu_rob_entry_rvv2lsu(uop_lsu_rob_entry_rvv2lsu),
    .uop_lsu_flush_gen_rvv2lsu(uop_lsu_flush_gen_rvv2lsu),
    .uop_lsu_ctx_gen_rvv2lsu(uop_lsu_ctx_gen_rvv2lsu),
    .uop_lsu_is_store_rvv2lsu(uop_lsu_is_store_rvv2lsu),
    .uop_lsu_valid_lsu2rvv(uop_lsu_valid_lsu2rvv),
    .uop_lsu_addr_lsu2rvv(uop_lsu_addr_lsu2rvv),
    .uop_lsu_wdata_lsu2rvv(uop_lsu_wdata_lsu2rvv),
    .uop_lsu_last_lsu2rvv(uop_lsu_last_lsu2rvv),
    .uop_lsu_ff_tail_index_lsu2rvv(uop_lsu_ff_tail_index_lsu2rvv),
    .uop_lsu_owner_id_lsu2rvv(uop_lsu_owner_id_lsu2rvv),
    .uop_lsu_rob_entry_lsu2rvv(uop_lsu_rob_entry_lsu2rvv),
    .uop_lsu_flush_gen_lsu2rvv(uop_lsu_flush_gen_lsu2rvv),
    .uop_lsu_ctx_gen_lsu2rvv(uop_lsu_ctx_gen_lsu2rvv),
    .uop_lsu_txn_tag_valid_lsu2rvv(uop_lsu_txn_tag_valid_lsu2rvv),
    .uop_lsu_isolated_lsu2rvv(uop_lsu_isolated_lsu2rvv),
    .uop_lsu_ready_rvv2lsu(uop_lsu_ready_rvv2lsu),
    .vcsr_ready(1'b1),
    .rvv_idle(rvv_idle),
    .trap_valid_o(trap_valid_o), .trap_data_o(), .trap_reason_o(trap_reason_o),
    .cn_ctx_fflags_o(cn_ctx_fflags_o), .cn_ctx_vxsat_o(cn_ctx_vxsat_o),
    .e1_region_parked_i('0),
    .e2_accept_valid_o(e2_valid), .e2_accept_ctx_o(e2_ctx),
    .e2_accept_is_tile_o(e2_is_tile),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtVld_o(vmeRtVld_o), .vmeRt_o(), .vmeRtRdy_i(1'b1),
    .cn_ctx_zvt_fflags_o(cn_ctx_zvt_fflags_o),
    .zvt_mode_fault_o(zvt_mode_fault_o),
    .zvt_mode_fault_owner_o(),
    .zvt_mode_fault_tag_o(),
    .zvt_compute_done_o(zvt_compute_done_o),
    .zvt_state_committed_o(zvt_state_committed_o),
    .zvt_busy_o(zvt_busy_o),
`endif
    .mode_policy_reject_i('0)
  );

  // =========================================================================
  // 2. REAL C044 vme_region_lease (N=1, CTX=2) + C033 event_table + C031 lsu_mslot
  // =========================================================================
  vme_region_lease #(
    .CONTEXT_COUNT(CTX), .INSTANCES(1)
  ) u_lease (
    .clk_i(clk), .rst_ni(lease_rst_n),
    .ctx_gen_i(ctx_gen_64), .ctx_advance_gen_i('0),
    .ctx_redirect_i('0), .ctx_cancel_i('0), .ctx_fault_i('0),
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
    .region_busy_o(), .region_ended_o(), .wake_pulse_o(wake_pulse),
    .wake_inst_o(), .wake_region_id_o(),
    .obligations_closed_o(), .ctx_reusable_o(), .reuse_blocked_o(),
    .fault_valid_o(), .fault_code_o(),
    .phase_o(), .pending_valid_o(), .pending_kind_o(),
    .accepted_unsettled_o(), .ctx_region_id_o(),
    .state_free_seen_o(), .drain_record_active_o(), .drain_record_gen_o(),
    .waiter_bitmap_o(lease_waiter_bmap), .waiter_count_o(),
    .waiter_req_tick_o(), .waiter_head_seq_o(), .waiter_mode_snap_o(), .waiter_gen_o(),
    .inst_busy_o(inst_busy), .inst_owner_o(inst_owner), .inst_owner_gen_o(),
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

  // REAL C031 lsu_mslot + C029 l1_bank for local output leg (vse16.v -> L1)
  logic [CTX-1:0]  lsu_req_valid = '0, lsu_req_ready;
  request_t        lsu_req [CTX];
  logic [CTX-1:0]  lsu_rsp_valid, lsu_rsp_ready = '0;
  c031_lsu_pkg::completion_t lsu_rsp [CTX];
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
    .cancel_i('0), .cancel_generation_i('{16'd0, 16'd0}),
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

  // =========================================================================
  // 3. Monitors & Encoders
  // =========================================================================
  logic [31:0] last_xrf_data = '0;
  int          xrf_seen_cnt = 0;
  int          trap_cnt = 0;
  int          mode_fault_cnt = 0;
  int          t_compute_done = -1;
  int          t_state_committed = -1;
  int          t_region_done_w6 = -1;
  bit          track_t62 = 1'b0;

  always @(posedge clk) begin
    if (rst_n) begin
      if (async_rd_valid) begin
        last_xrf_data <= async_rd_data;
        xrf_seen_cnt  <= xrf_seen_cnt + 1;
      end
      if (trap_valid_o) trap_cnt <= trap_cnt + 1;
      if (zvt_mode_fault_o) mode_fault_cnt <= mode_fault_cnt + 1;
      if (track_t62) begin
        if (zvt_compute_done_o && t_compute_done < 0)
          t_compute_done <= cyc;
        if (zvt_state_committed_o && t_state_committed < 0)
          t_state_committed <= cyc;
        if (w6_rdone_vld[0] && w6_rdone_ack[0] && t_region_done_w6 < 0)
          t_region_done_w6 <= cyc;
      end
    end
  end

  function automatic logic [24:0] enc_vsetivli(input logic [9:0] zimm10, input logic [4:0] uimm5);
    return {2'b11, zimm10, uimm5, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msetmtype();
    return {7'b1000010, 5'd2, 5'd1, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_msettm();
    return {7'b1000100, 5'd1, 5'd1, 3'b111, 5'd3};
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
  function automatic logic [24:0] enc_vse32(input logic [4:0] vs3);
    return {3'b000, 1'b0, 2'b00, 1'b1, 5'd0, 5'd1, 3'b110, vs3};
  endfunction
  function automatic logic [24:0] enc_vse16(input logic [4:0] vs3);
    return {3'b000, 1'b0, 2'b00, 1'b1, 5'd0, 5'd1, 3'b101, vs3};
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
    for (int k = 0; k < n; k++) begin
      @(posedge clk);
      #1;
    end
  endtask

  task automatic issue_one(
    input int          c,
    input RVVOpCode    op,
    input logic [24:0] bits,
    input logic [31:0] rs1 = 32'd0,
    input logic [31:0] rs2 = 32'd0
  );
    int guard = 0;
    tag_seq++;
    ctx_select        = CTX_BITS'(c);
    next_rs1[0]       = rs1;
    next_rs2[0]       = rs2;
    inst_data         = '0;
    inst_data[0].rob_tag = {tag_seq[62:0], c[0]};
    inst_data[0].pc      = 32'h2000 + {tag_seq[15:0], 2'b00};
    inst_data[0].opcode  = op;
    inst_data[0].bits    = bits;
    inst_valid        = 4'b0001;
    while (!inst_ready[0] && guard < 200) begin
      tick(1);
      guard++;
    end
    if (guard >= 200) $fatal(1, "C046_ASSERT issue_one timeout");
    tick(1);
    inst_valid = '0;
  endtask

  task automatic wait_idle(input int max_cyc = 400);
    int g = 0;
    while ((!rvv_idle || zvt_busy_o) && g < max_cyc) begin
      tick(1);
      g++;
    end
    if (g >= max_cyc) $fatal(1, "C046_ASSERT wait_idle timeout (rvv_idle=%0b zvt_busy=%0b)", rvv_idle, zvt_busy_o);
    tick(2);
  endtask

  task automatic read_xrf_elem0(input int c, input logic [4:0] vs2, output logic [31:0] val);
    int prev = xrf_seen_cnt;
    int g = 0;
    issue_one(c, RVV, enc_vmv_x_s(5'd3, vs2), 32'd0, 32'd0);
    while (xrf_seen_cnt == prev && g < 200) begin
      tick(1);
      g++;
    end
    if (g >= 200) $fatal(1, "C046_ASSERT read_xrf_elem0 timeout");
    val = last_xrf_data;
  endtask

  // Capture N_BEATS 128-bit store beats from RvvCore LSU and send store completion acks
  task automatic drain_rvv_store_beats(
    input  int          n_beats,
    output logic [127:0] beats [4]
  );
    int got = 0;
    int g = 0;
    for (int i = 0; i < 4; i++) beats[i] = '0;
    while (got < n_beats && g < 400) begin
      uop_lsu_ready_lsu2rvv = {{(`NUM_LSU-1){1'b0}}, 1'b1};
      #1;
      if (uop_lsu_valid_rvv2lsu[0]) begin
        logic [`CN_OWNER_ID_WIDTH-1:0]  ow;
        logic [`ROB_DEPTH_WIDTH-1:0]    re;
        logic [`CN_FLUSH_GEN_WIDTH-1:0] fg;
        logic [15:0]                    cg;
        beats[got] = uop_lsu_vregfile_data_rvv2lsu[0];
        ow = uop_lsu_owner_id_rvv2lsu[0];
        re = uop_lsu_rob_entry_rvv2lsu[0];
        fg = uop_lsu_flush_gen_rvv2lsu[0];
        cg = uop_lsu_ctx_gen_rvv2lsu[0];
        got++;
        tick(1);
        uop_lsu_ready_lsu2rvv = '0;
        // Send completion ack back to u_lsu_remap
        uop_lsu_valid_lsu2rvv[0]         = 1'b1;
        uop_lsu_addr_lsu2rvv[0]          = '0;
        uop_lsu_wdata_lsu2rvv[0]         = '0;
        uop_lsu_last_lsu2rvv[0]          = 1'b1;
        uop_lsu_owner_id_lsu2rvv[0]      = ow;
        uop_lsu_rob_entry_lsu2rvv[0]     = re;
        uop_lsu_flush_gen_lsu2rvv[0]     = fg;
        uop_lsu_ctx_gen_lsu2rvv[0]       = cg;
        uop_lsu_txn_tag_valid_lsu2rvv[0] = 1'b1;
        uop_lsu_isolated_lsu2rvv[0]      = 1'b0;
        tick(1);
        uop_lsu_valid_lsu2rvv[0]         = 1'b0;
      end else begin
        tick(1);
      end
      g++;
    end
    uop_lsu_ready_lsu2rvv = '0;
    if (got < n_beats) $fatal(1, "C046_ASSERT drain_rvv_store_beats timeout (got %0d/%0d)", got, n_beats);
  endtask

  task automatic c031_word_op(
    input  int          c,
    input  logic        is_write,
    input  logic [31:0] addr,
    input  logic [31:0] wdata,
    output logic [31:0] rdata
  );
    int g = 0;
    lsu_seq++;
    lsu_req[c]                      = '0;
    lsu_req[c].owner.ctx_slot       = 32'(c);
    lsu_req[c].owner.ctx_generation = ctx_gen_16[c];
    lsu_req[c].owner.owner_op_seq   = 32'(lsu_seq);
    lsu_req[c].owner.subop_id       = 8'd0;
    lsu_req[c].address              = addr;
    lsu_req[c].data                 = wdata;
    lsu_req[c].byte_count           = 3'd4;
    lsu_req[c].write                = is_write;
    lsu_req_valid[c]                = 1'b1;
    while (!lsu_req_ready[c] && g < 100) begin tick(1); g++; end
    tick(1);
    lsu_req_valid[c] = 1'b0;
    g = 0;
    lsu_rsp_ready[c] = 1'b1;
    while (!lsu_rsp_valid[c] && g < 100) begin tick(1); g++; end
    rdata = lsu_rsp[c].data;
    tick(1);
    lsu_rsp_ready[c] = 1'b0;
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

  // Execute one single-cell BF16 vtfmm KAT vector on mt0 row 0 (Context 0)
  task automatic run_bf16_cell(
    input  logic [31:0] old_fp32,
    input  logic [15:0] a0,
    input  logic [15:0] b0,
    input  logic [15:0] a1,
    input  logic [15:0] b1,
    input  logic [2:0]  tk_val,
    output logic [31:0] out_fp32,
    output logic [4:0]  out_vme_fflags,
    output logic [4:0]  out_rvv_fflags
  );
    // Reset Context 0 flags ledger cleanly before each KAT
    ctx_reset[0] = 1'b1;
    tick(2);
    ctx_reset[0] = 1'b0;
    tick(2);

    // 1. Preload mt0 row 0 with old_fp32 in FP32-MAC move shape (SEW32/LMUL4, mtwiden=1)
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd4), old_fp32, 32'd0);
    issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);

    // 2. Configure BF16 matmul shape (SEW16/LMUL2/altfmt=1 -> vtype=0x1C9, mtwiden=2)
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, tk_val, 2'd2), 32'h0000_01C9);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    // Broadcast a0->v8..v9, a1->v12..v13, b0->v16..v17, b1->v20..v21
    issue_one(0, RVV, enc_vmv_v_x(5'd8),  {16'd0, a0}, 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd12), {16'd0, a1}, 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd16), {16'd0, b0}, 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd20), {16'd0, b1}, 32'd0);

    // 3. Execute REAL vtfmm.alt.tvv mt0, v8, v16
    issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
    wait_idle(400);

    out_vme_fflags = cn_ctx_zvt_fflags_o[0];
    out_rvv_fflags = cn_ctx_fflags_o[0];

    // 4. Read back mt0 row 0 element 0
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
    read_xrf_elem0(0, 5'd4, out_fp32);
    wait_idle(200);
  endtask

  // =========================================================================
  // 4. Main Test Program
  // =========================================================================
  int kat_passed = 0;
  int kat_failed = 0;
  bit tail_pass = 1'b0;
  int tail_inside_ok = 0;
  int tail_outside_ok = 0;
  bit drain_t62_pass = 1'b0;
  int t_out_vis = -1, t_sfree = -1, t_rdone = -1, t_ev = -1, t_rebind = -1;
  bit state_free_held_owner = 1'b0;
  logic [15:0] drain_l1_bf16 = 16'h0000;

  initial begin
    for (int c = 0; c < CTX; c++) begin
      lsu_req[c] = '0; cache_rsp[c] = '0; spm_req[c] = '0;
    end
    for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
    inst_data = '0;

    rst_n = 1'b0; lease_rst_n = 1'b0;
    tick(4);
    rst_n = 1'b1; lease_rst_n = 1'b1;
    tick(4);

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
    cfg_valid = 1'b1;
    while (!cfg_ready) tick(1);
    tick(1);
    cfg_valid = 1'b0;
    tick(2);

    // -----------------------------------------------------------------------
    // Part 1: All 30 C011 cell / tk_sequence / ablation KAT vectors
    // -----------------------------------------------------------------------
    for (int k = 0; k < C046_NUM_CELL_VECS; k++) begin
      logic [31:0] got_fp32;
      logic [4:0]  got_vme_ff, got_rvv_ff;
      logic [4:0]  exp_vme_ff;
      bit          ok;

      exp_vme_ff = {CELL_EXP_NV[k], 1'b0, CELL_EXP_OF[k], 1'b0, 1'b0};
      run_bf16_cell(
        CELL_OLD[k], CELL_A0[k], CELL_B0[k], CELL_A1[k], CELL_B1[k],
        CELL_TK[k], got_fp32, got_vme_ff, got_rvv_ff
      );

      ok = (got_fp32 === CELL_EXP_FP32[k]) &&
           (got_vme_ff === exp_vme_ff) &&
           (got_rvv_ff === 5'd0);

      if (CELL_IS_ABLATION[k]) begin
        ok = ok && (got_fp32 !== CELL_ABLATED_FP32[k]);
      end

      if (CELL_IS_TK_SEQ[k]) begin
        // Run two sequential tk=1 steps starting from CELL_OLD[k] and verify split differs!
        logic [31:0] step1_fp32, step2_fp32;
        logic [4:0]  f1, f2, rf1, rf2;
        run_bf16_cell(CELL_OLD[k], CELL_A0[k], CELL_B0[k], 16'd0, 16'd0, 3'd1, step1_fp32, f1, rf1);
        run_bf16_cell(step1_fp32,  CELL_A1[k], CELL_B1[k], 16'd0, 16'd0, 3'd1, step2_fp32, f2, rf2);
        ok = ok && (step2_fp32 === CELL_EXP_SPLIT_FP32[k]) && (step2_fp32 !== got_fp32);
      end

      if (ok) begin
        kat_passed++;
      end else begin
        kat_failed++;
        $display("KAT_FAIL[%0d] id=%s got=0x%08x exp=0x%08x vme_ff=0x%02x exp_ff=0x%02x rvv_ff=0x%02x",
                 k, CELL_ID[k], got_fp32, CELL_EXP_FP32[k], got_vme_ff, exp_vme_ff, got_rvv_ff);
      end
    end

    // -----------------------------------------------------------------------
    // Part 2: C011 til_tail_9x11 (tm=9, tn=11, tk=2 -> 99 inside, 157 outside)
    // -----------------------------------------------------------------------
    begin
      logic [127:0] row_beats [4];
      ctx_reset[0] = 1'b1; tick(2); ctx_reset[0] = 1'b0; tick(2);

      // Preload all 16 rows of mt0 with 0x3F800000 (1.0)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h3F80_0000, 32'd0);
      for (int r = 0; r < 16; r++) begin
        issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, r[3:0]), 32'd0);
      end
      wait_idle(400);

      // Load A0=1.0, A1=1.0, B0=2.0, B1=2.0 with full vl=16, then set tm=9, tn=11, tk=2
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd2, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_3F80, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd12), 32'h0000_3F80, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_4000, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd20), 32'h0000_4000, 32'd0);
      issue_one(0, RVV, enc_msettm(),    32'd9,  32'd0);
      issue_one(0, RVV, enc_msettn(),    32'd11, 32'd0);
      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      wait_idle(400);

      // Read back all 16 rows via vtmv.v.t + vse32.v (4x128b beats per row)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      for (int r = 0; r < 16; r++) begin
        issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, r[3:0]), 32'd0);
        issue_one(0, STORE, enc_vse32(5'd4), 32'h0000_1000, 32'd0);
        drain_rvv_store_beats(4, row_beats);
        for (int col = 0; col < 16; col++) begin
          logic [31:0] cell_val;
          cell_val = row_beats[col / 4][(col % 4) * 32 +: 32];
          if (r < 9 && col < 11) begin
            if (cell_val === 32'h40A0_0000) tail_inside_ok++;
          end else begin
            if (cell_val === 32'h3F80_0000) tail_outside_ok++;
          end
        end
      end
      wait_idle(200);
      tail_pass = (tail_inside_ok == 99) && (tail_outside_ok == 157) &&
                  (cn_ctx_zvt_fflags_o[0] == 5'd0) && (cn_ctx_fflags_o[0] == 5'd0);
    end

    // -----------------------------------------------------------------------
    // Part 3: Controlled Drain & T-62 Reliable Completion
    //   compute_done <= state_committed <= output_visible <= state_free <= region_done <= event
    // -----------------------------------------------------------------------
    begin
      logic [63:0] rid0;
      logic [127:0] vse16_beats [4];
      logic [31:0]  l1_rd;
      int g;

      // Reset lease + flags
      lease_rst_n = 1'b0; ctx_reset = '1; tick(2);
      lease_rst_n = 1'b1; ctx_reset = '0; tick(2);

      // Ctx 0 declares REGION_START + E1 grant (N=1)
      decl_wr_vld[0] = 1'b1; decl_wr_kind[0] = DECL_REGION_START; decl_wr_cid[0] = 8'd0;
      tick(1); decl_wr_vld[0] = 1'b0;
      e1_req_vld[0] = 1'b1; tick(1);
      rid0 = e1_grant_rid[0];
      e1_req_vld[0] = 1'b0;
      alloc_w6_ev(0, rid0);

      // Ctx 1 declares REGION_START + E1 request while Ctx 0 owns N=1 -> PARKED!
      decl_wr_vld[1] = 1'b1; decl_wr_kind[1] = DECL_REGION_START; decl_wr_cid[1] = 8'd0;
      tick(1); decl_wr_vld[1] = 1'b0;
      e1_req_vld[1] = 1'b1; tick(1);
      e1_req_vld[1] = 1'b0;

      // Ctx 0 seeds mt0 (consumes REGION_START at E2)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      wait_idle(200);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;

      // Load BF16 operands (1.0 * 2.0 = 2.0 -> 0x40000000 -> narrow BF16 0x4000)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_3F80, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_4000, 32'd0);
      wait_idle(200);

      // Start T-62 timestamp capture for vtfmm
      t_compute_done = -1; t_state_committed = -1; t_region_done_w6 = -1;
      track_t62 = 1'b1;
      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);
      wait_idle(400);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;

      // Controlled Drain whitelist: vtmv.v.t -> vfncvtbf16.f.f.w -> vse16.v (C031 lsu_mslot -> L1)
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;
      issue_one(0, RVV, enc_vsetivli(10'h0c9, 5'd16), 32'd0, 32'd0); // SEW16/LMUL2, vl=16
      issue_one(0, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      issue_one(0, STORE, enc_vse16(5'd24), 32'h0000_1100, 32'd0);
      drain_rvv_store_beats(2, vse16_beats);
      // Commit narrowed BF16 output through REAL C031 lsu_mslot -> L1
      c031_word_op(0, 1'b1, 32'h0000_1100, vse16_beats[0][31:0], l1_rd);
      t_out_vis = cyc;
      // Read back from REAL C031 L1 bank to prove output_visible!
      c031_word_op(0, 1'b0, 32'h0000_1100, 32'd0, l1_rd);
      drain_l1_bf16 = l1_rd[15:0];

      // state_free (vtzero cleanup) — MUST NOT transfer owner to parked Ctx 1!
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      wait_idle(200);
      op_settle_vld[0] = 1'b1; op_settle_cnt[0] = 3'd1; tick(1); op_settle_vld[0] = 1'b0;
      end_accept[0] = 1'b1; tick(1); end_accept[0] = 1'b0;
      state_free[0] = 1'b1; t_sfree = cyc; tick(1); state_free[0] = 1'b0;

      // Hold 3 cycles before region_done: verify owner is STILL 0 and Ctx 1 STILL parked!
      state_free_held_owner = 1'b1;
      for (int h = 0; h < 3; h++) begin
        if (inst_owner[0] !== 1'b0 || lease_waiter_bmap !== 2'b10) state_free_held_owner = 1'b0;
        tick(1);
      end

      // Now publish region_done -> C033 event_table -> wake/rebind to Ctx 1
      rdone_req[0] = 1'b1; tick(1); rdone_req[0] = 1'b0;
      g = 0;
      while ((t_region_done_w6 < 0 || inst_owner[0] !== 1'b1) && g < 50) begin
        if (inst_owner[0] === 1'b1 && t_rebind < 0) t_rebind = cyc;
        tick(1);
        g++;
      end
      if (inst_owner[0] === 1'b1 && t_rebind < 0) t_rebind = cyc;
      t_rdone = t_region_done_w6;

      // Query C033 event_table to confirm EV_DONE visible
      ev_query_key                    = '0;
      ev_query_key.ctx.tile_id        = 64'd0;
      ev_query_key.ctx.ctx_slot       = 64'd0;
      ev_query_key.ctx.ctx_generation = ctx_gen_64[0];
      ev_query_key.local_event_id     = rid0;
      ev_query_key.event_generation   = 64'd1;
      ev_query_key.seq                = 64'd0;
      ev_query_key.scope              = EV_SCOPE_TASK_PRIVATE;
      #1;
      if (ev_query.live && ev_query.status == EV_DONE) t_ev = cyc;
      track_t62 = 1'b0;

      drain_t62_pass =
        (t_compute_done >= 0) &&
        (t_state_committed >= 0) &&
        (t_out_vis >= 0) &&
        (t_sfree >= 0) &&
        (t_rdone >= 0) &&
        (t_ev >= 0) &&
        (t_compute_done <= t_state_committed) &&
        (t_state_committed <= t_out_vis) &&
        (t_out_vis <= t_sfree) &&
        (t_sfree <= t_rdone) &&
        (t_rdone <= t_ev) &&
        state_free_held_owner &&
        (t_rebind >= t_rdone) &&
        (t_rebind > t_sfree) &&
        (drain_l1_bf16 === 16'h4000) &&
        (lsu_inv_err === 1'b0) &&
        (trap_cnt == 0) &&
        (mode_fault_cnt == 0);
    end

    $display("C046_EXEC_JSON_BEGIN");
    $display("{");
    $display("  \"kat_total\": %0d,", C046_NUM_CELL_VECS);
    $display("  \"kat_passed\": %0d,", kat_passed);
    $display("  \"kat_failed\": %0d,", kat_failed);
    $display("  \"tail_pass\": %s,", tail_pass ? "true" : "false");
    $display("  \"tail_inside_ok\": %0d,", tail_inside_ok);
    $display("  \"tail_outside_ok\": %0d,", tail_outside_ok);
    $display("  \"drain_t62_pass\": %s,", drain_t62_pass ? "true" : "false");
    $display("  \"t_compute_done\": %0d,", t_compute_done);
    $display("  \"t_state_committed\": %0d,", t_state_committed);
    $display("  \"t_output_visible\": %0d,", t_out_vis);
    $display("  \"t_state_free\": %0d,", t_sfree);
    $display("  \"t_region_done\": %0d,", t_rdone);
    $display("  \"t_event\": %0d,", t_ev);
    $display("  \"t_owner_rebind\": %0d,", t_rebind);
    $display("  \"state_free_held_owner\": %s,", state_free_held_owner ? "true" : "false");
    $display("  \"drain_l1_bf16_hex\": \"0x%04x\",", drain_l1_bf16);
    $display("  \"overall_pass\": %s", ((kat_failed == 0) && tail_pass && drain_t62_pass) ? "true" : "false");
    $display("}");
    $display("C046_EXEC_JSON_END");

    if (kat_failed != 0 || !tail_pass || !drain_t62_pass) begin
      $fatal(1, "C046_EXEC_FAIL kat_failed=%0d tail=%0b drain_t62=%0b (t_done=%0d t_commit=%0d)",
             kat_failed, tail_pass, drain_t62_pass, t_compute_done, t_state_committed);
    end
    $finish;
  end
endmodule
