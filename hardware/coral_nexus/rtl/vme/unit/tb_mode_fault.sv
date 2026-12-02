// tb_mode_fault.sv — C046 (W3-04) Real RvvCore + Zvt Mode Fault & Orthogonality Testbench.
//
// Consumes `c046_kat_vectors.svh` generated directly from C011 `known_vectors.json`
// (`frm_dyn_rejected`, `frm_rod_rejected`, `frm_unassigned_rejected`).
// Verifies 3 mandatory mode-fault groups on REAL post-0401 `RvvCore`:
//   Group A (`vtfmm` illegal `fsrc_fmt` rejection):
//     A1: Full-FP32 `vtfmm.tvv` (`SEW32/LMUL4, mtwiden=1, altfmt=0`) -> `zvt_pe_array`
//         frontend rejects with `zvt_mode_fault_o=1` (owner=0), `zvt_compute_done_o=0`,
//         `mt0` sentinel untouched, `cn_ctx_zvt_fflags_o=0`, `zvt_busy_o` returns 0.
//     A2: FP16 non-altfmt `vtfmm` (`SEW16/LMUL2, mtwiden=2, altfmt=0`) -> rejected,
//         zero PE execution, `mt0` sentinel untouched.
//     A3: INT8 `msetmtype(mtwiden=3)` / `vtmmu` -> rejected at `RvvFrontEnd` (`trap_reason_o=5`),
//         zero PE execution, `mt0` sentinel untouched.
//   Group B (`FP32-MAC` seed/drain orthogonality):
//     B1: In `FP32-MAC` (`mtype=16417`, `SEW32/LMUL4`), `vtzero` + `vtmv.t.v` + `vtmv.v.t`
//         + `vfncvtbf16.f.f.w` succeed with zero faults and exact 32-bit/16-bit readback;
//         then issuing full-FP32 `vtfmm.tvv` faults (`zvt_mode_fault_o=1`) without altering `mt0`.
//   Group C (illegal `frm in {5, 6, 7}` runtime settlement rejection):
//     C1..C3: All 3 C011 `frm` vectors (`frm=7`, `frm=5`, `frm=6`) on `vfncvtbf16.f.f.w`
//         trigger `trap_valid_o=1` with `trap_reason_o=4`, zero RVV/VME flags.
//
// Paired fail-first mutant target: `0401-bypass-fsrc-fmt-gate.patch` MUST FAIL here.
`timescale 1ns/1ps

`ifndef HDL_VERILOG_RVV_DESIGN_RVV_SVH
`include "rvv_backend.svh"
`endif

