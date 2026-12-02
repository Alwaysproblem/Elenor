// C042 (W3-02) direct unit testbench: multi_fifo_owner selective clear +
// ROB->Retire->VRF per-Context cancel drain & isolated VRF banks.
// Verifies:
//   1. multi_fifo_owner.clear_owner[0] removes ONLY owner-0 entries while
//      preserving owner-1 entries in strict FIFO order (even with simultaneous push/pop).
//   2. ctx_cancel_i[0] marks ctx0 ROB entries cancelled -> in-flight completions
//      drain silently with ZERO VRF writes, ZERO cn_flags_valid_o, ZERO rvvrob2rt_valid.

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_rvv_owner_cancel;
  localparam int CTX = 2;

  logic clk = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  // --- DUT 1: multi_fifo_owner ---
  logic [1:0]         q_push;
  logic [1:0]         q_push_rdy;
  logic [1:0][31:0]   q_din;
  logic [1:0][0:0]    q_owner_in;
  logic [1:0]         q_pop;
  logic [1:0][31:0]   q_dout;
  logic [1:0][0:0]    q_owner_out;
  logic               q_empty;
  logic [1:0]         q_aempty;
  logic               q_clear;
  logic [CTX-1:0]     q_clear_owner;
  logic [3:0]         q_count;

  multi_fifo_owner #(
    .T             (logic [31:0]),
    .M             (2),
    .N             (2),
    .DEPTH         (8),
    .CONTEXT_COUNT (CTX),
    .CHAOS_PUSH    (1'b1)
  ) u_fifo (
    .clk          (clk),
    .rst_n        (rst_n),
    .push         (q_push),
    .pushRdy      (q_push_rdy),
    .datain       (q_din),
    .ownerin           (q_owner_in),
    .has_rob_in        ('1),
    .full              (),
    .almost_full       (),
    .pop               (q_pop),
    .dataout           (q_dout),
    .ownerout          (q_owner_out),
    .empty             (q_empty),
    .almost_empty      (q_aempty),
    .clear             (q_clear),
    .clear_owner       (q_clear_owner),
    .entry_count       (q_count),
    .cleared_rob_count ()
  );

  // --- DUT 2: ROB -> Retire -> Banked VRF chain ---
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
  logic     [CTX-1:0]                                  ctx_flush_i;
  logic     [CTX-1:0]                                  ctx_cancel_i;
  logic     [CTX-1:0]                                  ctx_flush_o;
  logic     [CTX-1:0]                                  ctx_cancel_active_o;

  logic     [`NUM_RT_UOP-1:0]                          wr_valid_rt2vrf;
  RT2VRF_t  [`NUM_RT_UOP-1:0]                          wr_data_rt2vrf;
  logic     [`NUM_RT_UOP-1:0]                          rvvrob2rt_valid;
  ROB2RT_t  [`NUM_RT_UOP-1:0]                          rvvrob2rt_data;
  logic     [`NUM_RT_UOP-1:0]                          cn_flags_valid_o;
  logic     [`NUM_RT_UOP-1:0][`ROB_TAG_WIDTH-1:0]      cn_flags_tag_o;
  logic     [`NUM_RT_UOP-1:0][4:0]                     cn_fflags_o;
  logic     [`NUM_RT_UOP-1:0][`VCSR_VXSAT_WIDTH-1:0]   cn_vxsat_o;

  logic     [`NUM_DP_VRF-1:0][`REGIDX_WIDTH-1:0]       rd_index_dp2vrf;
  logic     [`CN_OWNER_ID_WIDTH-1:0]                   rd_owner_dp2vrf;
  logic     [`NUM_DP_VRF-1:0][`VLEN-1:0]               rd_data_vrf2dp;
  logic     [`VLEN-1:0]                                v0_mask_vrf2dp;
`ifdef RVVI_ON
  logic     [`NUM_VRF-1:0][`VLEN-1:0]                  vrf_data;
`endif

  rvv_backend_rob #(.CONTEXT_COUNT(CTX)) u_rob (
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
    .vme_lsuflush_vld       (1'b0),
    .vme_lsuflush_rdy       (),
`endif
    .trap_valid_rmp2rob     (1'b0),
    .trap_rob_entry_rmp2rob ('0),
    .trap_owner_rmp2rob     ('0),
    .trap_gen_rmp2rob       ('0),
    .trap_ready_rob2rmp     (),
`ifndef PRECISE_RVVTRAP
    .trap_valid_rvs2rvv     (1'b0),
`endif
    .trap_ready_rvv2rvs     (),
    .trap_flush_rvv         (),
    .ctx_flush_i            (ctx_flush_i),
    .ctx_cancel_i           (ctx_cancel_i),
    .ctx_flush_o            (ctx_flush_o),
    .ctx_cancel_active_o    (ctx_cancel_active_o),
    .ctx_flush_gen_o        (),
    .rs_cleared_rob_cnt_i   ('0)
  );

  rvv_backend_retire #(.CONTEXT_COUNT(CTX)) u_retire (
    .ctx_cancel_active_i    (ctx_cancel_active_o),
    .rob2rt_write_valid     (rd_valid_rob2rt),
    .rob2rt_write_data      (rd_rob2rt),
    .rt2rob_write_ready     (rd_ready_rt2rob),
    .rt2xrf_write_valid     (),
    .rt2rvs_write_data      (),
    .rvs2rt_write_ready     ('1),
`ifdef ZVE32F_ON
    .rt2frf_write_valid     (),
    .frf2rt_write_ready     ('1),
`endif
    .rt2vrf_write_valid     (wr_valid_rt2vrf),
    .rt2vrf_write_data      (wr_data_rt2vrf),
    .rt2vcsr_write_valid    (),
    .rt2vcsr_write_data     (),
    .vcsr2rt_write_ready    (1'b1),
`ifdef ZVT_ON
    .zvtFpexpVld            ('0),
    .zvtFpexp               ('0),
    .zvtFpexpRdy            (),
    .zvtFpexpTag            ('0),
    .cn_zvt_flags_valid_o   (),
    .cn_zvt_flags_tag_o     (),
    .cn_zvt_fflags_o        (),
`endif
    .rvvrob2rt_valid        (rvvrob2rt_valid),
    .rvvrob2rt_data         (rvvrob2rt_data),
    .cn_flags_valid_o       (cn_flags_valid_o),
    .cn_flags_tag_o         (cn_flags_tag_o),
    .cn_fflags_o            (cn_fflags_o),
    .cn_vxsat_o             (cn_vxsat_o)
`ifdef RVVI_ON
    ,.vrf_data              (vrf_data)
`endif
  );

  rvv_backend_vrf #(.CONTEXT_COUNT(CTX)) u_vrf (
    .clk              (clk),
    .rst_n            (rst_n),
    .dp2vrf_rd_index  (rd_index_dp2vrf),
    .dp2vrf_rd_owner  (rd_owner_dp2vrf),
    .vrf2dp_rd_data   (rd_data_vrf2dp),
    .vrf2dp_v0_data   (v0_mask_vrf2dp),
    .pmt2vrf_rd_index ('0),
    .pmt2vrf_rd_owner ('0),
    .vrf2pmt_rd_data  (),
    .rt2vrf_wr_valid  (wr_valid_rt2vrf),
    .rt2vrf_wr_data   (wr_data_rt2vrf)
`ifdef RVVI_ON
    ,.vrf_data        (vrf_data)
`endif
  );

  int err_cnt = 0;
  bit ctx0_saw_flag_after_cancel = 1'b0;
  bit ctx0_saw_retire_after_cancel = 1'b0;
  bit ctx1_saw_expected_flag = 1'b0;
  bit cancel_armed = 1'b0;

  always @(posedge clk) begin
    if (rst_n && cancel_armed) begin
      for (int j = 0; j < `NUM_RT_UOP; j++) begin
        if (cn_flags_valid_o[j]) begin
          if (cn_flags_tag_o[j][0] == 1'b0) ctx0_saw_flag_after_cancel = 1'b1;
          if (cn_flags_tag_o[j] == 64'h8801 && cn_fflags_o[j] == 5'b00011)
            ctx1_saw_expected_flag = 1'b1;
        end
        if (rvvrob2rt_valid[j] && rvvrob2rt_data[j].owner_id == 1'b0) begin
          ctx0_saw_retire_after_cancel = 1'b1;
        end
      end
    end
  end

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  task automatic push_rob(input logic owner, input logic [63:0] tag, input logic [4:0] vd, output logic [`ROB_DEPTH_WIDTH-1:0] idx);
    dp_ctx_sel = owner;
    #1;
    idx = rob_entry_rob2dp;
    uop_valid_dp2rob               = '0;
    uop_valid_dp2rob[0]            = 1'b1;
    uop_dp2rob                     = '0;
    uop_dp2rob[0].rob_tag          = tag;
    uop_dp2rob[0].w_index          = vd;
    uop_dp2rob[0].w_type           = VRF;
    uop_dp2rob[0].last_uop_valid   = 1'b1;
    uop_dp2rob[0].res_updating_end = 1'b1;
    uop_dp2rob[0].byte_type        = {`VLENB{BODY_ACTIVE}};
    uop_dp2rob[0].owner_id         = owner;
    uop_dp2rob[0].flush_gen        = '0;
    tick();
    uop_valid_dp2rob = '0;
  endtask

  task automatic wb_rob(input logic owner, input logic [`ROB_DEPTH_WIDTH-1:0] idx, input logic [127:0] data, input logic [4:0] flags);
    wr_valid_pu2rob        = '0;
    wr_valid_pu2rob[0]     = 1'b1;
    wr_pu2rob              = '0;
    wr_pu2rob[0].rob_entry = idx;
    wr_pu2rob[0].w_valid   = 1'b1;
    wr_pu2rob[0].w_data    = data;
    wr_pu2rob[0].owner_id  = owner;
    wr_pu2rob[0].flush_gen = '0;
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

  initial begin
    logic [`ROB_DEPTH_WIDTH-1:0] idx0, idx1;
    q_push           = '0;
    q_din            = '0;
    q_owner_in       = '0;
    q_pop            = '0;
    q_clear          = 1'b0;
    q_clear_owner    = '0;
    dp_ctx_sel       = '0;
    uop_valid_dp2rob = '0;
    uop_dp2rob       = '0;
    wr_valid_pu2rob  = '0;
    wr_pu2rob        = '0;
    ff_tail_index    = '0;
    ctx_flush_i      = '0;
    ctx_cancel_i     = '0;
    rd_index_dp2vrf  = '0;
    rd_owner_dp2vrf  = '0;

    rst_n = 1'b0;
    repeat (3) tick();
    rst_n = 1'b1;
    tick();

    // ------------------------------------------------------------------
    // Part 1: multi_fifo_owner selective clear_owner[0]
    // Push interleaved: (0,A0), (1,B0), (0,A1), (1,B1), (1,B2), (0,A2)
    // ------------------------------------------------------------------
    q_push = 2'b11; q_din = '{32'h0000_00B0, 32'h0000_00A0}; q_owner_in = '{1'b1, 1'b0}; tick();
    q_push = 2'b11; q_din = '{32'h0000_00B1, 32'h0000_00A1}; q_owner_in = '{1'b1, 1'b0}; tick();
    q_push = 2'b11; q_din = '{32'h0000_00A2, 32'h0000_00B2}; q_owner_in = '{1'b0, 1'b1}; tick();
    q_push = 2'b00;
    if (q_count !== 4'd6) begin
      $display("FAIL[P1]: expected q_count=6, got %0d", q_count);
      err_cnt++;
    end

    // Clear owner 0 while simultaneously pushing (1,B3) and (0,A3)
    q_clear_owner = 2'b01;
    q_push        = 2'b11;
    q_din         = '{32'h0000_00B3, 32'h0000_00A3};
    q_owner_in    = '{1'b1, 1'b0};
    tick();
    q_clear_owner = 2'b00;
    q_push        = 2'b00;

    if (q_count !== 4'd4) begin
      $display("FAIL[P1]: after clear_owner[0] expected count=4 (B0..B3), got %0d", q_count);
      err_cnt++;
    end
    for (int k = 0; k < 4; k++) begin
      if (q_dout[0] !== (32'h0000_00B0 + k) || q_owner_out[0] !== 1'b1) begin
        $display("FAIL[P1]: entry %0d expected (1, 0x%02x), got (%0d, 0x%08x)",
                 k, 32'hB0 + k, q_owner_out[0], q_dout[0]);
        err_cnt++;
      end
      q_pop = 2'b01;
      tick();
    end
    q_pop = 2'b00;
    if (!q_empty) begin
      $display("FAIL[P1]: fifo not empty after popping B0..B3");
      err_cnt++;
    end

    // ------------------------------------------------------------------
    // Part 2: Seed VRF bank 0 v4 = 0xAAAA_0001 and bank 1 v4 = 0xBBBB_0001
    // ------------------------------------------------------------------
    push_rob(1'b0, 64'h5000, 5'd4, idx0);
    wb_rob(1'b0, idx0, {4{32'hAAAA_0001}}, 5'b00000);
    tick();
    push_rob(1'b1, 64'h5001, 5'd4, idx1);
    wb_rob(1'b1, idx1, {4{32'hBBBB_0001}}, 5'b00000);
    tick();

    // Push in-flight overwrites to v4 for BOTH contexts, then cancel ctx0!
    push_rob(1'b0, 64'h8800, 5'd4, idx0);
    push_rob(1'b1, 64'h8801, 5'd4, idx1);
    cancel_armed = 1'b1;
    ctx_cancel_i = 2'b01;
    tick();
    ctx_cancel_i = 2'b00;

    if (!ctx_cancel_active_o[0] || ctx_cancel_active_o[1]) begin
      $display("FAIL[P2]: expected ctx_cancel_active_o=2'b01, got %2b", ctx_cancel_active_o);
      err_cnt++;
    end

    // Both PUs complete while ctx0 is cancelled!
    wb_rob(1'b0, idx0, {4{32'hDEAD_BEEF}}, 5'b10000); // MUST be suppressed!
    wb_rob(1'b1, idx1, {4{32'hBBBB_0099}}, 5'b00011); // MUST commit!
    repeat (4) tick();

    if (!rob_empty || ctx_cancel_active_o !== 2'b00) begin
      $display("FAIL[P2]: drain did not finish cleanly: empty=%0b canc=%2b", rob_empty, ctx_cancel_active_o);
      err_cnt++;
    end
    if (ctx0_saw_flag_after_cancel || ctx0_saw_retire_after_cancel) begin
      $display("FAIL[P2]: cancelled ctx0 leaked flag=%0b or retire=%0b",
               ctx0_saw_flag_after_cancel, ctx0_saw_retire_after_cancel);
      err_cnt++;
    end
    if (!ctx1_saw_expected_flag) begin
      $display("FAIL[P2]: ctx1 did not emit expected fflags 5'b00011");
      err_cnt++;
    end

    // Read both VRF banks at v4 and verify complete isolation!
    rd_index_dp2vrf[0] = 5'd4;
    rd_owner_dp2vrf    = 1'b0;
    #1;
    if (rd_data_vrf2dp[0] !== {4{32'hAAAA_0001}}) begin
      $display("FAIL[P2]: VRF[0][v4] corrupted! got %032x", rd_data_vrf2dp[0]);
      err_cnt++;
    end
    rd_owner_dp2vrf = 1'b1;
    #1;
    if (rd_data_vrf2dp[0] !== {4{32'hBBBB_0099}}) begin
      $display("FAIL[P2]: VRF[1][v4] wrong! got %032x", rd_data_vrf2dp[0]);
      err_cnt++;
    end

    if (err_cnt == 0) begin
      $display("TB_RVV_OWNER_CANCEL: PASS");
      $finish(0);
    end else begin
      $display("TB_RVV_OWNER_CANCEL: FAIL (%0d errors)", err_cnt);
      $fatal(1, "tb_rvv_owner_cancel failed");
    end
  end
endmodule
