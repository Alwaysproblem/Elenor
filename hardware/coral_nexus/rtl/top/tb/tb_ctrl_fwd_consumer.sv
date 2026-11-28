// tb_ctrl_fwd_consumer.sv — directed unit test of the C040e consumer for the
// CTRL/EVENT frames the C040a endpoint forwards (rtl/top/ctrl_fwd_consumer.sv).
//
// Scenario coverage (GATE_NOTIFY authority over the L1 memory issue gate):
//  1. Reset: the L1 issue gate is CLOSED (memory work waits for the Group).
//  2. Run-start cold-sync pair L1(open) then L2(open), exactly the two frames
//     GateWakeCoordinator.sync_run_start emits: the gate opens on the L1
//     notification and the L2 notification changes nothing.
//  3. L2-only transition (closed) while L1 stays open: the gate stays OPEN.
//  4. L1 closed: the gate closes.
//  5. L2 open while L1 is closed: the gate stays CLOSED. This unlike-state pair
//     is what the open/open oneTile smoke cannot distinguish.
//  6. L1 open: the gate reopens.
//  7. Every notification is consumed as gate work exactly once (never dropped
//     as unsupported), and the forwarded channels stay ready while idle.
//
// One `C040E_PASS tb_ctrl_fwd_consumer contexts=N checks=K` record per run.
`timescale 1ns/1ps
module tb_ctrl_fwd_consumer #(parameter int unsigned CONTEXT_COUNT = 2) ();
  import c033_event_pkg::*;
  import c034_reset_pkg::*;

  localparam int unsigned FRAME_W = 1088;
  localparam int unsigned NOTIFICATIONS = 6;
  // Frozen wire enums (pipeline_validator/cosim/wire.py), index-encoded.
  localparam logic [63:0] LEVEL_L1 = 64'd0; // gate_level  = [l1, l2]
  localparam logic [63:0] LEVEL_L2 = 64'd1;
  localparam logic [63:0] STATE_CLOSED = 64'd0; // gate_state = [closed, open]
  localparam logic [63:0] STATE_OPEN = 64'd1;

  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  logic clk = 1'b0, rst_n = 1'b0;
  always #5 clk = ~clk;

  logic [1:0] fwd_valid, fwd_ready;
  logic [9:0] fwd_words;
  logic [2*FRAME_W-1:0] fwd_frame;
  logic gate_open, unsupported_seen;
  logic [63:0] gate_count, dropped;

  ctrl_fwd_consumer #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .PROG_SLOTS(2), .TILE_ID(64'd0)
  ) dut (
    .clk(clk),
    .rst_n(rst_n),
    .fwd_valid_i(fwd_valid),
    .fwd_ready_o(fwd_ready),
    .fwd_words_flat_i(fwd_words),
    .fwd_frame_flat_i(fwd_frame),
    // No QUERY_CAPS / FAULT_ACK / EVENT_NOTIFY is driven here: their egress stays idle.
    .resp_valid_o(),
    .resp_ready_i(1'b0),
    .resp_words_o(),
    .resp_frame_o(),
    .group_poisoned_o(),
    .gate_open_o(gate_open),
    .fault_ack_valid_o(),
    .fault_ack_tile_o(),
    .notify_comp_o(),
    .notify_valid_o(),
    .notify_ready_i(1'b0),
    .query_count_o(),
    .gate_count_o(gate_count),
    .poison_count_o(),
    .faultack_count_o(),
    .notify_count_o(),
    .dropped_unsupported_o(dropped),
    .unsupported_seen_o(unsupported_seen)
  );

  function automatic logic [FRAME_W-1:0] gate_frame(
    input logic [63:0] level, input logic [63:0] state, input logic [63:0] generation
  );
    logic [FRAME_W-1:0] f;
    f = '0;
    f[0*64 +: 64] = 64'(CN_MSG_GATE_NOTIFY);
    f[1*64 +: 64] = 64'(CN_WORDS_GATE_NOTIFY);
    f[(CN_HEADER_WORDS + CN_OFF_GATE_NOTIFY_LEVEL)*64 +: 64] = level;
    f[(CN_HEADER_WORDS + CN_OFF_GATE_NOTIFY_STATE)*64 +: 64] = state;
    f[(CN_HEADER_WORDS + CN_OFF_GATE_NOTIFY_PROFILE_GENERATION)*64 +: 64] = generation;
    return f;
  endfunction

  int checks = 0;

  // The gate state is a register: sample it after the posedge that consumed the frame.
  task automatic check_gate(input bit expect_open, input string name);
    checks += 1;
    @(negedge clk);
    if (gate_open !== expect_open) begin
      $fatal(
        1,
        "C040E_ASSERT tb_ctrl_fwd_consumer %s: gate_open_o=%b expected %b check=%0d",
        name,
        gate_open,
        expect_open,
        checks
      );
    end
  endtask

  // One exact C017 GATE_NOTIFY frame on the forwarded CTRL channel (word 2 = message_seq
  // and word 3 = reserved stay zero: the consumer reads neither).
  task automatic send_gate(input logic [63:0] level, input logic [63:0] state);
    if (fwd_ready !== 2'b11) begin
      $fatal(
        1,
        "C040E_ASSERT tb_ctrl_fwd_consumer: forwarded channels not ready while idle (%b)",
        fwd_ready
      );
    end
    @(negedge clk);
    fwd_frame[0 +: FRAME_W] <= gate_frame(level, state, 64'd0);
    fwd_words <= 10'(CN_HEADER_WORDS + CN_WORDS_GATE_NOTIFY);
    fwd_valid[0] <= 1'b1;
    @(negedge clk); // exactly one posedge saw the frame
    fwd_valid[0] <= 1'b0;
  endtask

  initial begin
    fwd_valid = '0;
    fwd_frame = '0;
    fwd_words = '0;
    repeat (3) @(negedge clk);
    rst_n = 1'b1;

    check_gate(1'b0, "reset: L1 issue gate closed");
    // The run-start cold-sync pair, in the coordinator's emission order (L1, then L2).
    send_gate(LEVEL_L1, STATE_OPEN);
    check_gate(1'b1, "cold-sync L1 open opens the gate");
    send_gate(LEVEL_L2, STATE_OPEN);
    check_gate(1'b1, "cold-sync L2 open leaves an open gate open");
    // Unlike L1/L2 states: only the L1 notification may move the L1 issue gate.
    send_gate(LEVEL_L2, STATE_CLOSED);
    check_gate(1'b1, "L2 closed must not close an open L1 gate");
    send_gate(LEVEL_L1, STATE_CLOSED);
    check_gate(1'b0, "L1 closed closes the gate");
    send_gate(LEVEL_L2, STATE_OPEN);
    check_gate(1'b0, "L2 open must not reopen a closed L1 gate");
    send_gate(LEVEL_L1, STATE_OPEN);
    check_gate(1'b1, "L1 open reopens the gate");
    // Every notification was consumed as gate work exactly once, whatever its level.
    if (
      gate_count !== 64'(NOTIFICATIONS) || dropped !== 64'd0 || unsupported_seen !== 1'b0
      || fwd_ready !== 2'b11
    ) begin
      $fatal(
        1,
        "C040E_ASSERT tb_ctrl_fwd_consumer: after %0d notifications gate_count_o=%0d dropped=%0d unsupported=%b fwd_ready=%b",
        NOTIFICATIONS,
        gate_count,
        dropped,
        unsupported_seen,
        fwd_ready
      );
    end

    $display("C040E_PASS tb_ctrl_fwd_consumer contexts=%0d checks=%0d", CONTEXT_COUNT, checks);
    $finish;
  end

  initial begin
    #100000;
    $fatal(1, "C040E_ASSERT tb_ctrl_fwd_consumer watchdog: no progress");
    $finish;
  end
endmodule
