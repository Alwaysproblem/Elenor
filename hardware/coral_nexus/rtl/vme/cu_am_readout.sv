// One committed AM stream owns all 16 x 32 B slots until its last DATA
// handshake. Only child descriptors queue here; payload stays in the slots.
`timescale 1ns/1ps
module cu_am_readout #(
  parameter int META_W
) (
  input  logic clk_i, rst_ni, flush_i,
  input  logic [1:0] cancel_i,

  input  logic req_valid_i,
  output logic req_ready_o,
  input  logic req_bank_i,
  input  logic [31:0] req_txn_i,
  input  logic [3:0] req_row_i,
`ifdef CN_CU_R5_EXEC
  input  logic [4:0] req_rows_i,
`endif
  input  logic [1:0] req_child_i,
  input  logic [63:0] req_tag_i,
  input  logic [META_W-1:0] req_meta_i,

  output logic rd_valid_o,
  input  logic rd_ready_i,
  output logic rd_bank_o,
  output logic [31:0] rd_txn_o,
  output logic [3:0] rd_row_o, rd_col_o,
  input  logic [31:0] rd_data_i,

  output logic res_valid_o,
  input  logic res_ready_i,
  output logic [63:0] res_tag_o,
  output logic [1:0] res_child_o,
  output logic [META_W-1:0] res_meta_o,
  output logic [127:0] res_data_o,
  output logic [1:0] done_o, held_o,
  output logic busy_o, fault_o
);
  typedef struct packed {
    logic [3:0] row;
    logic [1:0] child;
    logic [63:0] tag;
    logic [META_W-1:0] meta;
  } child_t;
  typedef struct packed {
    logic [1:0] held;
    logic [31:0] txn;
    logic canceled;
    logic [15:0] rows;
`ifdef CN_CU_R5_EXEC
    logic [15:0] required_rows;
`endif
    logic [1:0] next_child;
    logic [3:0] parent_row;
    logic [63:0] parent_tag;
    logic [15:0][4:0] fetched;
    logic stalled;
    logic [3:0] stalled_row;
  } stream_t;
  stream_t q;
  child_t ticket, head;
  logic push, pop, space, empty;
  logic [2:0] count;

  // Rows may arrive in any permutation. Each VTMV parent supplies its four
  // ordered children exactly once, even across FIFO stalls and partial pops.
  wire active = |q.held;
  wire canceling = q.canceled || |(cancel_i & q.held);
  wire selected = rst_ni && !flush_i && !canceling && !cancel_i[req_bank_i] &&
                  (!active || q.held[req_bank_i]);
`ifdef CN_CU_R5_EXEC
  wire [15:0] offered_mask = 16'((17'd1 << req_rows_i) - 17'd1);
  wire [15:0] required_rows = q.required_rows;
`else
  wire [15:0] required_rows = '1;
`endif
  wire malformed = (active && req_txn_i != q.txn) || q.rows[req_row_i] ||
`ifdef CN_CU_R5_EXEC
                   req_rows_i > 16 || !offered_mask[req_row_i] || (active && required_rows != offered_mask) ||
`endif
                   req_child_i != q.next_child || (q.next_child != 0 &&
                   (req_row_i != q.parent_row || req_tag_i != q.parent_tag));
  assign fault_o = req_valid_i && selected && malformed;
  assign req_ready_o = selected && !malformed && space;
  assign push = req_valid_i && req_ready_o;
  assign ticket = '{row:req_row_i, child:req_child_i, tag:req_tag_i, meta:req_meta_i};
  multi_fifo #(
    .T(child_t), .M(1), .N(1), .DEPTH(4), .ASYNC_RSTN(1'b1)
  ) u_children (
    .clk(clk_i), .rst_n(rst_ni), .clear(flush_i),
    .push(push), .pushRdy(space), .datain(ticket), .pop(pop), .dataout(head),
    .empty(empty), .entry_count(count), .full(), .almost_full(), .almost_empty(),
    .fifo_data(), .wptr(), .rptr()
  );

  // fetched[r] counts the contiguous prefix already transferred (0..16).
  // Only the FIFO head may fetch above column 7: by then both low children
  // have left, so each high word can reuse its corresponding low word slot.
  wire missing = !empty && q.fetched[head.row] <= {1'b0, head.child, 2'b11};
  logic prefetch;
  logic [3:0] prefetch_row;
  always_comb begin
    prefetch = 1'b0;
    prefetch_row = '0;
    for (int r = 15; r >= 0; r--) begin
      if (required_rows[r] && q.fetched[r] < 5'd8) begin
        prefetch = 1'b1;
        prefetch_row = r[3:0];
      end
    end
  end
  assign rd_bank_o = q.held[1];
  assign rd_txn_o = q.txn;
  assign rd_valid_o = active && !flush_i && (q.stalled || missing || (prefetch && !canceling));
  assign rd_row_o = q.stalled ? q.stalled_row : (missing ? head.row : prefetch_row);
  assign rd_col_o = q.fetched[rd_row_o][3:0];
  wire rd_fire = rd_valid_o && rd_ready_i;
  wire rd_stall = rd_valid_o && !rd_ready_i;

  // Two 128-bit children per slot. Never clear or copy payload on turnover:
  // a fresh fetched count makes all stale words inaccessible.
  logic [3:0][31:0] slots [0:31];
  always_ff @(posedge clk_i) begin
    if (rd_fire) slots[{rd_row_o, rd_col_o[2]}][rd_col_o[1:0]] <= rd_data_i;
  end
  assign res_valid_o = !flush_i && !empty && !missing;
  assign res_tag_o = head.tag;
  assign res_child_o = head.child;
  assign res_meta_o = head.meta;
  assign res_data_o = res_valid_o ? slots[{head.row, head.child[0]}] : '0;
  assign pop = res_valid_o && res_ready_i;

  // Cancel fences new children and speculative reads, but must still return
  // every accepted ROB obligation and settle a previously held MT request.
  wire last_pop = pop && count == 3'd1;
  wire complete = last_pop && q.rows == required_rows && !canceling;
  wire canceled = canceling && (empty || last_pop) && !rd_stall;
  assign done_o = complete ? q.held : '0;
  assign held_o = q.held;
  assign busy_o = !empty || rd_valid_o;

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) q <= '0;
    else if (flush_i || complete || canceled) q <= '0;
    else begin
      if (push) begin
        if (!active) begin
          q.held <= 2'b01 << req_bank_i;
          q.txn <= req_txn_i;
`ifdef CN_CU_R5_EXEC
          q.required_rows <= offered_mask;
`endif
        end
        if (req_child_i == 0) begin
          q.parent_row <= req_row_i;
          q.parent_tag <= req_tag_i;
        end
        if (req_child_i == 3) q.rows[req_row_i] <= 1'b1;
        q.next_child <= req_child_i + 2'd1;
      end
      q.canceled <= canceling;
      q.stalled <= rd_stall;
      if (rd_stall) q.stalled_row <= rd_row_o;
      if (rd_fire) q.fetched[rd_row_o] <= q.fetched[rd_row_o] + 5'd1;
    end
  end
endmodule