module tb_mode_fault;
  `include "c046_kat_vectors.svh"

  localparam int unsigned CTX      = 2;
  localparam int unsigned CTX_BITS = 1;
  localparam int unsigned N        = 4;

  logic clk   = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  initial begin
    #20_000_000;
    $fatal(1, "C046_ASSERT tb_mode_fault watchdog");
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
  logic [2:0]               trap_reason_o;
  logic [CTX-1:0][4:0]      cn_ctx_fflags_o;
  logic [CTX-1:0][4:0]      cn_ctx_zvt_fflags_o;
  logic                     zvt_mode_fault_o;
  logic [`CN_OWNER_ID_WIDTH-1:0] zvt_mode_fault_owner_o;
  logic [`ROB_TAG_WIDTH-1:0]     zvt_mode_fault_tag_o;
  logic                     zvt_compute_done_o;
  logic                     zvt_state_committed_o;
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
    .trap_valid_o(trap_valid_o), .trap_data_o(), .trap_reason_o(trap_reason_o),
    .cn_ctx_fflags_o(cn_ctx_fflags_o), .cn_ctx_vxsat_o(),
`ifdef ZVT_ON
    .uop_vme2lsu_ready(1'b1), .uop_lsu2vme_valid(1'b0), .uop_lsu2vme_data('0),
    .vmeRtRdy_i(1'b1),
    .cn_ctx_zvt_fflags_o(cn_ctx_zvt_fflags_o),
    .zvt_mode_fault_o(zvt_mode_fault_o),
    .zvt_mode_fault_owner_o(zvt_mode_fault_owner_o),
    .zvt_mode_fault_tag_o(zvt_mode_fault_tag_o),
    .zvt_compute_done_o(zvt_compute_done_o),
    .zvt_state_committed_o(zvt_state_committed_o),
    .zvt_busy_o(zvt_busy_o),
`endif
    .mode_policy_reject_i('0)
  );

  logic [31:0] last_xrf_data = '0;
  int          xrf_seen_cnt = 0;
  int          trap_cnt = 0;
  logic [2:0]  last_trap_reason = 3'd0;
  int          zvt_mf_cnt = 0;
  logic [`CN_OWNER_ID_WIDTH-1:0] last_mf_owner = '0;
  int          zvt_done_cnt = 0;

  always @(posedge clk) begin
    if (rst_n) begin
      if (async_rd_valid) begin
        last_xrf_data <= async_rd_data;
        xrf_seen_cnt  <= xrf_seen_cnt + 1;
      end
      if (trap_valid_o) begin
        trap_cnt         <= trap_cnt + 1;
        last_trap_reason <= trap_reason_o;
      end
      if (zvt_mode_fault_o) begin
        zvt_mf_cnt    <= zvt_mf_cnt + 1;
        last_mf_owner <= zvt_mode_fault_owner_o;
      end
      if (zvt_compute_done_o) begin
        zvt_done_cnt <= zvt_done_cnt + 1;
      end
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
  function automatic logic [24:0] enc_vtfmm(input logic [3:0] tile, input logic alt);
    return {6'b111100, 1'b1, 5'd8, 5'd16, 3'b001, {tile, alt}};
  endfunction
  function automatic logic [24:0] enc_vtmmu(input logic [3:0] tile);
    return {6'b111100, 1'b1, 5'd8, 5'd16, 3'b000, {tile, 1'b0}};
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
    inst_data[0].pc      = 32'h4000 + {tag_seq[15:0], 2'b00};
    inst_data[0].opcode  = op;
    inst_data[0].bits    = bits;
    inst_valid           = 4'b0001;
    while (!inst_ready[0] && g < 200) begin tick(1); g++; end
    if (g >= 200) $fatal(1, "C046_ASSERT mode_fault issue_one timeout");
    tick(1);
    inst_valid = '0;
  endtask

  task automatic wait_idle(input int max_cyc = 300);
    int g = 0;
    while ((!rvv_idle || zvt_busy_o) && g < max_cyc) begin tick(1); g++; end
    if (g >= max_cyc) $fatal(1, "C046_ASSERT mode_fault wait_idle timeout");
    tick(2);
  endtask

  task automatic read_xrf_elem0(input int c, input logic [4:0] vs2, output logic [31:0] val);
    int prev = xrf_seen_cnt;
    int g = 0;
    issue_one(c, RVV, enc_vmv_x_s(5'd3, vs2), 32'd0, 32'd0);
    while (xrf_seen_cnt == prev && g < 200) begin tick(1); g++; end
    if (g >= 200) $fatal(1, "C046_ASSERT mode_fault read_xrf_elem0 timeout");
    val = last_xrf_data;
  endtask

  bit group_a1_pass = 1'b0;
  bit group_a2_pass = 1'b0;
  bit group_a3_pass = 1'b0;
  bit group_b1_pass = 1'b0;
  int group_c_passed = 0;
  int group_c_failed = 0;

  initial begin
    logic [31:0] rd_val;
    int prev_mf, prev_done, prev_trap;

    inst_data = '0;
    rst_n = 1'b0; tick(4); rst_n = 1'b1; tick(4);

    // -----------------------------------------------------------------------
    // Group A1: Full-FP32 vtfmm.tvv (SEW32/LMUL4, mtwiden=1, altfmt=0)
    //           MUST fire zvt_mode_fault_o=1 and leave preloaded mt0 untouched!
    // -----------------------------------------------------------------------
    ctx_reset = 2'b11; tick(2); ctx_reset = 2'b00; tick(2);
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h3F80_0000, 32'd0); // sentinel 1.0
    issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
    issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h4000_0000, 32'd0); // 2.0
    issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h4040_0000, 32'd0); // 3.0
    wait_idle(200);

    prev_mf = zvt_mf_cnt; prev_done = zvt_done_cnt;
    issue_one(0, RVV, enc_vtfmm(4'd0, 1'b0), 32'd0, 32'd0); // illegal full-FP32 vtfmm!
    wait_idle(300);

    issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
    read_xrf_elem0(0, 5'd4, rd_val);
    wait_idle(200);

    group_a1_pass =
      (zvt_mf_cnt == prev_mf + 1) &&
      (last_mf_owner === '0) &&
      (zvt_done_cnt == prev_done) &&
      (rd_val === 32'h3F80_0000) &&
      (cn_ctx_zvt_fflags_o[0] === 5'd0);

    // -----------------------------------------------------------------------
    // Group A2: Ctx 1 full-FP32 vtfmm (owner=1 attribution) + FP16 non-altfmt
    //           vtfmm (SEW16/LMUL2, mtwiden=2, altfmt=0 -> rejected at decode)
    // -----------------------------------------------------------------------
    prev_mf = zvt_mf_cnt; prev_done = zvt_done_cnt;
    issue_one(1, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(1, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(1, RVV, enc_vmv_v_x(5'd8),  32'h4000_0000, 32'd0);
    issue_one(1, RVV, enc_vmv_v_x(5'd16), 32'h4040_0000, 32'd0);
    issue_one(1, RVV, enc_vtfmm(4'd0, 1'b0), 32'd0, 32'd0); // illegal full-FP32 on Ctx 1!
    wait_idle(300);
    // Also verify FP16 non-altfmt vtfmm produces zero PE execution and preserves mt0
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd2), 32'h0000_00C9); // altfmt=0!
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vtfmm(4'd0, 1'b0), 32'd0, 32'd0);
    wait_idle(300);

    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
    read_xrf_elem0(0, 5'd4, rd_val);
    wait_idle(200);

    group_a2_pass =
      (zvt_mf_cnt == prev_mf + 1) &&
      (last_mf_owner === 1'b1) &&
      (zvt_done_cnt == prev_done) &&
      (rd_val === 32'h3F80_0000) &&
      (cn_ctx_zvt_fflags_o[0] === 5'd0) &&
      (cn_ctx_zvt_fflags_o[1] === 5'd0);

    // -----------------------------------------------------------------------
    // Group A3: INT8 disabled mode (mtwiden=3, SEW8/LMUL1) + vtmmu
    //           MUST trap at RvvFrontEnd (trap_reason_o == 5) and keep mt0 clean!
    // -----------------------------------------------------------------------
    prev_trap = trap_cnt; prev_done = zvt_done_cnt;
    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd4, 2'd3), 32'h0000_00C0);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vtmmu(4'd0), 32'd0, 32'd0);
    wait_idle(200);

    issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
    issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
    issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
    read_xrf_elem0(0, 5'd4, rd_val);
    wait_idle(200);

    group_a3_pass =
      (trap_cnt == prev_trap + 1) &&
      (last_trap_reason == 3'd5) &&
      (zvt_done_cnt == prev_done) &&
      (rd_val === 32'h3F80_0000);

    // -----------------------------------------------------------------------
    // Group B1: FP32-MAC seed/drain orthogonality
    //           vtzero + vtmv.t.v + vtmv.v.t + vfncvtbf16 succeed with 0 fault;
    //           subsequent full-FP32 vtfmm faults without altering mt0.
    // -----------------------------------------------------------------------
    begin
      logic [31:0] fp32_rb, bf16_rb, post_mf_rb;
      int mf_before_seed, trap_before_seed, mf_before_fmm, done_before_fmm;

      ctx_reset = 2'b11; tick(2); ctx_reset = 2'b00; tick(2);
      frm = 3'd0;
      mf_before_seed = zvt_mf_cnt; trap_before_seed = trap_cnt;

      // Legal FP32-MAC seed & drain
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vtzero(4'd0), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h4040_0000, 32'd0); // 3.0
      issue_one(0, RVV, enc_vtmv_tv(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      read_xrf_elem0(0, 5'd4, fp32_rb);
      // Narrow to BF16
      issue_one(0, RVV, enc_vsetivli(10'h0c9, 5'd16), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      read_xrf_elem0(0, 5'd24, bf16_rb);
      wait_idle(200);

      // Now attempt illegal full-FP32 vtfmm in FP32-MAC mode -> MUST fault!
      issue_one(0, RVV, enc_msetmtype(), mk_mtype(14'd16, 3'd1, 2'd1), 32'h0000_00D2);
      issue_one(0, RVV, enc_msettn(),    32'd16, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd8),  32'h4000_0000, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd16), 32'h4000_0000, 32'd0);
      wait_idle(200);
      mf_before_fmm = zvt_mf_cnt; done_before_fmm = zvt_done_cnt;
      issue_one(0, RVV, enc_vtfmm(4'd0, 1'b0), 32'd0, 32'd0);
      wait_idle(300);

      issue_one(0, RVV, enc_vtmv_vt(5'd4), mk_tss(4'd0, 4'd0), 32'd0);
      read_xrf_elem0(0, 5'd4, post_mf_rb);
      wait_idle(200);

      group_b1_pass =
        (trap_cnt == trap_before_seed) &&
        (mf_before_fmm == mf_before_seed) &&
        (fp32_rb === 32'h4040_0000) &&
        (bf16_rb[15:0] === 16'h4040) &&
        (zvt_mf_cnt == mf_before_fmm + 1) &&
        (zvt_done_cnt == done_before_fmm) &&
        (post_mf_rb === 32'h4040_0000);
    end

    // -----------------------------------------------------------------------
    // Group C: Illegal frm in {7, 5, 6} from C011 known_vectors.json
    //          MUST trap at RvvFrontEnd (trap_reason_o == 4), zero flags.
    // -----------------------------------------------------------------------
    for (int k = 0; k < C046_NUM_FRM_VECS; k++) begin
      int t0;
      ctx_reset = 2'b11; tick(2); ctx_reset = 2'b00; tick(2);
      frm = 3'd0;
      issue_one(0, RVV, enc_vsetivli(10'h0d1, 5'd4), 32'd0, 32'd0);
      issue_one(0, RVV, enc_vmv_v_x(5'd4), 32'h3F80_0000, 32'd0);
      issue_one(0, RVV, enc_vsetivli(10'h0c8, 5'd4), 32'd0, 32'd0);
      wait_idle(200);

      t0 = trap_cnt;
      frm = FRM_VAL[k];
      issue_one(0, RVV, enc_vfncvtbf16(5'd24, 5'd4), 32'd0, 32'd0);
      wait_idle(200);
      if ((trap_cnt == t0 + 1) && (last_trap_reason == 3'd4) &&
          (cn_ctx_fflags_o[0] == 5'd0) && (cn_ctx_zvt_fflags_o[0] == 5'd0)) begin
        group_c_passed++;
      end else begin
        group_c_failed++;
        $display("FRM_FAIL[%0d] id=%s frm=%0d trap_delta=%0d reason=%0d",
                 k, FRM_ID[k], FRM_VAL[k], trap_cnt - t0, last_trap_reason);
      end
    end

    $display("C046_MODE_FAULT_JSON_BEGIN");
    $display("{");
    $display("  \"group_a1_full_fp32_pass\": %s,", group_a1_pass ? "true" : "false");
    $display("  \"group_a2_fp16_no_altfmt_pass\": %s,", group_a2_pass ? "true" : "false");
    $display("  \"group_a3_int8_disabled_pass\": %s,", group_a3_pass ? "true" : "false");
    $display("  \"group_b1_fp32_seed_drain_ortho_pass\": %s,", group_b1_pass ? "true" : "false");
    $display("  \"group_c_frm_total\": %0d,", C046_NUM_FRM_VECS);
    $display("  \"group_c_frm_passed\": %0d,", group_c_passed);
    $display("  \"group_c_frm_failed\": %0d,", group_c_failed);
    $display("  \"overall_pass\": %s",
             (group_a1_pass && group_a2_pass && group_a3_pass && group_b1_pass && (group_c_failed == 0))
             ? "true" : "false");
    $display("}");
    $display("C046_MODE_FAULT_JSON_END");

    if (!group_a1_pass || !group_a2_pass || !group_a3_pass || !group_b1_pass || group_c_failed != 0) begin
      $fatal(1, "C046_MODE_FAULT_FAIL a1=%0b a2=%0b a3=%0b b1=%0b c_fail=%0d",
             group_a1_pass, group_a2_pass, group_a3_pass, group_b1_pass, group_c_failed);
    end
    $finish;
  end
endmodule
