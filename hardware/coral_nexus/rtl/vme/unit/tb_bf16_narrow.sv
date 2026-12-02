// tb_bf16_narrow.sv — C046 (W3-04) Real RvvCore FP32->BF16 Narrowing KAT &
// VME-vs-RVV / Cross-Context Flags Separation Testbench.
//
// Consumes `c046_kat_vectors.svh` generated directly from C011 `known_vectors.json`.
// Executes all 5 C011 `narrow` vectors through REAL `vfncvtbf16.f.f.w` inside
// post-0401 `RvvCore` (`rvv_backend_falu_unit`), checking:
//   1. Exact 16-bit BF16 result (bitwise 0-tolerance).
//   2. Exact 5-bit RVV IEEE fflags (`cn_ctx_fflags_o`: NV/DZ/OF/UF/NX).
//   3. Strict separation from VME OF/NV ledger (`cn_ctx_zvt_fflags_o == 0`).
//   4. Dual-Context disjoint separation: Context 0 runs VME OF (`acc_overflow_to_max_normal`
//      -> `cn_ctx_zvt_fflags_o[0]=0x04, cn_ctx_fflags_o[0]=0x00`) while Context 1 runs
//      RVV narrowing `nar_snan` (`cn_ctx_fflags_o[1]=0x10, cn_ctx_zvt_fflags_o[1]=0x00`).
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_bf16_narrow;
  `include "c046_kat_vectors.svh"

  localparam int unsigned CTX      = 2;
  localparam int unsigned CTX_BITS = 1;
  localparam int unsigned N        = 4;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  initial begin
    #20_000_000;
    $fatal(1, "C046_ASSERT tb_bf16_narrow watchdog");
  end

  logic [CTX_BITS-1:0]      ctx_select = '0;
  logic [CTX-1:0]           ctx_reset = '0;
  logic [CTX-1:0][15:0]     ctx_gen = '{16'd1, 16'd1};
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
  logic                     rvv_idle;
  logic                     trap_valid_o;
  logic [CTX-1:0][4:0]      cn_ctx_fflags_o;
  logic [CTX-1:0][4:0]      cn_ctx_zvt_fflags_o;
  logic                     zvt_busy_o;

  RvvCore #(
    .N(N), .CONTEXT_COUNT(CTX), .CTX_BITS(CTX_BITS)
  ) u_rvv (
    .clk(clk), .rstn(rst_n),
    .ctx_select(ctx_select), .ctx_reset(ctx_reset),
    .vstart_update_valid('0), .vstart_update_data('0),
    .vxrm(2'b00), .vxsat(1'b0), .frm(frm),
    .flush(1'b0), .ctx_flush('0), .ctx_cancel('0), .ctx_gen(ctx_gen),
    .inst_valid(inst_valid), .inst_data(inst_data), .inst_ready(inst_ready),
    .reg_read_valid(reg_read_valid), .reg_read_data(reg_read_data),
    .freg_read_data(freg_read_data),
    .async_rd_valid(async_rd_valid), .async_rd_addr(),
    .async_rd_data(async_rd_data), .async_rd_tag(),
    .async_rd_ready(1'b1), .async_frd_ready(1'b1),
    .uop_lsu_ready_lsu2rvv('1),
    .uop_lsu_valid_lsu2rvv('0), .uop_lsu_addr_lsu2rvv('0),
    .uop_lsu_wdata_lsu2rvv('0), .uop_lsu_last_lsu2rvv('0),
    .uop_lsu_ff_tail_index_lsu2rvv('0),
    .vcsr_ready(1'b1),
    .rvv_idle(rvv_idle),
    .trap_valid_o(trap_valid_o), .trap_data_o(), .trap_reason_o(),
    .cn_ctx_fflags_o(cn_ctx_fflags_o), .cn_ctx_vxsat_o(),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtRdy_i(1'b1),
    .cn_ctx_zvt_fflags_o(cn_ctx_zvt_fflags_o),
    .zvt_busy_o(zvt_busy_o),
`endif
    .mode_policy_reject_i('0)
  );

  logic [31:0] last_xrf_data = '0;
  int          xrf_seen_cnt = 0;
  int          trap_cnt = 0;

  always @(posedge clk) begin
    if (rst_n) begin
      if (async_rd_valid) begin
        last_xrf_data <= async_rd_data;
        xrf_seen_cnt  <= xrf_seen_cnt + 1;
      end
      if (trap_valid_o) trap_cnt <= trap_cnt + 1;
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
  function automatic logic [24:0] enc_vtmv_tv(input logic [4:0] vs2);
    return {6'b010111, 1'b1, vs2, 5'd1, 3'b110, 5'd0};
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
    ctx_select           = CTX_BITS'(c);
    next_rs1[0]          = rs1;
    next_rs2[0]          = rs2;
    inst_data            = '0;
    inst_data[0].rob_tag = {tag_seq[62:0], c[0]};
    inst_data[0].pc      = 32'h3000 + {tag_seq[15:0], 2'b00};
    inst_data[0].opcode  = op;
    inst_data[0].bits    = bits;
    inst_valid           = 4'b0001;
    while (!inst_ready[0] && guard < 200) begin tick(1); guard++; end
    if (guard >= 200) $fatal(1, "C046_ASSERT narrow issue_one timeout");
    tick(1);
    inst_valid = '0;
  endtask

  task automatic wait_idle(input int max_cyc = 300);
    int g = 0;
    while ((!rvv_idle || zvt_busy_o) && g < max_cyc) begin tick(1); g++; end
    if (g >= max_cyc) $fatal(1, "C046_ASSERT narrow wait_idle timeout");
    tick(2);
  endtask

  task automatic read_xrf_elem0(input int c, input logic [4:0] vs2, output logic [31:0] val);
    int prev = xrf_seen_cnt;
    int g = 0;
    issue_one(c, RVV, enc_vmv_x_s(5'd3, vs2), 32'd0, 32'd0);
    while (xrf_seen_cnt == prev && g < 200) begin tick(1); g++; end
    if (g >= 200) $fatal(1, "C046_ASSERT narrow read_xrf_elem0 timeout");
    val = last_xrf_data;
  endtask

  int narrow_passed = 0;
  int narrow_failed = 0;
  bit dual_ctx_sep_pass = 1'b0;

  initial begin
    inst_data = '0;
    rst_n = 1'b0; tick(4); rst_n = 1'b1; tick(4);

    // 1. All 5 C011 narrowing KAT vectors on Context 0
    for (int k = 0; k < C046_NUM_NARROW_VECS; k++) begin
      logic [31:0] raw_out;
      logic [15:0] got_bf16;
      logic [4:0]  got_rvv_ff, got_vme_ff;
      bit          ok;

      ctx_reset[0] = 1'b1; tick(2); ctx_reset[0] = 1'b0; tick(2);
      frm = NAR_FRM[k];

      // Load FP32 input into v4..v5 (SEW32/LMUL2, vl=4)
      issue_one(0, RVV, enc_vsetivli(10'h0d1, 5'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), NAR_IN_FP32[k], 32'd0);
      // Narrow FP32(v4..v5) -> BF16(v24) under SEW16/LMUL1, vl=4
      issue_one(0, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      wait_idle(300);

      got_rvv_ff = cn_ctx_fflags_o[0];
      got_vme_ff = cn_ctx_zvt_fflags_o[0];
      read_xrf_elem0(0, 5'd24, raw_out);
      got_bf16 = raw_out[15:0];
      wait_idle(200);

      ok = (got_bf16 === NAR_EXP_BF16[k]) &&
           (got_rvv_ff === NAR_EXP_FFLAGS[k]) &&
           (got_vme_ff === 5'd0);
      if (ok) begin
        narrow_passed++;
      end else begin
        narrow_failed++;
        $display("NARROW_FAIL[%0d] id=%s got=0x%04x exp=0x%04x rvv_ff=0x%02x exp_ff=0x%02x vme_ff=0x%02x",
                 k, NAR_ID[k], got_bf16, NAR_EXP_BF16[k], got_rvv_ff, NAR_EXP_FFLAGS[k], got_vme_ff);
      end
    end

    // 2. Dual-Context & VME-vs-RVV flag separation:
    //    Ctx 0 runs VME acc_overflow_to_max_normal -> VME OF=1, RVV fflags=0
    //    Ctx 1 runs RVV nar_snan (vfncvtbf16)      -> RVV NV=1, VME fflags=0
    begin
      logic [31:0] c1_out;
      ctx_reset = 2'b11; tick(2); ctx_reset = 2'b00; tick(2);
      frm = 3'd0;

      // Ctx 0: preload 0x7F7FFFFF into mt0, run BF16 0x7F7F*1.0 -> OF in VME ledger only
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h7F7F_FFFF, 32'd0);
      issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_01C9);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h0000_7F7F, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h0000_3F80, 32'd0);
      issue_one(0, RVV, enc_vtfmm_bf16(4'd0), 32'd0, 32'd0);

      // Ctx 1: narrow sNaN (0x7F800001 -> 0x7FC0, NV=1 in RVV ledger only)
      issue_one(1, RVV, enc_vsetivli(10'h0d1, 5'd4), 32'd0, 32'd0);
      issue_one(1, RVV, enc_vmv_v_x(5'd4), 32'h7F80_0001, 32'd0);
      issue_one(1, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0);
      issue_one(1, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      wait_idle(400);
      read_xrf_elem0(1, 5'd24, c1_out);
      wait_idle(200);

      dual_ctx_sep_pass =
        (cn_ctx_zvt_fflags_o[0] === 5'b00100) && // Ctx 0 VME OF=1 only
        (cn_ctx_fflags_o[0]     === 5'b00000) && // Ctx 0 RVV clean
        (cn_ctx_fflags_o[1]     === 5'b10000) && // Ctx 1 RVV NV=1 only
        (cn_ctx_zvt_fflags_o[1] === 5'b00000) && // Ctx 1 VME clean
        (c1_out[15:0]           === 16'h7FC0) &&
        (trap_cnt == 0);
    end

    $display("C046_NARROW_JSON_BEGIN");
    $display("{");
    $display("  \"narrow_total\": %0d,", C046_NUM_NARROW_VECS);
    $display("  \"narrow_passed\": %0d,", narrow_passed);
    $display("  \"narrow_failed\": %0d,", narrow_failed);
    $display("  \"dual_ctx_sep_pass\": %s,", dual_ctx_sep_pass ? "true" : "false");
    $display("  \"overall_pass\": %s", ((narrow_failed == 0) && dual_ctx_sep_pass) ? "true" : "false");
    $display("}");
    $display("C046_NARROW_JSON_END");

    if (narrow_failed != 0 || !dual_ctx_sep_pass) begin
      $fatal(1, "C046_NARROW_FAIL narrow_failed=%0d dual_ctx_sep=%0b", narrow_failed, dual_ctx_sep_pass);
    end
    $finish;
  end
endmodule
