// tb_fault_report.sv - directed full-top test of the real first-fault path:
// an untrusted PROGRAM_INSTALL (no matching trusted setup) faults closed
// inside the real install_service, the pulse captures in the real
// first_fault_latch, and a FAULT_REPORT frame must emerge on the CTRL T2G
// channel with the verbatim C017 fault code. The negative control (no fault)
// must produce no FAULT_REPORT.
//
// Everything runs inside the full coral_tile_scalar_top: program_bridge,
// install_service, first_fault_latch, endpoint arbitration - no bypass.
`timescale 1ns/1ps
module tb_fault_report;
  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  logic [4:0]    g2t_valid = '0;
  logic [4:0]    g2t_ready;
  logic [24:0]   g2t_words_flat = '0;
  logic [5439:0] g2t_frame_flat = '0;
  logic [4:0]    t2g_valid;
  logic [4:0]    t2g_ready = 5'b11111;
  logic [24:0]   t2g_words_flat;
  logic [5439:0] t2g_frame_flat;
  logic [31:0]   fatal_code;
  logic          frep_seen = 1'b0;
  logic [63:0]   frep_code, frep_source, frep_severity, frep_ctx_slot;

  coral_tile_scalar_top #(
    .CONTEXT_COUNT(2), .TILE_ID(64'd0)
  ) dut (
    .clk, .rst_n,
    .g2t_valid, .g2t_ready, .g2t_words_flat, .g2t_frame_flat,
    .t2g_valid, .t2g_ready, .t2g_words_flat, .t2g_frame_flat,
    .fatal_code, .posedge_count(), .dbg_last_g2t_word0_64(),
    .setup_valid_i(1'b0), .setup_ready_o(),
    .setup_program_id_i64(64'd0), .setup_version_i64(64'd0),
    .setup_package_hash_i256(256'd0), .setup_program_epoch_i64(64'd0),
    .setup_slot_i64(64'd0), .setup_text_base_i64(64'd0),
    .setup_text_len_i64(64'd0), .setup_text_digest_i256(256'd0),
    .setup_entry_pc_i64(64'd0),
    .program_handle_valid_o(), .program_handle_o64(),
    .retire_valid_o(), .retire_records_o()
  );

  // frozen generated-header CSR constant widths; repo-convention waiver.
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  int errors = 0;
  task automatic chk(input bit cond, input string msg);
    if (!cond) begin
      errors++;
      $display("FAIL: %s (t=%0t)", msg, $time);
    end
  endtask

  // watch the CTRL T2G channel: decode any FAULT_REPORT frame
  always @(posedge clk) begin
    if (rst_n && t2g_valid[0] && t2g_ready[0]) begin
      if (t2g_frame_flat[0 +: 64] == 64'(CN_MSG_FAULT_REPORT)) begin
        frep_seen     <= 1'b1;
        frep_code     <= t2g_frame_flat[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CODE)*64 +: 64];
        frep_source   <= t2g_frame_flat[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SOURCE_ID)*64 +: 64];
        frep_severity <= t2g_frame_flat[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_SEVERITY)*64 +: 64];
        frep_ctx_slot <= t2g_frame_flat[(CN_HEADER_WORDS + CN_OFF_FAULT_REPORT_CTX_SLOT)*64 +: 64];
      end
    end
  end

  task automatic send_g2t(input int ch, input logic [4:0] words, input logic [1087:0] frame);
    @(negedge clk);
    g2t_valid[ch] = 1'b1;
    g2t_words_flat[ch*5 +: 5] = words;
    g2t_frame_flat[ch*1088 +: 1088] = frame;
    @(negedge clk);
    g2t_valid[ch] = 1'b0;
  endtask

  initial begin
    repeat (6) @(posedge clk);
    rst_n = 1;
    repeat (10) @(posedge clk);

    // ---------------------------------------------------------------
    // control: no faults yet -> no FAULT_REPORT within a quiet window
    // ---------------------------------------------------------------
    repeat (30) @(posedge clk);
    chk(!frep_seen, "no FAULT_REPORT without a fault");

    // ---------------------------------------------------------------
    // untrusted PROGRAM_INSTALL (no trusted setup): faults closed inside
    // the real install_service with FC_INVALID_DESCRIPTOR (wire code 0).
    // ---------------------------------------------------------------
    begin
      logic [1087:0] fr;
      fr = '0;
      fr[0*64 +: 64] = 64'(CN_MSG_PROGRAM_INSTALL);
      fr[1*64 +: 64] = 64'(CN_WORDS_PROGRAM_INSTALL);
      fr[2*64 +: 64] = 64'd0;
      fr[3*64 +: 64] = 64'd0;
      fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_ID)*64 +: 64] = 64'hdead0001;
      fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_VERSION)*64 +: 64] = 64'd7;
      fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_PROGRAM_EPOCH)*64 +: 64] = 64'd99;
      fr[(CN_HEADER_WORDS + CN_OFF_PROGRAM_INSTALL_SLOT)*64 +: 64] = 64'd0;
      send_g2t(2, 5'(CN_HEADER_WORDS + CN_WORDS_PROGRAM_INSTALL), fr);
    end

    // the install decide stage, the latch capture and the report emission
    // are all real hardware; allow a generous but bounded window.
    begin
      int waitc;
      waitc = 0;
      while (!frep_seen && waitc < 200) begin
        @(posedge clk);
        waitc++;
      end
    end
    chk(frep_seen, "FAULT_REPORT emitted on the CTRL channel");
    if (frep_seen) begin
      chk(frep_code == 64'd0, "fault code is FC_INVALID_DESCRIPTOR (0)");
      chk(frep_source == 64'd3, "source id is the install service");
      chk(frep_severity == 64'd2, "severity is tile-scoped for residency integrity");
    end
    // a real engine fault must never convert into the C ABI fatal path
    chk(fatal_code == 32'd0, "no C ABI fatal conversion for an engine fault");

    if (errors == 0) $display("TB_FAULT_REPORT_PASS");
    else $display("TB_FAULT_REPORT_FAIL errors=%0d", errors);
    $finish;
  end

  initial begin
    #300000;
    $display("TB_FAULT_REPORT_FAIL timeout");
    $finish;
  end
endmodule
