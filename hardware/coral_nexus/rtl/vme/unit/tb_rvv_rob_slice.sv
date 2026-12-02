// C042 (W3-02) direct unit testbench: multi-Context sliced rvv_backend_rob.
// Verifies:
//   1. Independent ROB slice allocation, fullness, and bypass per Context.
//   2. Owner-routed PU writeback (same rob_entry index in ctx0 and ctx1 never collides).
//   3. Zero cross-Context HoL blocking: ctx0 full+stalled while ctx1 retires freely.
//   4. Per-Context LSU trap (trap_owner_rmp2rob) flushes ONLY the trapping slice.
`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_rvv_rob_slice;
  localparam int CTX = 2;

  logic clk = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  logic     [`CN_OWNER_ID_WIDTH-1:0]                   dp_ctx_sel;
  logic     [`NUM_DP_UOP-1:0]                          uop_valid_dp2rob;
  DP2ROB_t  [`NUM_DP_UOP-1:0]                          uop_dp2rob;
  logic     [`NUM_DP_UOP-1:0]                          uop_ready_rob2dp;
  logic                                                rob_empty;
  logic     [CTX-1:0]                                  rob_empty_ctx;
  logic     [CTX-1:0]                                  rob_full_ctx;
  logic     [`ROB_DEPTH_WIDTH-1:0]                     rob_entry_rob2dp;

  logic     [`NUM_SMPORT-1:0]                          wr_valid_pu2rob;
  PU2ROB_t  [`NUM_SMPORT-1:0]                          wr_pu2rob;
  logic     [`NUM_SMPORT-1:0][$clog2(`VLENB):0]        ff_tail_index;

  logic     [`NUM_RT_UOP-1:0]                          rd_valid_rob2rt;
  ROB2RT_t  [`NUM_RT_UOP-1:0]                          rd_rob2rt;
  logic     [`NUM_RT_UOP-1:0]                          rd_ready_rt2rob;
  logic     [CTX-1:0][`ROB_DEPTH_WIDTH-1:0]            rob_entry_rob2rt;
  ROB2DP_t  [`ROB_DEPTH-1:0]                           uop_rob2dp;

`ifdef ZVT_ON
  logic vme_lsuflush_vld;
  logic vme_lsuflush_rdy;
`endif
  logic                                                trap_valid_rmp2rob;
  logic     [`ROB_DEPTH_WIDTH-1:0]                     trap_rob_entry_rmp2rob;
  logic     [`CN_OWNER_ID_WIDTH-1:0]                   trap_owner_rmp2rob;
  logic     [`CN_FLUSH_GEN_WIDTH-1:0]                  trap_gen_rmp2rob;
  logic                                                trap_ready_rob2rmp;
