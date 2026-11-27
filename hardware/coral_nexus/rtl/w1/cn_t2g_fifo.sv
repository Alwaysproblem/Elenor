// cn_t2g_fifo.sv — C040a T2G frame FIFO of the Tile CTRL/EVENT endpoint.
//
// One per Tile -> Group channel (CTRL, EVENT). Every frame the endpoint emits
// is pushed here complete (17 x 64-bit words plus the receipt that says which
// real event produced it) and leaves in push order through ONE registered
// link stage: the frame offered on the link is held byte-stable while
// `out_ready_i` is low and leaves only on the `out_valid_o && out_ready_i`
// edge. That load edge is the only place a message_seq is spent: word 2 of the
// frame is stamped with the channel's own monotonic counter when the frame
// moves from storage to the link stage, so each link's sequence is gapless in
// departure order whatever order the pushes arrived in.
//
// Backpressure is explicit: `push_ready_o` is low when the storage and the
// link stage are both occupied. Every producer (an endpoint reply, a terminal
// record, a reset ACK) gates its own source on it; nothing here drops or
// overwrites a frame, and an overrun is an endpoint protocol error.
`timescale 1ns/1ps
module cn_t2g_fifo
  import c033_event_pkg::*;
  import c040_endpoint_pkg::*;
#(
  parameter int unsigned DEPTH = 8,
  localparam int unsigned PTR_W = (DEPTH <= 1) ? 1 : $clog2(DEPTH),
  localparam int unsigned CNT_W = $clog2(DEPTH + 1)
) (
  input  logic       clk,
  input  logic       rst_n,
  input  logic       push_valid_i,
  output logic       push_ready_o,
  input  t2g_entry_t push_data_i,
  output logic       out_valid_o,
  output t2g_entry_t out_data_o,
  input  logic       out_ready_i,
  output word_t      seq_o,          // next message_seq this link will stamp
  output logic [CNT_W-1:0] count_o,  // frames in storage (link stage excluded)
  output logic       empty_o         // nothing stored and nothing offered
);
  t2g_entry_t mem [0:DEPTH-1];
  logic [PTR_W-1:0] head, tail;
  logic [CNT_W-1:0] count;
  logic out_valid;
  t2g_entry_t out_data;
  word_t seq;

  logic fire, load, push;
  assign fire = out_valid && out_ready_i;
  assign load = (fire || !out_valid) && (count != 0);
  assign push_ready_o = (count < CNT_W'(DEPTH)) || load;
  assign push = push_valid_i && push_ready_o;
  assign out_valid_o = out_valid;
  assign out_data_o = out_data;
  assign seq_o = seq;
  assign count_o = count;
  assign empty_o = (count == 0) && !out_valid;

  function automatic t2g_entry_t stamped(input t2g_entry_t value, input word_t seq_value);
    stamped = value;
    stamped.frame[2*64 +: 64] = seq_value;
  endfunction

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      head <= '0;
      tail <= '0;
      count <= '0;
      out_valid <= 1'b0;
      out_data <= '0;
      seq <= '0;
    end else begin
      if (push_valid_i && !push_ready_o) $error("C040A_ASSERT t2g fifo overrun");
      if (load) begin
        out_valid <= 1'b1;
        out_data <= stamped(mem[head], seq);
        seq <= seq + 64'd1;
        head <= (head == PTR_W'(DEPTH - 1)) ? '0 : head + PTR_W'(1);
      end else if (fire) begin
        out_valid <= 1'b0;
      end
      if (push) begin
        mem[tail] <= push_data_i;
        tail <= (tail == PTR_W'(DEPTH - 1)) ? '0 : tail + PTR_W'(1);
        if (!load) count <= count + CNT_W'(1);
      end else if (load) begin
        count <= count - CNT_W'(1);
      end
    end
  end
endmodule
