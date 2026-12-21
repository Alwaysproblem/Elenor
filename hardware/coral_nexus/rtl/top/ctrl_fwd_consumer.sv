// ctrl_fwd_consumer.sv — C040e consumer of the CTRL/EVENT frames the C040a
// endpoint forwards because it does not own them.
//
// Owned frames and their real effects:
//   * QUERY_CAPS (CTRL): answered with one CAPS_RESP T2G frame carrying the
//     tile's real geometry (CONTEXT_COUNT, PROG_SLOTS, stream_supported=0).
//   * POISON (CTRL): latches group_poisoned_o (level) for the endpoint's
//     reset-segment input.
//   * GATE_NOTIFY (CTRL): opens/closes the L1 memory issue gate
//     (lsu_mslot issue_enable and the memory-bridge MFE/cache request gate).
//     Initial state after reset is CLOSED: memory work waits for the Group's
//     first gate notification.
//     Only an L1-level notification carries authority over this gate; L2-level
//     notifications are consumed without effect on it.
//   * FAULT_ACK (CTRL): presented to the first_fault_latch's authorized ack
//     path TOGETHER WITH the frame's tile_id (fault_ack_tile_o rides the
//     fault_ack_valid_o pulse): only the latch decides, by that tile_id,
//     whether the ack names this tile (a wrong-tile ack must be ignored).
//   * EVENT_NOTIFY (EVENT): completes the named event in the real
//     event_table with the exact key carried on the wire (status/error
//     passthrough; producer id = the external-producer constant).
//
// Every other forwarded frame is unsupported work: it is consumed (never
// backpressured forever) and counted in dropped_unsupported_o with the
// sticky unsupported_seen_o flag — never silently acknowledged as success,
// and the ABI fatal projection may treat it as incomplete. Nothing is ever
// fabricated in response.
`timescale 1ns/1ps
module ctrl_fwd_consumer
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned PROG_SLOTS = 2,
  parameter word_t TILE_ID = 64'd0
) (
  input  logic          clk,
  input  logic          rst_n,
`ifdef CN_CU_V4_EXEC
  // V4-16: exact 1-cycle RESUME_DONE ACK fire edge (gated by !ep_reset_done).
  // Clears poison_q atomically unless a new POISON fires on the same edge.
  input  logic          reset_resume_fire_i,
