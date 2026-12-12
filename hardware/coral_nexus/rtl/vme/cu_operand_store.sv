// One physical VME: two groups of (A, B) x 32 K rows x 32 B. The grant
// fixes the logical slot at this instance. A block ordinal is single-use
// within that grant, even when a group is recycled before phase handoff.
`timescale 1ns/1ps
module cu_operand_store (
  input  logic clk, rst_n, flush_i,
  input  logic [1:0] cancel_i, stream_i,
  input  logic [1:0][15:0] generation_i,
  input  logic [1:0][63:0] phase_i,

  input  logic fill_valid_i,
  output logic fill_ready_o,
  input  logic fill_ctx_i,
  input  logic [15:0] fill_gen_i,
  input  logic [63:0] fill_phase_i,
  input  logic [31:0] fill_txn_i, fill_seq_i,
  input  logic [5:0] fill_block_i,
  input  logic fill_group_i, fill_side_i,
  input  logic [4:0] fill_row_i,
  input  logic [255:0] fill_data_i,

  input  logic mac_ctx_i, mac_group_i,
  input  logic [15:0] mac_gen_i,
  input  logic [63:0] mac_phase_i, mac_tag_i,
  input  logic [5:0] mac_block_i,
  input  logic [31:0] mac_txn_i,
  output logic mac_ready_o,
  output logic [511:0] a_o, b_o,
  output logic [3:0] step_o,
  input  logic consume_i, commit_valid_i,
  input  logic [63:0] commit_tag_i,
  output logic busy_o
);
  function automatic logic current(input logic c, input logic [15:0] gen,
                                   input logic [63:0] phase);
    return rst_n && !flush_i && !cancel_i[c] && stream_i[c] &&
           generation_i[c] == gen && phase != 0 && phase_i[c] == phase;
  endfunction

  logic [1:0] live_q, ctx_q, last_pending_q;
  logic [1:0][15:0] gen_q;
  logic [1:0][63:0] phase_q, last_tag_q;
  logic [1:0][5:0] block_q;
  logic [1:0][1:0][31:0] rows_q, txn_q;
  logic [1:0][31:0] chain_q;
  logic [1:0][3:0] step_q;
  logic [1:0] owner_ok, ready, release_fire;
  logic [1:0][511:0] a, b;

  // One backpressured W4 return slot. Acceptance frees the source reader,
  // not the destination group. Only a real array write advances the word.
  logic stage_valid_q, l_ctx, l_group, l_side;
  logic [15:0] l_gen;
  logic [63:0] l_phase;
  logic [31:0] l_txn, l_seq;
  logic [5:0] l_block;
  logic [4:0] l_row;
  logic [2:0] l_word;
  logic [7:0][31:0] stage_data_q;
  wire [31:0] l_data = stage_data_q[l_word];
  wire fill_fire = fill_valid_i && fill_ready_o;
  wire consume_fire = consume_i && mac_ready_o;
  wire stage_live = stage_valid_q && current(l_ctx, l_gen, l_phase);
  wire write_fire = stage_live;
  wire l_fire = write_fire;
  assign busy_o = stage_valid_q || |live_q;

  always_ff @(posedge clk) begin
    if (fill_fire) begin
      l_ctx <= fill_ctx_i;
      l_gen <= fill_gen_i;
      l_phase <= fill_phase_i;
      l_txn <= fill_txn_i;
      l_seq <= fill_seq_i;
      l_block <= fill_block_i;
      l_group <= fill_group_i;
      l_side <= fill_side_i;
      l_row <= fill_row_i;
      stage_data_q <= fill_data_i;
    end
  end
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      stage_valid_q <= 1'b0;
      l_word <= '0;
    end else if (fill_fire) begin
      stage_valid_q <= 1'b1;
      l_word <= '0;
    end else if (!stage_live || (write_fire && &l_word)) begin
      stage_valid_q <= 1'b0;
    end else if (write_fire) l_word <= l_word + 1'b1;
  end

  // Keep the first-write record beyond VMERT. A delayed copy cannot
  // reopen a completed block on either group. Cancellation fences the
  // entire old grant, including a staged line with no array writes yet.
  logic [1:0][63:0] seen;
  for (genvar c = 0; c < 2; c++) begin : g_history
    logic [15:0] generation_q;
    logic [63:0] grant_q, seen_q;
    assign seen[c] = generation_q == generation_i[c] && grant_q == phase_i[c] ? seen_q : '0;
    wire start_block = write_fire && l_ctx == c[0] && !live_q[l_group];
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        generation_q <= '0;
        grant_q <= '0;
        seen_q <= '0;
      end else if (flush_i || cancel_i[c] || start_block) begin
        generation_q <= generation_i[c];
        grant_q <= phase_i[c];
        seen_q <= flush_i || cancel_i[c] ? '1 : seen[c] | (64'b1 << l_block);
      end
    end
  end

  // One immutable MOVE binding per side. The only partially written row
  // is in the return slot, so no per-word bitmap or read bypass is needed.
  wire allocated = live_q[fill_group_i];
  wire append_row = block_q[fill_group_i] == fill_block_i &&
      !rows_q[fill_group_i][fill_side_i][fill_row_i] &&
      (!(|rows_q[fill_group_i][fill_side_i]) || txn_q[fill_group_i][fill_side_i] == fill_txn_i) &&
      (!(|rows_q[fill_group_i][!fill_side_i]) || txn_q[fill_group_i][!fill_side_i] != fill_txn_i);
  assign fill_ready_o = !stage_valid_q && current(fill_ctx_i, fill_gen_i, fill_phase_i) &&
      (&owner_ok) && (allocated ? append_row : !seen[fill_ctx_i][fill_block_i]);

  assign mac_ready_o = ready[mac_group_i];
  assign a_o = a[mac_group_i];
  assign b_o = b[mac_group_i];
  assign step_o = step_q[mac_group_i];
  for (genvar g = 0; g < 2; g++) begin : g_group
    localparam bit G = g[0];
    assign owner_ok[g] = !live_q[g] || (ctx_q[g] == fill_ctx_i && gen_q[g] == fill_gen_i &&
                                         phase_q[g] == fill_phase_i);
    wire kill = !current(ctx_q[g], gen_q[g], phase_q[g]);
    wire same_chain = ctx_q[g] == mac_ctx_i && gen_q[g] == mac_gen_i &&
        phase_q[g] == mac_phase_i && block_q[g] == mac_block_i &&
        (step_q[g] == 0 || chain_q[g] == mac_txn_i);
    wire [4:0] even_row = {step_q[g], 1'b0};
    wire [4:0] odd_row = {step_q[g], 1'b1};
    cu_operand_gate u_gate (
      .live_i(live_q[g]),
      .match_i(same_chain && (step_q[g] == 0 || last_tag_q[g] != mac_tag_i)),
      .valid_a0_i(rows_q[g][0][even_row]), .valid_a1_i(rows_q[g][0][odd_row]),
      .valid_b0_i(rows_q[g][1][even_row]), .valid_b1_i(rows_q[g][1][odd_row]),
      .last_pending_i(last_pending_q[g]), .kill_i(kill),
      .commit_match_i(commit_valid_i && !kill && commit_tag_i == last_tag_q[g]),
      .ready_o(ready[g]), .release_o(release_fire[g])
    );

    // Each step delivers two contiguous rows per side, low K first. A
    // simultaneous fill can only touch a row outside this ready pair.
    logic [7:0][31:0] data [0:1][0:31];
    always_ff @(posedge clk) begin
      if (write_fire && l_group == G) data[l_side][l_row][l_word] <= l_data;
    end
    wire readable = ready[g] || (last_pending_q[g] && !kill && same_chain);
    assign a[g] = readable ? {data[0][odd_row], data[0][even_row]} : '0;
    assign b[g] = readable ? {data[1][odd_row], data[1][even_row]} : '0;

    // K advances only on the final Zvt RS consumption. The matched VMERT
    // of step 15, not that consumption, permits subsequent group reuse.
    // Cancel isolates the source here; accepted PE returns stay with Zvt.
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n || (live_q[g] && kill) || release_fire[g]) begin
        live_q[g] <= 1'b0;
        ctx_q[g] <= 1'b0;
        gen_q[g] <= '0;
        phase_q[g] <= '0;
        block_q[g] <= '0;
        rows_q[g] <= '0;
        txn_q[g] <= '0;
        step_q[g] <= '0;
        chain_q[g] <= '0;
        last_tag_q[g] <= '0;
        last_pending_q[g] <= 1'b0;
      end else begin
        if (write_fire && l_group == G && l_word == 0) begin
          if (!live_q[g]) begin
            live_q[g] <= 1'b1;
            ctx_q[g] <= l_ctx;
            gen_q[g] <= l_gen;
            phase_q[g] <= l_phase;
            block_q[g] <= l_block;
          end
          if (!(|rows_q[g][l_side])) txn_q[g][l_side] <= l_txn;
        end
        if (write_fire && l_group == G && &l_word) rows_q[g][l_side][l_row] <= 1'b1;
        if (consume_fire && mac_group_i == G) begin
          if (step_q[g] == 0) chain_q[g] <= mac_txn_i;
          last_tag_q[g] <= mac_tag_i;
          if (&step_q[g]) last_pending_q[g] <= 1'b1;
          else step_q[g] <= step_q[g] + 1'b1;
        end
      end
    end
  end
endmodule
