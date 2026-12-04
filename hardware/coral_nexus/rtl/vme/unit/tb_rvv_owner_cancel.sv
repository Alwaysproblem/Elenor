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

`ifndef C043_FULL_CANCEL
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
`else
// ===========================================================================
// C043 (W3-02) Full Cancel & ctx_generation Testbench — Group 4 (cancel)
// Real RvvCore + Real C031 lsu_mslot + Real C029 l1_bank.
// Paired negative mutant target: `0202-cancel-clear-inflight.patch` MUST FAIL.
// ===========================================================================
module tb_rvv_owner_cancel;
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;

  localparam int CTX = 2;
  localparam int N = 4;
  localparam int CTX_BITS = 1;

  logic clk = 1'b0;
  logic rstn = 1'b0;
  always #5 clk = ~clk;

  logic [CTX_BITS-1:0]                     ctx_select;
  logic [CTX-1:0]                          ctx_reset;
  logic [CTX-1:0]                          vstart_update_valid;
  logic [CTX-1:0][`VSTART_WIDTH-1:0]       vstart_update_data;
  logic [1:0]                              vxrm;
  logic                                    vxsat;
  logic [2:0]                              frm;
  logic                                    flush;
  logic [CTX-1:0]                          ctx_flush;
  logic [CTX-1:0]                          ctx_cancel;
  logic [CTX-1:0][15:0]                    ctx_gen;

  logic [N-1:0]                            inst_valid;
  RVVInstruction [N-1:0]                   inst_data;
  logic [N-1:0]                            inst_ready;
  logic [(2*N)-1:0]                        reg_read_valid;
  logic [(2*N)-1:0][31:0]                  reg_read_data;
  logic [N-1:0][31:0]                      freg_read_data;
  logic [N-1:0][31:0]                      next_rs1, next_rs2, next_fs1;

  logic                                    async_rd_valid;
  logic [4:0]                              async_rd_addr;
  logic [31:0]                             async_rd_data;
  logic [`ROB_TAG_WIDTH-1:0]               async_rd_tag;
  logic                                    async_rd_ready;

  logic [`NUM_LSU-1:0]                     uop_lsu_valid_rvv2lsu;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_rvv2lsu;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_rvv2lsu;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_rvv2lsu;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_rvv2lsu;

  logic [`NUM_LSU-1:0]                     uop_lsu_valid_lsu2rvv;
  logic [`NUM_LSU-1:0][4:0]                uop_lsu_addr_lsu2rvv;
  logic [`NUM_LSU-1:0][127:0]              uop_lsu_wdata_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_last_lsu2rvv;
  logic [`NUM_LSU-1:0][$clog2(`VLENB):0]   uop_lsu_ff_tail_index_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_OWNER_ID_WIDTH-1:0]   uop_lsu_owner_id_lsu2rvv;
  logic [`NUM_LSU-1:0][`ROB_DEPTH_WIDTH-1:0]     uop_lsu_rob_entry_lsu2rvv;
  logic [`NUM_LSU-1:0][`CN_FLUSH_GEN_WIDTH-1:0]  uop_lsu_flush_gen_lsu2rvv;
  logic [`NUM_LSU-1:0][15:0]                     uop_lsu_ctx_gen_lsu2rvv;
  logic [`NUM_LSU-1:0]                           uop_lsu_txn_tag_valid_lsu2rvv;
  logic [`NUM_LSU-1:0]                           uop_lsu_isolated_lsu2rvv;
  logic [`NUM_LSU-1:0]                     uop_lsu_ready_rvv2lsu;

  logic                                    rvv_idle;
  logic [CTX-1:0][4:0]                     cn_ctx_fflags_o;
  logic [CTX-1:0][5:0]                     lsu_inflight_cnt_o;
  logic [CTX-1:0]                          lsu_stale_gen_drop_o;
  logic                                    lsu_unmatched_rsp_o;
  logic [CTX-1:0]                          rob_empty_ctx_o;
  logic [CTX-1:0]                          ctx_cancel_active_o;
  ROB2RT_t [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_rob2rt_o;
  logic    [`NUM_RT_UOP+`NUM_DE_INST-1:0]  rd_valid_rob2rt_o;
  logic    [`NUM_RT_UOP-1:0]               cn_flags_valid_o;
  logic    [`NUM_RT_UOP-1:0][`CN_OWNER_ID_WIDTH-1:0] cn_flags_owner_o;

  RvvCore #(
    .N             (N),
    .CONTEXT_COUNT (CTX),
    .CTX_BITS      (CTX_BITS)
  ) dut (
    .clk                            (clk),
    .rstn                           (rstn),
    .ctx_select                     (ctx_select),
    .ctx_reset                      (ctx_reset),
    .vstart_update_valid            (vstart_update_valid),
    .vstart_update_data             (vstart_update_data),
    .vxrm                           (vxrm),
    .vxsat                          (vxsat),
    .frm                            (frm),
    .flush                          (flush),
    .ctx_flush                      (ctx_flush),
    .ctx_cancel                     (ctx_cancel),
    .ctx_gen                        (ctx_gen),
    .inst_valid                     (inst_valid),
    .inst_data                      (inst_data),
    .inst_ready                     (inst_ready),
    .reg_read_valid                 (reg_read_valid),
    .reg_read_data                  (reg_read_data),
    .freg_read_data                 (freg_read_data),
    .async_rd_valid                 (async_rd_valid),
    .async_rd_addr                  (async_rd_addr),
    .async_rd_data                  (async_rd_data),
    .async_rd_tag                   (async_rd_tag),
    .async_rd_ready                 (async_rd_ready),
    .async_frd_ready                (1'b1),
    .uop_lsu_valid_rvv2lsu          (uop_lsu_valid_rvv2lsu),
    .uop_lsu_ready_lsu2rvv          (uop_lsu_ready_lsu2rvv),
    .uop_lsu_ctx_ready_lsu2rvv      (2'b11),
    .uop_lsu_owner_id_rvv2lsu       (uop_lsu_owner_id_rvv2lsu),
    .uop_lsu_rob_entry_rvv2lsu      (uop_lsu_rob_entry_rvv2lsu),
    .uop_lsu_flush_gen_rvv2lsu      (uop_lsu_flush_gen_rvv2lsu),
    .uop_lsu_ctx_gen_rvv2lsu        (uop_lsu_ctx_gen_rvv2lsu),
    .uop_lsu_valid_lsu2rvv          (uop_lsu_valid_lsu2rvv),
    .uop_lsu_addr_lsu2rvv           (uop_lsu_addr_lsu2rvv),
    .uop_lsu_wdata_lsu2rvv          (uop_lsu_wdata_lsu2rvv),
    .uop_lsu_last_lsu2rvv           (uop_lsu_last_lsu2rvv),
    .uop_lsu_ff_tail_index_lsu2rvv  (uop_lsu_ff_tail_index_lsu2rvv),
    .uop_lsu_owner_id_lsu2rvv       (uop_lsu_owner_id_lsu2rvv),
    .uop_lsu_rob_entry_lsu2rvv      (uop_lsu_rob_entry_lsu2rvv),
    .uop_lsu_flush_gen_lsu2rvv      (uop_lsu_flush_gen_lsu2rvv),
    .uop_lsu_ctx_gen_lsu2rvv        (uop_lsu_ctx_gen_lsu2rvv),
    .uop_lsu_txn_tag_valid_lsu2rvv  (uop_lsu_txn_tag_valid_lsu2rvv),
    .uop_lsu_isolated_lsu2rvv       (uop_lsu_isolated_lsu2rvv),
    .uop_lsu_ready_rvv2lsu          (uop_lsu_ready_rvv2lsu),
    .vcsr_ready                     (1'b1),
    .rvv_idle                       (rvv_idle),
    .rd_rob2rt_o                    (rd_rob2rt_o),
    .rd_valid_rob2rt_o              (rd_valid_rob2rt_o),
    .cn_flags_valid_o               (cn_flags_valid_o),
    .cn_flags_owner_o               (cn_flags_owner_o),
    .cn_ctx_fflags_o                (cn_ctx_fflags_o),
    .lsu_inflight_cnt_o             (lsu_inflight_cnt_o),
    .lsu_stale_gen_drop_o           (lsu_stale_gen_drop_o),
    .lsu_unmatched_rsp_o            (lsu_unmatched_rsp_o),
    .rob_empty_ctx_o                (rob_empty_ctx_o),
    .ctx_cancel_active_o            (ctx_cancel_active_o)
`ifdef ZVT_ON
    ,.uop_vme2lsu_ready             (1'b1),
    .uop_lsu2vme_valid              (1'b0),
    .uop_lsu2vme_data               ('0),
    .vmeRtRdy_i                     (1'b1)
`endif
  );

  // REAL C031 lsu_mslot + C029 l1_bank
  logic [CTX-1:0]  lsu_req_valid, lsu_req_ready;
  request_t        lsu_req [CTX];
  logic [CTX-1:0]  lsu_rsp_valid, lsu_rsp_ready;
  completion_t     lsu_rsp [CTX];
  logic [CTX-1:0]  lsu_cancel;
  logic [15:0]     lsu_cancel_gen [CTX];
  logic            cfg_valid, cfg_ready, cfg_reject;
  logic [31:0]     cfg_ctx;
  logic [15:0]     cfg_gen;
  window_t         cfg_win [SLOT_COUNT];
  logic [31:0]     lsu_outstanding [CTX];
  logic [63:0]     lsu_accepted [CTX];
  logic [63:0]     lsu_terminal [CTX];
  logic            lsu_inv_err;
  cache_port_request_t  cp_req = '0;
  cache_request_t       cache_req [CTX];
  cache_response_t      cache_rsp [CTX];
  spm_request_t         spm_req [CTX];

  lsu_mslot #(
    .CONTEXT_COUNT (CTX),
    .WINDOW_COUNT  (SLOT_COUNT)
  ) u_c031_lsu (
    .clk                 (clk),
    .rst_n               (rstn),
    .req_valid_i         (lsu_req_valid),
    .req_ready_o         (lsu_req_ready),
    .req_i               (lsu_req),
    .rsp_valid_o         (lsu_rsp_valid),
    .rsp_ready_i         (lsu_rsp_ready),
    .rsp_o               (lsu_rsp),
    .cancel_i            (lsu_cancel),
    .cancel_generation_i (lsu_cancel_gen),
    .config_valid_i      (cfg_valid),
    .config_ready_o      (cfg_ready),
    .config_reject_o     (cfg_reject),
    .config_context_i    (cfg_ctx),
    .config_generation_i (cfg_gen),
    .config_windows_i    (cfg_win),
    .issue_enable_i      (1'b1),
    .cp_i                (cp_req),
    .cp_o                (),
    .cache_quiescent_i   (1'b1),
    .profile_valid_i     (1'b0),
    .profile_index_i     ('0),
    .profile_generation_i('0),
    .profile_ack_o       (),
    .profile_reject_o    (),
    .bank_profile_o      (),
    .cache_req_valid_o   (),
    .cache_req_ready_i   ('1),
    .cache_req_o         (cache_req),
    .cache_rsp_valid_i   ('0),
    .cache_rsp_ready_o   (),
    .cache_rsp_i         (cache_rsp),
    .spm_req_i           (spm_req),
    .spm_rsp_o           (),
    .vec_req_valid_i     ('0),
    .vec_req_ready_o     (),
    .vec_req_i           (),
    .vec_rsp_valid_o     (),
    .vec_rsp_ready_i     ('0),
    .vec_rsp_o           (),
    .vec_accepted_o      (),
    .vec_terminal_o      (),
    .vec_fault_o         (),
    .vec_busy_o          (),
    .inv_valid_i         ('0),
    .inv_ready_o         (),
    .inv_bank_i          ('0),
    .inv_addr_i          ('0),
    .inv_len_i           ('0),
    .inv_ack_o           (),
    .inv_rej_o           (),
    .inv_rej_code_o      (),
    .outstanding_o       (lsu_outstanding),
    .accepted_o          (lsu_accepted),
    .terminal_o          (lsu_terminal),
    .wait_bank_o         (),
    .wait_mshr_o         (),
    .stale_o             (),
    .spm_accepted_o      (),
    .spm_terminal_o      (),
    .bank_busy_o         (),
    .invariant_error_o   (lsu_inv_err)
  );

  always_ff @(posedge clk or negedge rstn) begin
    if (!rstn) begin
      reg_read_valid <= '0; reg_read_data <= '0; freg_read_data <= '0;
    end else begin
      for (int i = 0; i < N; i++) begin
        reg_read_valid[2*i] <= 1'b1; reg_read_valid[2*i + 1] <= 1'b1;
        reg_read_data[2*i]  <= next_rs1[i]; reg_read_data[2*i + 1] <= next_rs2[i];
        freg_read_data[i]   <= next_fs1[i];
      end
    end
  end

  int          unmatched_rsp_cnt = 0;
  int          stale_drop_cnt [2];
  int          ctx0_vrf_wr_post_cancel = 0;
  int          ctx0_flag_post_cancel = 0;
  bit          cancel_watch = 1'b0;
  logic [31:0] last_xrf [2];
  int          vrf_ret_cnt [2];
  logic [127:0] last_vrf_ret [2];

  always @(posedge clk) begin
    if (rstn) begin
      if (lsu_unmatched_rsp_o) unmatched_rsp_cnt <= unmatched_rsp_cnt + 1;
      for (int c = 0; c < CTX; c++) begin
        if (lsu_stale_gen_drop_o[c]) stale_drop_cnt[c] <= stale_drop_cnt[c] + 1;
      end
      if (async_rd_valid && async_rd_ready) begin
        last_xrf[int'(async_rd_tag[0])] <= async_rd_data;
      end
      begin
        automatic int inc0 = 0, inc1 = 0, inc_pc = 0, inc_fp = 0;
        for (int j = 0; j < `NUM_RT_UOP; j++) begin
          if (rd_valid_rob2rt_o[j] && rd_rob2rt_o[j].w_valid && (rd_rob2rt_o[j].w_type == VRF)) begin
            automatic int oc = int'(rd_rob2rt_o[j].owner_id);
            if (oc == 0) inc0++; else inc1++;
            last_vrf_ret[oc] <= rd_rob2rt_o[j].w_data;
            if (cancel_watch && oc == 0) inc_pc++;
          end
          if (cancel_watch && cn_flags_valid_o[j] && (cn_flags_owner_o[j] == 1'b0)) begin
            inc_fp++;
          end
        end
        vrf_ret_cnt[0] <= vrf_ret_cnt[0] + inc0;
        vrf_ret_cnt[1] <= vrf_ret_cnt[1] + inc1;
        ctx0_vrf_wr_post_cancel <= ctx0_vrf_wr_post_cancel + inc_pc;
        ctx0_flag_post_cancel   <= ctx0_flag_post_cancel + inc_fp;
      end
    end
  end

  function automatic logic [24:0] enc_vsetivli_e32_m1_vl4();
    return {2'b11, 10'h0d0, 5'd4, 3'b111, 5'd0};
  endfunction
  function automatic logic [24:0] enc_vmv_v_x(input logic [4:0] vd);
    return {6'b010111, 1'b1, 5'd0, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vadd_vx(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b000000, 1'b1, vs2, 5'd1, 3'b100, vd};
  endfunction
  function automatic logic [24:0] enc_vmv_x_s(input logic [4:0] rd, input logic [4:0] vs2);
    return {6'b010000, 1'b1, vs2, 5'd0, 3'b010, rd};
  endfunction
  function automatic logic [24:0] enc_vfadd_vf(input logic [4:0] vd, input logic [4:0] vs2);
    return {6'b000000, 1'b1, vs2, 5'd1, 3'b101, vd};
  endfunction
  function automatic logic [24:0] enc_vle32_v(input logic [4:0] vd, input logic vm);
    return {3'b000, 1'b0, 2'b00, vm, 5'd0, 5'd1, 3'b110, vd};
  endfunction

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  int seq_num [2];

  task automatic c031_launch_word(
    input int          c,
    input logic [15:0] gen,
    input logic        is_write,
    input logic [31:0] addr,
    input logic [31:0] wdata
  );
    int g = 0;
    seq_num[c]++;
    lsu_req[c]                      = '0;
    lsu_req[c].owner.ctx_slot       = 32'(c);
    lsu_req[c].owner.ctx_generation = gen;
    lsu_req[c].owner.owner_op_seq   = 32'(seq_num[c]);
    lsu_req[c].address              = addr;
    lsu_req[c].data                 = wdata;
    lsu_req[c].byte_count           = 3'd4;
    lsu_req[c].write                = is_write;
    lsu_req_valid[c]                = 1'b1;
    while (!lsu_req_ready[c] && g < 100) begin tick(); g++; end
    tick();
    lsu_req_valid[c] = 1'b0;
  endtask

  task automatic c031_drain_word(
    input  int          c,
    output logic [31:0] rdata,
    output logic [1:0]  fstate
  );
    int g = 0;
    lsu_rsp_ready[c] = 1'b1;
    while (!lsu_rsp_valid[c] && g < 100) begin tick(); g++; end
    rdata  = lsu_rsp[c].data;
    fstate = lsu_rsp[c].final_state;
    tick();
    lsu_rsp_ready[c] = 1'b0;
  endtask

  task automatic install_window_ctx(input int c, input logic [15:0] gen);
    for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
    cfg_win[0].valid        = 1'b1;
    cfg_win[0].readable     = 1'b1;
    cfg_win[0].writable     = 1'b1;
    cfg_win[0].cached       = 1'b0;
    cfg_win[0].base         = (c == 0) ? 32'h0000_1000 : 32'h0000_2000;
    cfg_win[0].size         = 32'h0000_1000;
    cfg_win[0].spm_base     = (c == 0) ? 32'h0000_1000 : 32'h0000_2000;
    cfg_win[0].stripe_bytes = 32'd64;
    cfg_ctx   = 32'(c);
    cfg_gen   = gen;
    cfg_valid = 1'b1;
    tick();
    cfg_valid = 1'b0;
    tick();
  endtask

  task automatic issue_one(
    input int           owner,
    input logic [63:0]  tag,
    input RVVOpCode     opc,
    input logic [24:0]  bits,
    input logic [31:0]  rs1_v = 32'd0,
    input logic [31:0]  fs1_v = 32'd0
  );
    int g = 0;
    ctx_select = owner[CTX_BITS-1:0];
    while (!inst_ready[0] && g < 200) begin tick(); g++; end
    inst_valid[0]        = 1'b1;
    inst_data[0].rob_tag = tag;
    inst_data[0].pc      = tag[31:0];
    inst_data[0].opcode  = opc;
    inst_data[0].bits    = bits;
    next_rs1[0]          = rs1_v;
    next_fs1[0]          = fs1_v;
    tick();
    inst_valid[0]        = 1'b0;
  endtask

  task automatic send_lsu_rsp(
    input int           owner,
    input logic [3:0]   rob_e,
    input logic [3:0]   fgen,
    input logic [15:0]  cgen,
    input logic         is_store,
    input logic [4:0]   vd,
    input logic [127:0] data,
    input logic         isolated
  );
    int g = 0;
    uop_lsu_valid_lsu2rvv[0]         = 1'b1;
    uop_lsu_addr_lsu2rvv[0]          = vd;
    uop_lsu_wdata_lsu2rvv[0]         = data;
    uop_lsu_last_lsu2rvv[0]          = is_store;
    uop_lsu_ff_tail_index_lsu2rvv[0] = '0;
    uop_lsu_owner_id_lsu2rvv[0]      = owner[0];
    uop_lsu_rob_entry_lsu2rvv[0]     = rob_e;
    uop_lsu_flush_gen_lsu2rvv[0]     = fgen;
    uop_lsu_ctx_gen_lsu2rvv[0]       = cgen;
    uop_lsu_txn_tag_valid_lsu2rvv[0] = 1'b1;
    uop_lsu_isolated_lsu2rvv[0]      = isolated;
    while (!uop_lsu_ready_rvv2lsu[0] && g < 50) begin tick(); g++; end
    tick();
    uop_lsu_valid_lsu2rvv[0] = 1'b0;
  endtask

  task automatic wait_idle(input int max_cyc = 200);
    int k = 0;
    while (!rvv_idle && k < max_cyc) begin tick(); k++; end
    repeat (4) tick();
  endtask

  task automatic hard_reset();
    ctx_select = '0; ctx_reset = '0; vstart_update_valid = '0; vstart_update_data = '0;
    vxrm = '0; vxsat = '0; frm = '0; flush = '0; ctx_flush = '0; ctx_cancel = '0;
    ctx_gen[0] = 16'd1; ctx_gen[1] = 16'd1;
    inst_valid = '0; inst_data = '0; next_rs1 = '0; next_rs2 = '0; next_fs1 = '0;
    async_rd_ready = 1'b1;
    uop_lsu_ready_lsu2rvv = '0;
    uop_lsu_valid_lsu2rvv = '0;
    uop_lsu_addr_lsu2rvv = '0; uop_lsu_wdata_lsu2rvv = '0; uop_lsu_last_lsu2rvv = '0;
    uop_lsu_ff_tail_index_lsu2rvv = '0;
    uop_lsu_owner_id_lsu2rvv = '0; uop_lsu_rob_entry_lsu2rvv = '0;
    uop_lsu_flush_gen_lsu2rvv = '0; uop_lsu_ctx_gen_lsu2rvv = '0;
    uop_lsu_txn_tag_valid_lsu2rvv = '0; uop_lsu_isolated_lsu2rvv = '0;
    lsu_req_valid = '0; lsu_rsp_ready = '0; lsu_cancel = '0;
    lsu_cancel_gen[0] = '0; lsu_cancel_gen[1] = '0;
    for (int c = 0; c < CTX; c++) begin
      lsu_req[c] = '0; cache_rsp[c] = '0; spm_req[c] = '0;
      seq_num[c] = 0; stale_drop_cnt[c] = 0; last_xrf[c] = '0; vrf_ret_cnt[c] = 0; last_vrf_ret[c] = '0;
    end
    cfg_valid = 1'b0; cfg_ctx = '0; cfg_gen = '0;
    for (int w = 0; w < SLOT_COUNT; w++) cfg_win[w] = '0;
    unmatched_rsp_cnt = 0; ctx0_vrf_wr_post_cancel = 0; ctx0_flag_post_cancel = 0;
    cancel_watch = 1'b0;
    rstn = 1'b0;
    repeat (4) tick();
    rstn = 1'b1;
    tick();
    install_window_ctx(0, 16'd1);
    install_window_ctx(1, 16'd1);
  endtask

  bit pass_4a_cancel_inflight = 1'b0;
  bit pass_4b_ctx_gen_inval   = 1'b0;
  int obs_4a_inflight_after_cancel = 0;
  int obs_4a_c031_out_after_cancel = 0;
  int obs_4a_unmatched_rsp = 0;
  bit obs_4a_peer_done_before_c0 = 1'b0;
  logic [31:0] obs_4a_ctx0_v4_preserved = 32'd0;
  logic [31:0] obs_4a_ctx1_v4_updated   = 32'd0;
  int obs_4b_inflight_same_beat = 0;
  int obs_4b_stale_drops = 0;
  logic [31:0] obs_4b_gen2_val = 32'd0;

  initial begin
    // =====================================================================
    // CASE 4a: Non-destructive in-flight cancel + C031 credit conservation
    //          + unaccepted queue purge + peer survival until Group fail-stop
    // =====================================================================
    hard_reset();
    // Seed real C029 l1_bank bytes via C031 lsu_mslot:
    //   ctx0 @ 0x1000 = 0xDEAD_BEEF (must NOT land in ctx0 v4 after cancel!)
    //   ctx1 @ 0x2000 = 0x2222_0000 (MUST land in ctx1 v4 + 0x10 -> 0x2222_0010!)
    begin
      logic [31:0] d; logic [1:0] fs;
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(0, 16'd1, 1'b1, 32'h1000 + lane*4, 32'hDEAD_BEEF);
        c031_drain_word(0, d, fs);
        c031_launch_word(1, 16'd1, 1'b1, 32'h2000 + lane*4, 32'h2222_0000);
        c031_drain_word(1, d, fs);
      end
    end

    // Initialize both Contexts' VRF: ctx0 v4 = 0xAAAA_0001, v0=0xF, v1=+Inf; ctx1 v0=0xF
    issue_one(0, 64'h1000, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(0, 64'h1004, RVV, enc_vmv_v_x(5'd0), 32'h0000_000F);
    issue_one(0, 64'h1008, RVV, enc_vmv_v_x(5'd4), 32'hAAAA_0001);
    issue_one(0, 64'h100C, RVV, enc_vmv_v_x(5'd1), 32'h7F80_0000);
    issue_one(1, 64'h1001, RVV, enc_vsetivli_e32_m1_vl4());
    issue_one(1, 64'h1005, RVV, enc_vmv_v_x(5'd0), 32'h0000_000F);
    wait_idle();

    // Dispatch ctx0 masked vle32.v v4 -> accept at external C031 lsu_mslot (hold rsp_ready[0]=0!)
    begin
      logic [3:0] r0, r1; logic [3:0] fg0, fg1; logic [15:0] cg0, cg1;
      logic [127:0] ld0, ld1;
      logic [31:0] w; logic [1:0] fs;
      automatic bit saw_isolated = 1'b0;
      int g;

      issue_one(0, 64'h2000, LOAD, enc_vle32_v(5'd4, 1'b0));
      g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      r0  = uop_lsu_rob_entry_rvv2lsu[0];
      fg0 = uop_lsu_flush_gen_rvv2lsu[0];
      cg0 = uop_lsu_ctx_gen_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      // Launch all 4 words into REAL C031 lsu_mslot WITHOUT draining responses yet!
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(0, cg0, 1'b0, 32'h1000 + lane*4, 32'd0);
      end
      // Also push an UNACCEPTED ctx0 NV-raising vfadd into frontend + live ctx1 load+add
      issue_one(0, 64'h2004, RVV, enc_vfadd_vf(5'd5, 5'd1), 32'd0, 32'hFF80_0000);
      // Assert ctx_cancel[0] & C031 cancel_i[0] on the SAME beat!
      cancel_watch      = 1'b1;
      ctx_cancel[0]     = 1'b1;
      lsu_cancel[0]     = 1'b1;
      lsu_cancel_gen[0] = 16'd1;
      tick();
      ctx_cancel[0]     = 1'b0;
      lsu_cancel[0]     = 1'b0;
      tick();

      // CRITICAL C043 CHECK: already-issued in-flight LSU op MUST NOT be cleared on cancel beat!
      obs_4a_inflight_after_cancel = int'(lsu_inflight_cnt_o[0]);
      obs_4a_c031_out_after_cancel = int'(lsu_outstanding[0]);

      // While ctx0 is still waiting for its real C031 cancel drain, peer Context 1
      // MUST continue executing & completing cleanly!
      vrf_ret_cnt[1] = 0;
      issue_one(1, 64'h2101, LOAD, enc_vle32_v(5'd4, 1'b0));
      g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      r1  = uop_lsu_rob_entry_rvv2lsu[0];
      fg1 = uop_lsu_flush_gen_rvv2lsu[0];
      cg1 = uop_lsu_ctx_gen_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      ld1 = '0;
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(1, cg1, 1'b0, 32'h2000 + lane*4, 32'd0);
        c031_drain_word(1, w, fs);
        ld1[lane*32 +: 32] = w;
      end
      send_lsu_rsp(1, r1, fg1, cg1, 1'b0, 5'd4, ld1, 1'b0);
      issue_one(1, 64'h2105, RVV, enc_vadd_vx(5'd4, 5'd4), 32'h0000_0010);
      issue_one(1, 64'h2109, RVV, enc_vmv_x_s(5'd7, 5'd4));
      repeat (25) tick();
      obs_4a_peer_done_before_c0 = (vrf_ret_cnt[1] >= 2) && (last_xrf[1] === 32'h2222_0010) &&
                                   !rob_empty_ctx_o[0] && ctx_cancel_active_o[0];
      obs_4a_ctx1_v4_updated     = last_xrf[1];

      // Now drain all 4 real C031 responses for cancelled ctx0 (ISOLATED/COMPLETED)
      // and forward the settled completion to RvvCore!
      ld0 = '0;
      for (int lane = 0; lane < 4; lane++) begin
        c031_drain_word(0, w, fs);
        ld0[lane*32 +: 32] = w;
        if (fs == ISOLATED) saw_isolated = 1'b1;
      end
      send_lsu_rsp(0, r0, fg0, cg0, 1'b0, 5'd4, ld0, saw_isolated);
      repeat (20) tick();
      cancel_watch = 1'b0;
      obs_4a_unmatched_rsp = unmatched_rsp_cnt;

      // Read back ctx0 v4: MUST STILL be pre-cancel seed 0xAAAA_0001 (zero leak)!
      issue_one(0, 64'h2200, RVV, enc_vmv_x_s(5'd6, 5'd4));
      wait_idle();
      obs_4a_ctx0_v4_preserved = last_xrf[0];

      // Real Group fail-stop (global flush) -> clean idle
      flush = 1'b1; repeat (2) tick(); flush = 1'b0; repeat (4) tick();

      pass_4a_cancel_inflight =
        (obs_4a_inflight_after_cancel == 1) &&
        (obs_4a_c031_out_after_cancel == 4) &&
        obs_4a_peer_done_before_c0 &&
        (obs_4a_unmatched_rsp == 0) &&
        (ctx0_vrf_wr_post_cancel == 0) &&
        (ctx0_flag_post_cancel == 0) &&
        (cn_ctx_fflags_o[0] === 5'd0) &&
        (obs_4a_ctx0_v4_preserved === 32'hAAAA_0001) &&
        (obs_4a_ctx1_v4_updated === 32'h2222_0010) &&
        (lsu_inflight_cnt_o[0] == 0) &&
        (lsu_outstanding[0] == 0) && (lsu_outstanding[1] == 0) &&
        (lsu_accepted[0] == lsu_terminal[0]) && (lsu_accepted[1] == lsu_terminal[1]) &&
        !lsu_inv_err && rvv_idle;
    end

    // =====================================================================
    // CASE 4b: Same-beat ctx_generation invalidation (no cross-gen survival)
    // =====================================================================
    hard_reset();
    begin
      logic [3:0] r0, r2; logic [3:0] fg0, fg2; logic [15:0] cg0, cg2;
      logic [127:0] ld2;
      logic [31:0] w; logic [1:0] fs;
      int g;
      // Seed ctx0 gen-1 memory @ 0x1000 with 0x1111_1111
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(0, 16'd1, 1'b1, 32'h1000 + lane*4, 32'h1111_1111);
        c031_drain_word(0, w, fs);
      end
      issue_one(0, 64'h3000, RVV, enc_vsetivli_e32_m1_vl4());
      issue_one(0, 64'h3004, RVV, enc_vmv_v_x(5'd0), 32'h0000_000F);
      issue_one(0, 64'h3008, RVV, enc_vmv_v_x(5'd3), 32'h5555_0001);
      wait_idle();

      // Issue gen-1 masked load (tracked in u_lsu_remap with ctx_generation=1)
      issue_one(0, 64'h3100, LOAD, enc_vle32_v(5'd3, 1'b0));
      g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      r0  = uop_lsu_rob_entry_rvv2lsu[0];
      fg0 = uop_lsu_flush_gen_rvv2lsu[0];
      cg0 = uop_lsu_ctx_gen_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      // Advance ctx_gen[0] from 1 -> 2 and check SAME-BEAT combinational invalidation!
      ctx_gen[0] = 16'd2;
      #1;
      obs_4b_inflight_same_beat = int'(lsu_inflight_cnt_o[0]); // MUST be 0 on SAME beat!
      ctx_flush[0] = 1'b1;
      tick();
      ctx_flush[0] = 1'b0;
      tick();

      // Inject a delayed stale gen-1 completion -> MUST drop via lsu_stale_gen_drop_o[0]!
      send_lsu_rsp(0, r0, fg0, cg0, 1'b0, 5'd3, {4{32'hBAD1_BAD1}}, 1'b0);
      repeat (6) tick();
      obs_4b_stale_drops = stale_drop_cnt[0];

      // Now install gen-2 window in C031 lsu_mslot, write 0x2222_7777, load cleanly under gen-2!
      install_window_ctx(0, 16'd2);
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(0, 16'd2, 1'b1, 32'h1000 + lane*4, 32'h2222_7777);
        c031_drain_word(0, w, fs);
      end
      issue_one(0, 64'h3200, LOAD, enc_vle32_v(5'd3, 1'b0));
      g = 0; while (!uop_lsu_valid_rvv2lsu[0] && g < 100) begin tick(); g++; end
      r2  = uop_lsu_rob_entry_rvv2lsu[0];
      fg2 = uop_lsu_flush_gen_rvv2lsu[0];
      cg2 = uop_lsu_ctx_gen_rvv2lsu[0];
      uop_lsu_ready_lsu2rvv[0] = 1'b1; tick(); uop_lsu_ready_lsu2rvv[0] = 1'b0;
      ld2 = '0;
      for (int lane = 0; lane < 4; lane++) begin
        c031_launch_word(0, cg2, 1'b0, 32'h1000 + lane*4, 32'd0);
        c031_drain_word(0, w, fs);
        ld2[lane*32 +: 32] = w;
      end
      send_lsu_rsp(0, r2, fg2, cg2, 1'b0, 5'd3, ld2, 1'b0);
      issue_one(0, 64'h3204, RVV, enc_vmv_x_s(5'd8, 5'd3));
      wait_idle();
      obs_4b_gen2_val = last_xrf[0];

      pass_4b_ctx_gen_inval =
        (obs_4b_inflight_same_beat == 0) &&
        (obs_4b_stale_drops >= 1) &&
        (cg2 == 16'd2) &&
        (obs_4b_gen2_val === 32'h2222_7777) &&
        (unmatched_rsp_cnt == 0) && !lsu_inv_err;
    end

    $display("OWNER_CANCEL_JSON_BEGIN");
    $display("{");
    $display("  \"schema\": \"cn_w3_c043_owner_cancel/v1\",");
    $display("  \"cases\": {");
    $display("    \"4a_cancel_inflight\": {\"pass\": %s, \"inflight_after_cancel\": %0d, \"c031_out_after_cancel\": %0d, \"unmatched_rsp\": %0d, \"peer_done_before_c0\": %s, \"ctx0_v4\": \"0x%08x\", \"ctx1_v4\": \"0x%08x\"},",
             pass_4a_cancel_inflight ? "true" : "false", obs_4a_inflight_after_cancel,
             obs_4a_c031_out_after_cancel, obs_4a_unmatched_rsp,
             obs_4a_peer_done_before_c0 ? "true" : "false",
             obs_4a_ctx0_v4_preserved, obs_4a_ctx1_v4_updated);
    $display("    \"4b_ctx_gen_inval\": {\"pass\": %s, \"inflight_same_beat\": %0d, \"stale_drops\": %0d, \"gen2_val\": \"0x%08x\"}",
             pass_4b_ctx_gen_inval ? "true" : "false", obs_4b_inflight_same_beat,
             obs_4b_stale_drops, obs_4b_gen2_val);
    $display("  },");
    $display("  \"overall_pass\": %s",
             (pass_4a_cancel_inflight && pass_4b_ctx_gen_inval) ? "true" : "false");
    $display("}");
    $display("OWNER_CANCEL_JSON_END");

    if (pass_4a_cancel_inflight && pass_4b_ctx_gen_inval) begin
      $display("TB_RVV_OWNER_CANCEL_C043: PASS");
      $finish(0);
    end else begin
      $display("TB_RVV_OWNER_CANCEL_C043: FAIL");
      $fatal(1, "tb_rvv_owner_cancel (C043) failed");
    end
  end
endmodule
`endif