`endif

  // forwarded frames from the endpoint: [0]=CTRL, [1]=EVENT
  input  logic [1:0]    fwd_valid_i,
  output logic [1:0]    fwd_ready_o,
  input  logic [9:0]    fwd_words_flat_i,
  input  logic [2175:0] fwd_frame_flat_i,

  // CAPS_RESP egress onto the CTRL T2G link: single-frame queue interface.
  // The top muxes this with the endpoint's own t2g output (endpoint first).
  output logic          resp_valid_o,
  input  logic          resp_ready_i,
  output logic [4:0]    resp_words_o,
  output logic [1087:0] resp_frame_o,

  // effects
  output logic          group_poisoned_o,
  output logic          gate_open_o,
  output logic          fault_ack_valid_o,
  output logic [63:0]   fault_ack_tile_o,
  output c033_event_pkg::completion_t   notify_comp_o,
  output logic          notify_valid_o,
  input  logic          notify_ready_i,

  // observability
  output logic [63:0]   query_count_o,
  output logic [63:0]   gate_count_o,
  output logic [63:0]   poison_count_o,
  output logic [63:0]   faultack_count_o,
  output logic [63:0]   notify_count_o,
  output logic [63:0]   dropped_unsupported_o,
  output logic          unsupported_seen_o
);
  // frozen generated-header CSR constant widths; repo-convention waiver.
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  // Frozen wire enum gate_level = [l1, l2] (pipeline_validator/cosim/wire.py), index-encoded.
  localparam logic [63:0] GATE_LEVEL_L1 = 64'd0;
  function automatic logic [63:0] fw(input logic [1087:0] f, input int i);
    return f[i*64 +: 64];
  endfunction

  logic [63:0] q_n, gate_n, poi_n, fa_n, not_n, drop_n;
  assign query_count_o = q_n;
  assign gate_count_o = gate_n;
  assign poison_count_o = poi_n;
  assign faultack_count_o = fa_n;
  assign notify_count_o = not_n;
  assign dropped_unsupported_o = drop_n;

  logic unsupported_q;
  assign unsupported_seen_o = unsupported_q;
  logic poison_q, gate_q;
  assign group_poisoned_o = poison_q;
  assign gate_open_o = gate_q;
  logic fault_ack_q;
  assign fault_ack_valid_o = fault_ack_q;
  logic [63:0] fault_ack_tile_q;
  assign fault_ack_tile_o = fault_ack_tile_q;

  // one-frame response buffer
  logic [1087:0] resp_frame_q;
  logic [4:0]    resp_words_q;
  logic          resp_valid_q;
  assign resp_frame_o = resp_frame_q;
  assign resp_words_o = resp_words_q;
  assign resp_valid_o = resp_valid_q;

  // notification completion (one deep; overflow backpressures the EVENT fwd)
  c033_event_pkg::completion_t ncomp_q;
  logic        nvalid_q;
  assign notify_comp_o = ncomp_q;
  assign notify_valid_o = nvalid_q;

  wire [1087:0] ctrl_frame = fwd_frame_flat_i[0 +: 1088];
  wire [1087:0] evt_frame  = fwd_frame_flat_i[1088 +: 1088];
  wire [63:0]   ctrl_type  = fw(ctrl_frame, 0);
  wire [63:0]   evt_type   = fw(evt_frame, 0);

  wire is_caps   = fwd_valid_i[0] && ctrl_type == 64'(CN_MSG_QUERY_CAPS);
  wire is_gate   = fwd_valid_i[0] && ctrl_type == 64'(CN_MSG_GATE_NOTIFY);
  wire is_poison = fwd_valid_i[0] && ctrl_type == 64'(CN_MSG_POISON);
  wire is_fack   = fwd_valid_i[0] && ctrl_type == 64'(CN_MSG_FAULT_ACK);
  wire is_notify = fwd_valid_i[1] && evt_type == 64'(CN_MSG_EVENT_NOTIFY);

  wire ctrl_known = is_caps || is_gate || is_poison || is_fack;
  // consume CTRL always; consume EVENT notifications only when the
  // completion slot is free (backpressure is real), others always.
  assign fwd_ready_o[0] = 1'b1;
  assign fwd_ready_o[1] = is_notify ? !nvalid_q : 1'b1;

  wire ctrl_fire = fwd_valid_i[0] && fwd_ready_o[0];
  wire evt_fire  = fwd_valid_i[1] && fwd_ready_o[1];

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      q_n <= '0; gate_n <= '0; poi_n <= '0; fa_n <= '0; not_n <= '0; drop_n <= '0;
      unsupported_q <= 1'b0;
      poison_q <= 1'b0;
      gate_q <= 1'b0;
      fault_ack_q <= 1'b0;
      fault_ack_tile_q <= '0;
      resp_frame_q <= '0;
      resp_words_q <= '0;
      resp_valid_q <= 1'b0;
      ncomp_q <= '0;
      nvalid_q <= 1'b0;
    end else begin
      fault_ack_q <= 1'b0;

      if (ctrl_fire) begin
        if (is_caps) begin
          q_n <= q_n + 64'd1;
          // CAPS_RESP: header + {txn_id, context_count, program_slots, stream_supported}
          resp_frame_q <= '0;
          resp_frame_q[0*64 +: 64] <= 64'(CN_MSG_CAPS_RESP);
          resp_frame_q[1*64 +: 64] <= 64'(CN_WORDS_CAPS_RESP);
          resp_frame_q[2*64 +: 64] <= fw(ctrl_frame, 2);   // echo message_seq
          resp_frame_q[3*64 +: 64] <= 64'd0;
          resp_frame_q[(CN_HEADER_WORDS + CN_OFF_CAPS_RESP_TXN_ID)*64 +: 64] <=
            fw(ctrl_frame, CN_HEADER_WORDS + CN_OFF_QUERY_CAPS_TXN_ID);
          resp_frame_q[(CN_HEADER_WORDS + CN_OFF_CAPS_RESP_CONTEXT_COUNT)*64 +: 64] <= 64'(CONTEXT_COUNT);
          resp_frame_q[(CN_HEADER_WORDS + CN_OFF_CAPS_RESP_PROGRAM_SLOTS)*64 +: 64] <= 64'(PROG_SLOTS);
          resp_frame_q[(CN_HEADER_WORDS + CN_OFF_CAPS_RESP_STREAM_SUPPORTED)*64 +: 64] <= 64'd0;
          resp_words_q <= 5'(CN_HEADER_WORDS + CN_WORDS_CAPS_RESP);
          resp_valid_q <= 1'b1;
        end else if (is_gate) begin
          gate_n <= gate_n + 64'd1;
          // gate_q is the L1 memory issue gate: only an L1 notification carries authority
          // over it. An L2 notification -- the second half of the run-start cold-sync pair,
          // or an L2-only profile transition -- must neither reopen a closed L1 gate nor
          // close an open one.
          if (fw(ctrl_frame, CN_HEADER_WORDS + CN_OFF_GATE_NOTIFY_LEVEL) == GATE_LEVEL_L1) begin
            gate_q <= fw(ctrl_frame, CN_HEADER_WORDS + CN_OFF_GATE_NOTIFY_STATE) != 64'd0;
          end
        end else if (is_poison) begin
          poi_n <= poi_n + 64'd1;
          poison_q <= 1'b1;
        end else if (is_fack) begin
          fa_n <= fa_n + 64'd1;
          fault_ack_q <= 1'b1;
          fault_ack_tile_q <= fw(ctrl_frame, CN_HEADER_WORDS + CN_OFF_FAULT_ACK_TILE_ID);
        end else begin
          drop_n <= drop_n + 64'd1;
          unsupported_q <= 1'b1;
        end
      end
`ifdef CN_CU_V4_EXEC
      if (reset_resume_fire_i && !(ctrl_fire && is_poison)) begin
        poison_q <= 1'b0;
      end
