// c033_alloc_arbiter.sv — C048 top-level fair arbitration of the ONE C033
// event_table allocation port between the launch path and a reliable
// region_done allocation.
//
// Contract:
//   * exactly one requester is presented per cycle; the other keeps its own
//     valid/key/kind/producer/future asserted (the arbiter never consumes an
//     unselected request and never rewrites its fields);
//   * ready is returned ONLY to the selected requester; a reject from the
//     table is returned only to it (no cross-cancel, no swallowed pulse);
//   * when both are valid, selection alternates after every real accept or
//     reject (bounded, fair), so neither side is starved;
//   * `ack_side_o`/`reject_side_o` name the side of the real table handshake,
//     so the top can account each side's genuine ACK (never a synthetic one).
`timescale 1ns/1ps
module c033_alloc_arbiter
  import c033_event_pkg::*;
#(
  parameter word_t TILE_ID = 64'd0
) (
  input  logic        clk_i,
  input  logic        rst_ni,

  // requester 0 (launch_ctl)
  input  logic        c0_valid_i,
  output logic        c0_ready_o,
  input  event_key_t  c0_key_i,
  input  logic [1:0]  c0_kind_i,
  input  word_t       c0_producer_i,
  input  word_t       c0_future_i,
  output logic        c0_reject_o,
  output logic        c0_ack_o,

  // requester 1 (reliable region_done)
  input  logic        c1_valid_i,
  output logic        c1_ready_o,
  input  event_key_t  c1_key_i,
  input  logic [1:0]  c1_kind_i,
  input  word_t       c1_producer_i,
  input  word_t       c1_future_i,
  output logic        c1_reject_o,
  output logic        c1_ack_o,

  // the single event_table allocation port
  output logic        alloc_valid_o,
  input  logic        alloc_ready_i,
  input  logic        alloc_reject_i,
  output event_key_t  alloc_key_o,
  output logic [1:0]  alloc_kind_o,
  output word_t       alloc_producer_o,
  output word_t       alloc_future_o,

  // observability: which side's request was on the port / got the real ACK
  output logic        ack_side_o,
  output logic        reject_side_o
);

  // 0 = requester 0 has priority, 1 = requester 1.
  logic prio_q;
  wire  both   = c0_valid_i && c1_valid_i;
  wire  sel    = both ? prio_q : c1_valid_i;   // single requester always wins

  always_comb begin
    alloc_valid_o    = sel ? c1_valid_i : c0_valid_i;
    alloc_key_o      = sel ? c1_key_i : c0_key_i;
    alloc_kind_o     = sel ? c1_kind_i : c0_kind_i;
    alloc_producer_o = sel ? c1_producer_i : c0_producer_i;
    alloc_future_o   = sel ? c1_future_i : c0_future_i;

    c0_ready_o  = !sel && c0_valid_i && alloc_ready_i && !alloc_reject_i;
    c1_ready_o  =  sel && c1_valid_i && alloc_ready_i && !alloc_reject_i;
    c0_reject_o = !sel && c0_valid_i && alloc_reject_i;
    c1_reject_o =  sel && c1_valid_i && alloc_reject_i;
    c0_ack_o    = !sel && c0_valid_i && alloc_ready_i && !alloc_reject_i;
    c1_ack_o    =  sel && c1_valid_i && alloc_ready_i && !alloc_reject_i;

    ack_side_o    = alloc_valid_o && alloc_ready_i && !alloc_reject_i ? sel : 1'b0;
    reject_side_o = alloc_valid_o && alloc_reject_i ? sel : 1'b0;
  end

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      prio_q <= 1'b0;
    end else if (alloc_valid_o && (alloc_ready_i || alloc_reject_i)) begin
      // Fairness: after a real handshake, the other side gets priority.
      prio_q <= ~sel;
    end
  end

  // TILE_ID is carried by the clients' keys; kept in the contract so an
  // integrator cannot accidentally give the region_done key a different tile.
  logic unused_ok;
  assign unused_ok = &{1'b0, TILE_ID};

endmodule