`ifndef PRECISE_RVVTRAP
  logic                                                trap_valid_rvs2rvv;
`endif
  logic                                                trap_ready_rvv2rvs;
  logic                                                trap_flush_rvv;
  logic     [CTX-1:0]                                  ctx_flush_i;
  logic     [CTX-1:0]                                  ctx_cancel_i;
  logic     [CTX-1:0]                                  ctx_flush_o;
  logic     [CTX-1:0]                                  ctx_cancel_active_o;
  logic     [CTX-1:0][`CN_FLUSH_GEN_WIDTH-1:0]         ctx_flush_gen_o;

  rvv_backend_rob #(.CONTEXT_COUNT(CTX)) dut (
    .clk                    (clk),
    .rst_n                  (rst_n),
    .dp_ctx_sel             (dp_ctx_sel),
    .uop_valid_dp2rob       (uop_valid_dp2rob),
    .uop_dp2rob             (uop_dp2rob),
    .uop_ready_rob2dp       (uop_ready_rob2dp),
    .rob_empty              (rob_empty),
    .rob_empty_ctx          (rob_empty_ctx),
    .rob_full_ctx           (rob_full_ctx),
    .rob_entry_rob2dp       (rob_entry_rob2dp),
    .wr_valid_pu2rob        (wr_valid_pu2rob),
    .wr_pu2rob              (wr_pu2rob),
    .ff_tail_index          (ff_tail_index),
    .rd_valid_rob2rt        (rd_valid_rob2rt),
    .rd_rob2rt              (rd_rob2rt),
    .rd_ready_rt2rob        (rd_ready_rt2rob),
    .rob_entry_rob2rt       (rob_entry_rob2rt),
    .uop_rob2dp             (uop_rob2dp),
`ifdef ZVT_ON
    .vme_lsuflush_vld       (vme_lsuflush_vld),
    .vme_lsuflush_rdy       (vme_lsuflush_rdy),
`endif
    .trap_valid_rmp2rob     (trap_valid_rmp2rob),
    .trap_rob_entry_rmp2rob (trap_rob_entry_rmp2rob),
    .trap_owner_rmp2rob     (trap_owner_rmp2rob),
    .trap_gen_rmp2rob       (trap_gen_rmp2rob),
    .trap_ready_rob2rmp     (trap_ready_rob2rmp),
`ifndef PRECISE_RVVTRAP
    .trap_valid_rvs2rvv     (trap_valid_rvs2rvv),
`endif
    .trap_ready_rvv2rvs     (trap_ready_rvv2rvs),
    .trap_flush_rvv         (trap_flush_rvv),
    .ctx_flush_i            (ctx_flush_i),
    .ctx_cancel_i           (ctx_cancel_i),
    .ctx_flush_o            (ctx_flush_o),
    .ctx_cancel_active_o    (ctx_cancel_active_o),
    .ctx_flush_gen_o        (ctx_flush_gen_o),
    .rs_cleared_rob_cnt_i   ('0)
  );

  int err_cnt = 0;

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  task automatic clear_inputs();
    dp_ctx_sel             = '0;
    uop_valid_dp2rob       = '0;
    uop_dp2rob             = '0;
    wr_valid_pu2rob        = '0;
    wr_pu2rob              = '0;
    ff_tail_index          = '0;
    rd_ready_rt2rob        = '1;
`ifdef ZVT_ON
    vme_lsuflush_vld       = 1'b0;
`endif
    trap_valid_rmp2rob     = 1'b0;
    trap_rob_entry_rmp2rob = '0;
    trap_owner_rmp2rob     = '0;
    trap_gen_rmp2rob       = '0;
`ifndef PRECISE_RVVTRAP
    trap_valid_rvs2rvv     = 1'b0;
`endif
    ctx_flush_i            = '0;
    ctx_cancel_i           = '0;
  endtask

  task automatic push_one(input logic [`CN_OWNER_ID_WIDTH-1:0] owner, input logic [63:0] tag, input logic [4:0] vd, output logic [`ROB_DEPTH_WIDTH-1:0] allocated_idx);
    dp_ctx_sel = owner;
    #1;
    allocated_idx = rob_entry_rob2dp;
    if (!uop_ready_rob2dp[0]) begin
      $display("FAIL: push_one owner=%0d slice unexpectedly not ready", owner);
      err_cnt++;
    end
    uop_valid_dp2rob                 = '0;
    uop_valid_dp2rob[0]              = 1'b1;
    uop_dp2rob                       = '0;
    uop_dp2rob[0].rob_tag            = tag;
    uop_dp2rob[0].w_index            = vd;
    uop_dp2rob[0].w_type             = VRF;
    uop_dp2rob[0].last_uop_valid     = 1'b1;
    uop_dp2rob[0].res_updating_end   = 1'b1;
    uop_dp2rob[0].byte_type          = {`VLENB{BODY_ACTIVE}};
    uop_dp2rob[0].owner_id           = owner;
    uop_dp2rob[0].flush_gen          = ctx_flush_gen_o[owner];
    tick();
    uop_valid_dp2rob = '0;
  endtask

  task automatic wb_one_gen(input logic [`CN_OWNER_ID_WIDTH-1:0] owner, input logic [`ROB_DEPTH_WIDTH-1:0] idx, input logic [`CN_FLUSH_GEN_WIDTH-1:0] gen, input logic [127:0] data, input logic [4:0] flags);
    wr_valid_pu2rob          = '0;
    wr_valid_pu2rob[0]       = 1'b1;
    wr_pu2rob                = '0;
    wr_pu2rob[0].rob_entry   = idx;
    wr_pu2rob[0].w_valid     = 1'b1;
    wr_pu2rob[0].w_data      = data;
    wr_pu2rob[0].owner_id    = owner;
    wr_pu2rob[0].flush_gen   = gen;
`ifdef ZVE32F_ON
    for (int b = 0; b < `VLENB; b++) begin
      wr_pu2rob[0].fpexp[b].nv       = flags[4];
      wr_pu2rob[0].fpexp[b].dz       = flags[3];
      wr_pu2rob[0].fpexp[b].of       = flags[2];
      wr_pu2rob[0].fpexp[b].uf       = flags[1];
      wr_pu2rob[0].fpexp[b].nx       = flags[0];
      wr_pu2rob[0].fpexp[b].owner_id = owner;
    end
`endif
    tick();
    wr_valid_pu2rob = '0;
  endtask

  task automatic wb_one(input logic [`CN_OWNER_ID_WIDTH-1:0] owner, input logic [`ROB_DEPTH_WIDTH-1:0] idx, input logic [127:0] data, input logic [4:0] flags);
    wb_one_gen(owner, idx, ctx_flush_gen_o[owner], data, flags);
  endtask

  initial begin
    logic [`ROB_DEPTH_WIDTH-1:0] idx0, idx1;
    clear_inputs();
    rst_n = 1'b0;
    repeat (3) tick();
    rst_n = 1'b1;
    tick();

    // ------------------------------------------------------------------
    // Test 1: Fill ctx0 slice completely (ROB_DEPTH entries) with NO WB.
    // Verify rob_full_ctx[0]==1, rob_full_ctx[1]==0, and ctx1 still pushes
    // & completes & retires independently (zero cross-Context HoL).
    // ------------------------------------------------------------------
    for (int i = 0; i < `ROB_DEPTH; i++) begin
      push_one(1'b0, 64'h1000 + (i << 4), 5'd2, idx0);
    end
    if (!rob_full_ctx[0] || rob_full_ctx[1]) begin
      $display("FAIL[T1]: expected rob_full_ctx=2'b01, got %2b", rob_full_ctx);
      err_cnt++;
    end

    // Push + complete 1 entry on ctx1 at the SAME physical ROB index 0
    push_one(1'b1, 64'h2001, 5'd2, idx1);
    if (idx1 !== 0) begin
      $display("FAIL[T1]: expected ctx1 allocated idx 0, got %0d", idx1);
      err_cnt++;
    end
    wb_one(1'b1, idx1, 128'hCAFE_BABE_1111_2222_3333_4444_5555_6666, 5'b00011);

    // Next cycle ctx1 MUST retire while ctx0 remains completely full and stalled!
    if (!rd_valid_rob2rt[0] || rd_rob2rt[0].owner_id !== 1'b1 ||
        rd_rob2rt[0].w_data !== 128'hCAFE_BABE_1111_2222_3333_4444_5555_6666) begin
      $display("FAIL[T1]: ctx1 did not retire while ctx0 full/stalled: vld=%0b owner=%0d data=%032x",
               rd_valid_rob2rt[0], rd_rob2rt[0].owner_id, rd_rob2rt[0].w_data);
      err_cnt++;
    end
    tick();
    if (!rob_empty_ctx[1] || !rob_full_ctx[0]) begin
      $display("FAIL[T1]: post-retire expected ctx1 empty & ctx0 full, got empty=%2b full=%2b",
               rob_empty_ctx, rob_full_ctx);
      err_cnt++;
    end

    // ------------------------------------------------------------------
    // Test 2: Per-Context LSU trap on ctx0 entry 0 flushes ONLY ctx0!
    // First push an uncompleted entry into ctx1 so ctx1 is non-empty.
    // ------------------------------------------------------------------
    push_one(1'b1, 64'h3001, 5'd7, idx1);
    trap_valid_rmp2rob     = 1'b1;
    trap_rob_entry_rmp2rob = '0;
    trap_owner_rmp2rob     = 1'b0;
    tick();
    trap_valid_rmp2rob     = 1'b0;

    // Wait for ctx0 head trap to retire & trigger ctx_flush_o[0]
    begin
      automatic bit saw_ctx0_flush = 1'b0;
      for (int c = 0; c < 6; c++) begin
        if (ctx_flush_o[0]) saw_ctx0_flush = 1'b1;
        if (ctx_flush_o[1]) begin
          $display("FAIL[T2]: ctx0 LSU trap asserted ctx_flush_o[1]!");
          err_cnt++;
        end
        tick();
      end
      if (!saw_ctx0_flush) begin
        $display("FAIL[T2]: ctx0 LSU trap never asserted ctx_flush_o[0]");
        err_cnt++;
      end
    end

    if (!rob_empty_ctx[0]) begin
      $display("FAIL[T2]: ctx0 slice not empty after ctx0 trap flush");
      err_cnt++;
    end
    if (rob_empty_ctx[1]) begin
      $display("FAIL[T2]: ctx1 slice was falsely flushed by ctx0 trap!");
      err_cnt++;
    end

    // Complete ctx1's surviving entry and verify it retires with exact data
    wb_one(1'b1, idx1, 128'hDEAD_BEEF_0000_0000_0000_0000_1234_5678, 5'b10000);
    if (!rd_valid_rob2rt[0] || rd_rob2rt[0].owner_id !== 1'b1 ||
        rd_rob2rt[0].rob_tag !== 64'h3001 ||
        rd_rob2rt[0].w_data !== 128'hDEAD_BEEF_0000_0000_0000_0000_1234_5678) begin
      $display("FAIL[T2]: ctx1 surviving entry corrupted: vld=%0b owner=%0d tag=%016x",
               rd_valid_rob2rt[0], rd_rob2rt[0].owner_id, rd_rob2rt[0].rob_tag);
      err_cnt++;
    end
    tick();

    if (!rob_empty) begin
      $display("FAIL[T2]: ROB not empty at end of test");
      err_cnt++;
    end

    // ------------------------------------------------------------------
    // Test 3: Directed flush -> immediate slot-0 reallocation collision!
    // An already-accepted PU op from pre-flush generation g0 completing
    // into the reallocated slot 0 (generation g1) MUST be rejected, and
    // slot 0 MUST wait for the replacement's own g1 completion.
    // ------------------------------------------------------------------
    begin
      automatic logic [`CN_FLUSH_GEN_WIDTH-1:0] g0, g1;
      g0 = ctx_flush_gen_o[0];
      push_one(1'b0, 64'h4000, 5'd9, idx0);
      if (idx0 !== 0) begin
        $display("FAIL[T3]: expected pre-flush idx0=0, got %0d", idx0);
        err_cnt++;
      end
      ctx_flush_i = 2'b01;
      tick();
      ctx_flush_i = 2'b00;
      g1 = ctx_flush_gen_o[0];
      if (g1 !== (g0 + (`CN_FLUSH_GEN_WIDTH)'(1)) || !rob_empty_ctx[0]) begin
        $display("FAIL[T3]: flush gen did not advance or slice not empty: g0=%0d g1=%0d empty=%0b",
                 g0, g1, rob_empty_ctx[0]);
        err_cnt++;
      end
      // Immediately reallocate slot 0 for replacement op (generation g1)
      push_one(1'b0, 64'h4010, 5'd9, idx0);
      if (idx0 !== 0) begin
        $display("FAIL[T3]: expected replacement idx0=0, got %0d", idx0);
        err_cnt++;
      end
      // Stale PU writeback from g0 targeting same (owner=0, idx=0) MUST be dropped!
      wb_one_gen(1'b0, idx0, g0, 128'hBAD0_DEAD_BAD0_DEAD_BAD0_DEAD_BAD0_DEAD, 5'b10000);
      if (rd_valid_rob2rt[0]) begin
        $display("FAIL[T3]: stale pre-flush WB prematurely retired reallocated slot 0! data=%032x",
                 rd_rob2rt[0].w_data);
        err_cnt++;
      end
      tick();
      if (rob_empty_ctx[0]) begin
        $display("FAIL[T3]: replacement entry in slot 0 vanished after stale WB!");
        err_cnt++;
      end
      // Replacement's OWN completion (generation g1) MUST now retire cleanly!
      wb_one_gen(1'b0, idx0, g1, 128'hC0DE_0042_C0DE_0042_C0DE_0042_C0DE_0042, 5'b00000);
      if (!rd_valid_rob2rt[0] || rd_rob2rt[0].rob_tag !== 64'h4010 ||
          rd_rob2rt[0].w_data !== 128'hC0DE_0042_C0DE_0042_C0DE_0042_C0DE_0042) begin
        $display("FAIL[T3]: replacement g1 WB did not retire properly: vld=%0b tag=%016x data=%032x",
                 rd_valid_rob2rt[0], rd_rob2rt[0].rob_tag, rd_rob2rt[0].w_data);
        err_cnt++;
      end
      tick();
      if (!rob_empty) begin
        $display("FAIL[T3]: ROB not empty after replacement retirement");
        err_cnt++;
      end
    end
    // ------------------------------------------------------------------
    // Test 4: Forced Epoch Rollover Quiesce Guard (CTX-06)
    // Hold 1 uncompleted ctx0 obligation at g_init across (1 << CN_FLUSH_GEN_WIDTH)
    // directed flushes so c_flush_gen wraps back to g_init.
    // Must block ctx0 reuse of g_init (while peer ctx1 runs freely) until the
    // stale g_init writeback drains, then immediately unblock and retire replacement.
    // ------------------------------------------------------------------
    begin
      localparam int NUM_EPOCHS = (1 << `CN_FLUSH_GEN_WIDTH);
      automatic logic [`CN_FLUSH_GEN_WIDTH-1:0] g_init;
      rst_n = 1'b0;
      repeat (2) tick();
      rst_n = 1'b1;
      tick();

      g_init = ctx_flush_gen_o[0];
      push_one(1'b0, 64'h5000, 5'd11, idx0);
      if (idx0 !== 0) begin
        $display("FAIL[T4]: expected initial idx0=0, got %0d", idx0);
        err_cnt++;
      end

      for (int f = 0; f < NUM_EPOCHS; f++) begin
        ctx_flush_i = 2'b01;
        tick();
        ctx_flush_i = 2'b00;
        if (f < NUM_EPOCHS - 1) begin
          if (rob_full_ctx[0]) begin
            $display("FAIL[T4]: ctx0 falsely blocked on clean intermediate epoch step %0d (gen=%0d)",
                     f, ctx_flush_gen_o[0]);
            err_cnt++;
          end
        end
      end

      dp_ctx_sel = 1'b0;
      #1;
      if (ctx_flush_gen_o[0] !== g_init) begin
        $display("FAIL[T4]: expected wrapped gen=%0d, got %0d", g_init, ctx_flush_gen_o[0]);
        err_cnt++;
      end
      if (!rob_full_ctx[0] || uop_ready_rob2dp[0]) begin
        $display("FAIL[T4]: epoch wrap-around MUST block ctx0 reuse! full=%0b ready=%0b",
                 rob_full_ctx[0], uop_ready_rob2dp[0]);
        err_cnt++;
      end
      if (rob_full_ctx[1]) begin
        $display("FAIL[T4]: peer ctx1 falsely blocked while ctx0 awaits epoch quiesce!");
        err_cnt++;
      end

      // Peer ctx1 MUST still allocate, complete, and retire freely with zero HoL!
      push_one(1'b1, 64'h5001, 5'd12, idx1);
      wb_one_gen(1'b1, idx1, ctx_flush_gen_o[1],
                 128'h1122_3344_5566_7788_99AA_BBCC_DDEE_FF00, 5'b00000);
      if (!rd_valid_rob2rt[0] || rd_rob2rt[0].owner_id !== 1'b1 ||
          rd_rob2rt[0].rob_tag !== 64'h5001) begin
        $display("FAIL[T4]: peer ctx1 failed to retire while ctx0 blocked on epoch quiesce");
        err_cnt++;
      end
      tick();

      // Deliver stale writeback from g_init -> MUST drop silently AND unblock ctx0!
      wb_one_gen(1'b0, 0, g_init,
                 128'hDEAD_DEAD_DEAD_DEAD_DEAD_DEAD_DEAD_DEAD, 5'b10000);
      if (rd_valid_rob2rt[0]) begin
        $display("FAIL[T4]: stale wrapped WB retired into empty/blocked ROB!");
        err_cnt++;
      end
      dp_ctx_sel = 1'b0;
      #1;
      if (rob_full_ctx[0] || !uop_ready_rob2dp[0]) begin
        $display("FAIL[T4]: ctx0 did not unblock after stale g_init obligation drained! full=%0b ready=%0b",
                 rob_full_ctx[0], uop_ready_rob2dp[0]);
        err_cnt++;
      end

      // Replacement op in ctx0 slot 0 (safely reusing g_init) MUST now allocate & retire!
      push_one(1'b0, 64'h5010, 5'd11, idx0);
      if (idx0 !== 0) begin
        $display("FAIL[T4]: expected post-quiesce idx0=0, got %0d", idx0);
        err_cnt++;
      end
      wb_one_gen(1'b0, idx0, g_init,
                 128'hCAFE_5010_CAFE_5010_CAFE_5010_CAFE_5010, 5'b00000);
      if (!rd_valid_rob2rt[0] || rd_rob2rt[0].rob_tag !== 64'h5010 ||
          rd_rob2rt[0].w_data !== 128'hCAFE_5010_CAFE_5010_CAFE_5010_CAFE_5010) begin
        $display("FAIL[T4]: post-quiesce replacement failed to retire: vld=%0b tag=%016x data=%032x",
                 rd_valid_rob2rt[0], rd_rob2rt[0].rob_tag, rd_rob2rt[0].w_data);
        err_cnt++;
      end
      tick();
      if (!rob_empty) begin
        $display("FAIL[T4]: ROB not empty at end of Test 4");
        err_cnt++;
      end
      $display("TB_RVV_ROB_SLICE[T4]: rollover quiesce verified (CN_FLUSH_GEN_WIDTH=%0d, NUM_EPOCHS=%0d)",
               `CN_FLUSH_GEN_WIDTH, NUM_EPOCHS);
    end

    if (err_cnt == 0) begin
      $display("TB_RVV_ROB_SLICE: PASS");
      $finish(0);
    end else begin
      $display("TB_RVV_ROB_SLICE: FAIL (%0d errors)", err_cnt);
      $fatal(1, "tb_rvv_rob_slice failed");
    end
  end
endmodule