`endif

      if (resp_valid_q && resp_ready_i) begin
        resp_valid_q <= 1'b0;
      end

      if (evt_fire) begin
        if (is_notify) begin
          not_n <= not_n + 64'd1;
          nvalid_q <= 1'b1;
          ncomp_q.key.ctx.tile_id         <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_TILE_ID);
          ncomp_q.key.ctx.ctx_slot        <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_CTX_SLOT);
          ncomp_q.key.ctx.ctx_generation  <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_CTX_GENERATION);
          ncomp_q.key.local_event_id      <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_LOCAL_EVENT_ID);
          ncomp_q.key.event_generation    <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_EVENT_GENERATION);
          ncomp_q.key.seq                 <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_SEQUENCE);
          ncomp_q.key.scope               <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_SCOPE)[1:0];
          ncomp_q.status                  <= event_status_t'(fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_STATUS)[2:0]);
          ncomp_q.producer_id             <= 64'h2_0000_0001;
          ncomp_q.error_code              <= fw(evt_frame, CN_HEADER_WORDS + CN_OFF_EVENT_NOTIFY_ERROR_CODE);
        end else begin
          drop_n <= drop_n + 64'd1;
          unsupported_q <= 1'b1;
        end
      end

      if (nvalid_q && notify_ready_i) begin
        nvalid_q <= 1'b0;
      end
    end
  end
endmodule
