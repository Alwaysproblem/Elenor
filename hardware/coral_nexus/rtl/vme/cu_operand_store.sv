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

`ifdef CN_CU_R5_EXEC
`include "cu_r5_slice.svh"
module cu_r5_operand_store import cu_r5_slice_pkg::*; #(
  parameter int INSTANCE = 0,
  parameter bit CHECK_TXN = 1
) (
  input  logic clk, rst_n, flush_i,
  input  logic [1:0][15:0] generation_i,
  input  supply_t supply_i,
  input  logic rs_mac_i,
  input  logic [63:0] rs_tag_i,
  input  logic [2:0] rs_tk_i,
  input  logic [31:0] rs_txn_i,
  input  logic consume_i, commit_valid_i,
  input  logic [63:0] commit_tag_i,
  output logic fill_ready_o, busy_o, fault_o, mac_ready_o, preload_o,
  output logic [511:0] a_o, b_o
);
  localparam logic [3:0] MY_ROUTE = 4'(4'd1 << INSTANCE);
  localparam int SB_DEPTH = MAC_RECEIPTS;
  localparam int CHAINS = 10;

  function automatic logic current(input logic c, input logic [15:0] gen,
                                   input logic [63:0] phase);
    return rst_n && !flush_i && !supply_i.cancel[c] && supply_i.stream[c] &&
           generation_i[c] == gen && phase != 64'd0 && supply_i.phase[c] == phase;
  endfunction

  function automatic logic same_frag_id(input fragment_t x, input fragment_t y);
    return x.phase == y.phase && x.incarnation == y.incarnation &&
           x.slice_index == y.slice_index && x.block_id == y.block_id;
  endfunction

  // Group state and probe aliases mirroring legacy cu_operand_store.
  logic [1:0] live_q, ctx_q, slot_q, last_pending_q, final_seen_q, chain_bound_q;
  logic [1:0][15:0] gen_q;
  logic [1:0][63:0] phase_q, incarnation_q, last_tag_q;
  logic [1:0][31:0] slice_q, chain_q, group_gen_q;
  logic [1:0][5:0] block_q, rows_limit_q, cursor_q;
  logic [1:0][4:0] step_q;
  logic [1:0][1:0][31:0] rows_q, txn_q;
  logic [1:0] owner_ok, ready, release_fire, kill;
  logic [1:0][511:0] a, b;

  // Mandatory fill_*_i probe intermediates from supply_i.fill.
  wire fill_ctx_i = supply_i.fill.ctx;
  wire [15:0] fill_gen_i = supply_i.fill.gen;
  wire [63:0] fill_phase_i = supply_i.fill.fragment.phase;
  wire [5:0] fill_block_i = supply_i.fill.fragment.block_id;
  wire fill_group_i = supply_i.fill.fragment.slice_index[0];
  wire [31:0] fill_txn_i = supply_i.fill.txn;
  wire fill_side_i = supply_i.fill.side;
  wire [4:0] fill_row_i = supply_i.fill.row_index;
  wire [31:0] fill_seq_i = supply_i.fill.seq;
  wire [255:0] fill_data_i = supply_i.fill.data;
  wire [5:0] fill_bytes_m1 = supply_i.fill.bytes - 6'd1;
  wire [2:0] fill_last_word = fill_bytes_m1[4:2];

  // Bounded per-(ctx, block_id) watermark history for current (gen, phase).
  typedef struct packed {
    logic valid;
    logic [63:0] incarnation;
    logic [1:0] closed_valid;
    logic [1:0][31:0] closed_slice;
  } chain_hist_t;
  logic [1:0][15:0] hist_gen_q;
  logic [1:0][63:0] hist_phase_q;
  logic [1:0] hist_fenced_q;
  chain_hist_t hist_chain_q [0:1][0:CHAINS-1];
  logic [1:0] hist_match, hist_fenced;
  for (genvar c = 0; c < 2; c++) begin : g_hist_match
    assign hist_match[c] = (hist_gen_q[c] == generation_i[c]) &&
                           (hist_phase_q[c] == supply_i.phase[c]);
    assign hist_fenced[c] = hist_match[c] && hist_fenced_q[c];
  end

  // Finite 32-entry tag scoreboard for authenticated E2 MAC settlements.
  typedef struct packed {
    logic valid;
    logic preload;
    logic consumed;
    logic group_id;
    logic [31:0] group_gen;
    logic [63:0] tag;
    fragment_t fragment;
    logic [31:0] txn;
    logic [4:0] row_index;
    logic tk2;
  } sb_entry_t;
  sb_entry_t sb_q [0:SB_DEPTH-1];
  logic [SB_DEPTH-1:0] sb_live, sb_kill;
  for (genvar s = 0; s < SB_DEPTH; s++) begin : g_sb_live
    wire sc = sb_q[s].tag[0];
    wire [15:0] sgen = sb_q[s].tag[60:45];
    wire owner_alive = rst_n && !flush_i && !supply_i.cancel[sc] &&
                       supply_i.stream[sc] && generation_i[sc] == sgen &&
                       (!sb_q[s].preload || (sb_q[s].fragment.phase != 64'd0 &&
                                             supply_i.phase[sc] == sb_q[s].fragment.phase));
    assign sb_live[s] = sb_q[s].valid && owner_alive;
    assign sb_kill[s] = sb_q[s].valid && !owner_alive;
  end

  // One backpressured W4 return staging slot. Partial rows write only live
  // words 0..l_last_word; upper bytes/words are zero-padded in storage.
  logic stage_valid_q, l_ctx, l_group, l_side;
  logic [15:0] l_gen;
  fragment_t l_frag_q;
  logic [31:0] l_txn, l_seq;
  logic [4:0] l_row;
  logic [5:0] l_row_bytes;
  logic [2:0] l_word, l_last_word;
  logic [7:0][31:0] stage_data_q;
  wire [63:0] l_phase = l_frag_q.phase;
  wire [63:0] l_incarnation = l_frag_q.incarnation;
  wire [31:0] l_slice = l_frag_q.slice_index;
  wire [5:0] l_block = l_frag_q.block_id;
  wire [31:0] l_data = stage_data_q[l_word];
  wire stage_live = stage_valid_q && current(l_ctx, l_gen, l_phase) && !hist_fenced[l_ctx];
  wire write_fire = stage_live;
  wire l_fire = write_fire;
  wire l_done = write_fire && (l_word == l_last_word);
  wire [5:0] l_word_offset = {1'b0, l_word, 2'b00};
  wire [5:0] l_rem_bytes = (l_row_bytes > l_word_offset) ? (l_row_bytes - l_word_offset) : 6'd0;
  wire [2:0] l_bytes = write_fire ? ((l_rem_bytes >= 6'd4) ? 3'd4 : l_rem_bytes[2:0]) : 3'd0;

  // Fill qualification, validation, replay check, and backpressure.
  wire fill_sel = supply_i.fill.route == MY_ROUTE;
  wire fill_route_bad = supply_i.fill.route[INSTANCE] && !$onehot(supply_i.fill.route);
  wire fill_cancel_or_flush = flush_i || supply_i.cancel[fill_ctx_i];
  wire fill_owner_ok = current(fill_ctx_i, fill_gen_i, fill_phase_i);
  wire fill_struct_ok = (supply_i.fill.fragment.incarnation != 64'd0) &&
                        (fill_block_i < 6'd10) &&
                        (supply_i.fill.fragment.rows >= 6'd1) &&
                        (supply_i.fill.fragment.rows <= 6'd32) &&
                        ({1'b0, fill_row_i} < supply_i.fill.fragment.rows) &&
                        (supply_i.fill.bytes >= 6'd1) &&
                        (supply_i.fill.bytes <= 6'd32);
  wire [3:0] fill_bidx = fill_block_i < 6'd10 ? fill_block_i[3:0] : 4'd0;
  wire chain_hist_t fill_ch = hist_match[fill_ctx_i] ? hist_chain_q[fill_ctx_i][fill_bidx] : '0;
  wire fill_old_inc = fill_ch.valid && (supply_i.fill.fragment.incarnation < fill_ch.incarnation);
  wire fill_same_inc_closed = fill_ch.valid &&
                              (supply_i.fill.fragment.incarnation == fill_ch.incarnation) &&
                              fill_ch.closed_valid[fill_group_i] &&
                              (supply_i.fill.fragment.slice_index <= fill_ch.closed_slice[fill_group_i]);

  wire g_live = live_q[fill_group_i] && !kill[fill_group_i];
  wire g_same_owner = g_live && ctx_q[fill_group_i] == fill_ctx_i &&
                      gen_q[fill_group_i] == fill_gen_i &&
                      phase_q[fill_group_i] == fill_phase_i;
  wire g_same_slice = g_same_owner &&
                      incarnation_q[fill_group_i] == supply_i.fill.fragment.incarnation &&
                      block_q[fill_group_i] == fill_block_i &&
                      slice_q[fill_group_i] == supply_i.fill.fragment.slice_index;
  wire g_meta_bad = g_same_slice &&
                    (slot_q[fill_group_i] != supply_i.fill.fragment.slot ||
                     rows_limit_q[fill_group_i] != supply_i.fill.fragment.rows);
  wire g_dup_row = g_same_slice && rows_q[fill_group_i][fill_side_i][fill_row_i];
  wire g_older_slice = g_same_owner &&
                       incarnation_q[fill_group_i] == supply_i.fill.fragment.incarnation &&
                       block_q[fill_group_i] == fill_block_i &&
                       supply_i.fill.fragment.slice_index < slice_q[fill_group_i];
  wire g_older_inc = g_same_owner && block_q[fill_group_i] == fill_block_i &&
                     supply_i.fill.fragment.incarnation < incarnation_q[fill_group_i];
  wire stage_dup_row = stage_live && l_ctx == fill_ctx_i && l_gen == fill_gen_i &&
                       same_frag_id(l_frag_q, supply_i.fill.fragment) &&
                       l_side == fill_side_i && l_row == fill_row_i;
  wire stage_meta_bad = stage_live && l_ctx == fill_ctx_i && l_gen == fill_gen_i &&
                        same_frag_id(l_frag_q, supply_i.fill.fragment) &&
                        (l_frag_q.slot != supply_i.fill.fragment.slot ||
                         l_frag_q.rows != supply_i.fill.fragment.rows);
  wire peer_inc_busy = live_q[!fill_group_i] && !kill[!fill_group_i] &&
                       ctx_q[!fill_group_i] == fill_ctx_i &&
                       gen_q[!fill_group_i] == fill_gen_i &&
                       phase_q[!fill_group_i] == fill_phase_i &&
                       block_q[!fill_group_i] == fill_block_i &&
                       incarnation_q[!fill_group_i] != supply_i.fill.fragment.incarnation;
  wire fill_replay = hist_fenced[fill_ctx_i] || fill_old_inc || fill_same_inc_closed ||
                     g_older_slice || g_older_inc;
  wire fill_bad = fill_route_bad ||
                  (fill_sel && !fill_cancel_or_flush &&
                   (!fill_owner_ok || !fill_struct_ok || fill_replay ||
                    g_meta_bad || g_dup_row || stage_dup_row || stage_meta_bad));
  assign fill_ready_o = fill_sel && !fill_bad && !stage_valid_q && fill_owner_ok &&
                        (&owner_ok) && (g_live ? g_same_slice : !peer_inc_busy);
  wire fill_fire = fill_sel && fill_ready_o;

  logic [SB_DEPTH-1:0] commit_hit_vec;
  logic [4:0] commit_idx;
  logic commit_hit, commit_valid_fire, commit_fault;
  // Validate and allocate up to 4 settled supply_i.mac lanes into sb_q.
  logic [3:0] mac_sel, mac_route_bad, mac_valid_insert, mac_lane_fault;
  logic [3:0][4:0] mac_alloc_idx;
  always_comb begin
    logic [SB_DEPTH-1:0] free_mask;
    free_mask = ~sb_live | (commit_valid_fire ? commit_hit_vec : '0);
    mac_sel = '0;
    mac_route_bad = '0;
    mac_valid_insert = '0;
    mac_lane_fault = '0;
    mac_alloc_idx = '0;
    for (int l = 0; l < 4; l++) begin
      mac_t m;
      logic mc, mg, m_cancel, m_tag_ok, m_frag_ok, m_live_replay, m_replay, m_dup, found_slot;
      logic [15:0] mgen;
      logic [3:0] mbidx;
      logic [5:0] m_end;
      chain_hist_t mch;
      m = supply_i.mac[l];
      mac_sel[l] = (m.route == MY_ROUTE);
      mac_route_bad[l] = m.route[INSTANCE] && !$onehot(m.route);
      mc = m.tag[0];
      mgen = m.tag[60:45];
      m_cancel = flush_i || supply_i.cancel[mc];
      m_tag_ok = (m.tag[63:61] == 3'b000) && (mgen == generation_i[mc]) && supply_i.stream[mc];
      m_end = {1'b0, m.row_index} + (m.tk2 ? 6'd2 : 6'd1);
      m_frag_ok = !m.preload ||
                  (m.fragment.phase != 64'd0 &&
                   m.fragment.phase == supply_i.phase[mc] &&
                   m.fragment.incarnation != 64'd0 &&
                   m.fragment.block_id < 6'd10 &&
                   m.fragment.rows >= 6'd1 && m.fragment.rows <= 6'd32 &&
                   m_end <= m.fragment.rows);
      mbidx = (m.fragment.block_id < 6'd10) ? m.fragment.block_id[3:0] : 4'd0;
      mg = m.fragment.slice_index[0];
      mch = hist_match[mc] ? hist_chain_q[mc][mbidx] : '0;
      m_live_replay = m.preload && live_q[mg] && !kill[mg] &&
                      ctx_q[mg] == mc && gen_q[mg] == mgen &&
                      phase_q[mg] == m.fragment.phase && block_q[mg] == m.fragment.block_id &&
                      ((m.fragment.incarnation < incarnation_q[mg]) ||
                       (m.fragment.incarnation == incarnation_q[mg] &&
                        (m.fragment.slice_index < slice_q[mg] ||
                         (m.fragment.slice_index == slice_q[mg] && last_pending_q[mg]))));
      m_replay = hist_fenced[mc] || m_live_replay ||
                 (m.preload && mch.valid &&
                  ((m.fragment.incarnation < mch.incarnation) ||
                   (m.fragment.incarnation == mch.incarnation &&
                    mch.closed_valid[mg] &&
                    m.fragment.slice_index <= mch.closed_slice[mg])));
      m_dup = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_live[s] && sb_q[s].tag == m.tag) m_dup = 1'b1;
      end
      for (int p = 0; p < l; p++) begin
        if (mac_sel[p] && supply_i.mac[p].tag == m.tag) m_dup = 1'b1;
      end
      found_slot = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (!found_slot && free_mask[s]) begin
          found_slot = 1'b1;
          mac_alloc_idx[l] = s[4:0];
        end
      end
      if (mac_route_bad[l]) begin
        mac_lane_fault[l] = 1'b1;
      end else if (mac_sel[l] && !m_cancel) begin
        if (!m_tag_ok || !m_frag_ok || m_replay || m_dup || !found_slot) begin
          mac_lane_fault[l] = 1'b1;
        end else begin
          mac_valid_insert[l] = 1'b1;
          free_mask[mac_alloc_idx[l]] = 1'b0;
        end
      end
    end
  end

  // Match commit_tag_i against live scoreboard entries.
  always_comb begin
    commit_hit_vec = '0;
    commit_idx = '0;
    commit_hit = 1'b0;
    for (int s = 0; s < SB_DEPTH; s++) begin
      if (commit_valid_i && sb_live[s] && sb_q[s].tag == commit_tag_i) begin
        commit_hit_vec[s] = 1'b1;
        commit_idx = s[4:0];
        commit_hit = 1'b1;
      end
    end
    commit_valid_fire = commit_hit && sb_q[commit_idx].consumed;
    commit_fault = commit_hit && !sb_q[commit_idx].consumed;
  end

  // Lookup RS head tag in the scoreboard (only when supply_i.stream[rs_ctx]).
  wire rs_ctx = rs_tag_i[0];
  wire [15:0] rs_gen = rs_tag_i[60:45];
  wire rs_tag_ext_ok = (rs_tag_i[63:61] == 3'b000);
  wire rs_gen_ok = (rs_gen == generation_i[rs_ctx]);
  wire rs_stream = supply_i.stream[rs_ctx];
  wire rs_active_owner = rst_n && !flush_i && !supply_i.cancel[rs_ctx];
  logic [SB_DEPTH-1:0] rs_hit_vec;
  logic [4:0] rs_idx;
  logic rs_hit;
  sb_entry_t rs_rec;
  always_comb begin
    rs_hit_vec = '0;
    rs_idx = '0;
    rs_hit = 1'b0;
    for (int s = 0; s < SB_DEPTH; s++) begin
      if (rs_mac_i && rs_stream && sb_live[s] && sb_q[s].tag == rs_tag_i) begin
        rs_hit_vec[s] = 1'b1;
        rs_idx = s[4:0];
        rs_hit = 1'b1;
      end
    end
    rs_rec = rs_hit ? sb_q[rs_idx] : '0;
  end

  wire rs_tk_ok = rs_rec.tk2 ? (rs_tk_i == 3'd2) : (rs_tk_i == 3'd1);
  wire rs_txn_ok = !CHECK_TXN || (rs_txn_i == rs_rec.txn);
  wire rs_hit_preload = rs_hit && rs_rec.preload;
  wire rs_head_auth = rs_mac_i && rs_active_owner && rs_stream && rs_hit &&
                      !rs_rec.consumed && rs_tag_ext_ok && rs_gen_ok && rs_tk_ok && rs_txn_ok;
  wire rs_head_vrf = rs_head_auth && !rs_rec.preload;
  wire rs_head_preload = rs_head_auth && rs_rec.preload &&
                         current(rs_ctx, rs_gen, rs_rec.fragment.phase) && !hist_fenced[rs_ctx];
  wire rs_group = rs_rec.fragment.slice_index[0];

  // Mandatory mac_*_i and step_o probe aliases (step_o is diagnostic only).
  wire mac_ctx_i = rs_ctx;
  wire [15:0] mac_gen_i = rs_gen;
  wire [63:0] mac_phase_i = rs_hit_preload ? rs_rec.fragment.phase : 64'd0;
  wire [63:0] mac_incarnation = rs_hit_preload ? rs_rec.fragment.incarnation : 64'd0;
  wire [31:0] mac_slice = rs_hit_preload ? rs_rec.fragment.slice_index : 32'd0;
  wire [5:0] mac_block_i = rs_hit_preload ? rs_rec.fragment.block_id : 6'd0;
  wire mac_group_i = rs_hit_preload ? rs_group : 1'b0;
  wire [63:0] mac_tag_i = rs_tag_i;
  wire [31:0] mac_txn_i = rs_hit_preload ? rs_rec.txn : rs_txn_i;
  wire [4:0] mac_row = rs_hit_preload ? rs_rec.row_index : 5'd0;
  wire mac_tk2 = rs_hit_preload ? rs_rec.tk2 : 1'b0;
  wire [4:0] step_o = rs_hit_preload ? step_q[rs_group] : 5'd0;

  logic [1:0] group_rs_fault;
  wire [4:0] rs_row0 = rs_rec.row_index;
  wire [4:0] rs_row1 = rs_rec.row_index + 5'd1;

  // RS head outputs and consumption fires.
  wire rs_untracked = rs_mac_i && rs_active_owner && !rs_stream;
  assign preload_o = rs_head_preload;
  assign mac_ready_o = rs_untracked || rs_head_vrf || (rs_head_preload && ready[rs_group]);
  assign a_o = a[mac_group_i];
  assign b_o = b[mac_group_i];
  wire tracked_consume = consume_i && rs_mac_i && mac_ready_o && rs_stream;
  wire consume_fire = tracked_consume && preload_o;

  // Two physical operand groups per VME instance, alternating by slice_index[0].
  for (genvar g = 0; g < 2; g++) begin : g_group
    localparam bit G = g[0];
    assign kill[g] = !current(ctx_q[g], gen_q[g], phase_q[g]) || hist_fenced[ctx_q[g]];
    assign owner_ok[g] = !live_q[g] || kill[g] ||
                         (ctx_q[g] == fill_ctx_i && gen_q[g] == fill_gen_i &&
                          phase_q[g] == fill_phase_i);

    wire same_slice_id = live_q[g] && !kill[g] && rs_hit_preload && (rs_group == G) &&
                         ctx_q[g] == rs_ctx && gen_q[g] == rs_gen &&
                         phase_q[g] == rs_rec.fragment.phase &&
                         incarnation_q[g] == rs_rec.fragment.incarnation &&
                         slice_q[g] == rs_rec.fragment.slice_index &&
                         block_q[g] == rs_rec.fragment.block_id;
    wire same_slice_meta = same_slice_id &&
                           slot_q[g] == rs_rec.fragment.slot &&
                           rows_limit_q[g] == rs_rec.fragment.rows;
    wire chain_ok = !chain_bound_q[g] || (chain_q[g] == rs_rec.txn);
    wire cursor_ok = ({1'b0, rs_rec.row_index} == cursor_q[g]);
    wire match_g = rs_head_preload && same_slice_meta && chain_ok && cursor_ok;

    assign group_rs_fault[g] = rs_head_preload && same_slice_id &&
                               (!same_slice_meta || !chain_ok || !cursor_ok || last_pending_q[g]);

    wire valid_a0 = rows_q[g][0][rs_row0];
    wire valid_b0 = rows_q[g][1][rs_row0];
    wire valid_a1 = rs_rec.tk2 ? rows_q[g][0][rs_row1] : 1'b1;
    wire valid_b1 = rs_rec.tk2 ? rows_q[g][1][rs_row1] : 1'b1;

    cu_operand_gate u_gate (
      .live_i(live_q[g]),
      .match_i(match_g),
      .valid_a0_i(valid_a0), .valid_a1_i(valid_a1),
      .valid_b0_i(valid_b0), .valid_b1_i(valid_b1),
      .last_pending_i(last_pending_q[g]), .kill_i(kill[g]),
      .commit_match_i(1'b0),
      .ready_o(ready[g]), .release_o()
    );

    wire commit_is_group = commit_valid_fire && sb_q[commit_idx].preload &&
                           sb_q[commit_idx].group_id == G &&
                           sb_q[commit_idx].group_gen == group_gen_q[g];
    wire commit_is_last = commit_is_group && last_pending_q[g] &&
                          (commit_tag_i == last_tag_q[g]);
    wire final_seen_eff = final_seen_q[g] || commit_is_last;
    logic other_refs;
    always_comb begin
      other_refs = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_live[s] && sb_q[s].preload && sb_q[s].consumed &&
            sb_q[s].group_id == G && sb_q[s].group_gen == group_gen_q[g] &&
            !(commit_valid_fire && commit_hit_vec[s])) begin
          other_refs = 1'b1;
        end
      end
    end

    cu_r5_slice_release_gate u_release_gate (
      .live_i(live_q[g]),
      .kill_i(kill[g]),
      .last_pending_i(last_pending_q[g]),
      .final_seen_i(final_seen_eff),
      .other_refs_i(other_refs),
      .release_o(release_fire[g])
    );

    logic [7:0][31:0] data [0:1][0:31];
    logic [2:0] last_word [0:1][0:31];
    always_ff @(posedge clk) begin
      if (write_fire && l_group == G) begin
        data[l_side][l_row][l_word] <= l_data;
        if (l_done) last_word[l_side][l_row] <= l_word;
      end
    end
    // One actual word write per L event. Stale words above the active
    // width are excluded at readout, not silently written on word zero.
    function automatic logic [255:0] read_row(input logic side, input logic [4:0] row);
      for (int w=0;w<8;w++)
        read_row[w*32+:32] = w<=int'(last_word[side][row]) ? data[side][row][w] : '0;
    endfunction

    wire readable = ready[g] ||
                    (live_q[g] && !kill[g] && rs_mac_i && rs_hit_preload && rs_rec.consumed &&
                     same_slice_meta && rs_rec.group_id == G &&
                     rs_rec.group_gen == group_gen_q[g]);
    assign a[g] = readable ? {(rs_rec.tk2 ? read_row(0,rs_row1) : 256'd0), read_row(0,rs_row0)} : 512'd0;
    assign b[g] = readable ? {(rs_rec.tk2 ? read_row(1,rs_row1) : 256'd0), read_row(1,rs_row0)} : 512'd0;

    wire [5:0] next_cursor = cursor_q[g] + (rs_rec.tk2 ? 6'd2 : 6'd1);
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        live_q[g] <= 1'b0;
        ctx_q[g] <= 1'b0;
        slot_q[g] <= 1'b0;
        gen_q[g] <= '0;
        phase_q[g] <= '0;
        incarnation_q[g] <= '0;
        slice_q[g] <= '0;
        block_q[g] <= '0;
        rows_limit_q[g] <= '0;
        cursor_q[g] <= '0;
        step_q[g] <= '0;
        rows_q[g] <= '0;
        txn_q[g] <= '0;
        chain_q[g] <= '0;
        chain_bound_q[g] <= 1'b0;
        last_tag_q[g] <= '0;
        last_pending_q[g] <= 1'b0;
        final_seen_q[g] <= 1'b0;
        group_gen_q[g] <= '0;
      end else if ((live_q[g] && kill[g]) || release_fire[g]) begin
        live_q[g] <= 1'b0;
        ctx_q[g] <= 1'b0;
        slot_q[g] <= 1'b0;
        gen_q[g] <= '0;
        phase_q[g] <= '0;
        incarnation_q[g] <= '0;
        slice_q[g] <= '0;
        block_q[g] <= '0;
        rows_limit_q[g] <= '0;
        cursor_q[g] <= '0;
        step_q[g] <= '0;
        rows_q[g] <= '0;
        txn_q[g] <= '0;
        chain_q[g] <= '0;
        chain_bound_q[g] <= 1'b0;
        last_tag_q[g] <= '0;
        last_pending_q[g] <= 1'b0;
        final_seen_q[g] <= 1'b0;
      end else begin
        if (write_fire && l_group == G && l_word == 3'd0) begin
          if (!live_q[g]) begin
            live_q[g] <= 1'b1;
            ctx_q[g] <= l_ctx;
            slot_q[g] <= l_frag_q.slot;
            gen_q[g] <= l_gen;
            phase_q[g] <= l_frag_q.phase;
            incarnation_q[g] <= l_frag_q.incarnation;
            slice_q[g] <= l_frag_q.slice_index;
            block_q[g] <= l_frag_q.block_id;
            rows_limit_q[g] <= l_frag_q.rows;
            cursor_q[g] <= '0;
            chain_bound_q[g] <= 1'b0;
            last_pending_q[g] <= 1'b0;
            final_seen_q[g] <= 1'b0;
            group_gen_q[g] <= group_gen_q[g] + 32'd1;
          end
          txn_q[g][l_side] <= l_txn;
        end
        if (l_done && l_group == G) begin
          rows_q[g][l_side][l_row] <= 1'b1;
        end
        if (consume_fire && mac_group_i == G) begin
          if (!chain_bound_q[g]) begin
            chain_q[g] <= rs_rec.txn;
            chain_bound_q[g] <= 1'b1;
          end
          last_tag_q[g] <= rs_tag_i;
          cursor_q[g] <= next_cursor;
          step_q[g] <= step_q[g] + 5'd1;
          if (next_cursor == rows_limit_q[g]) last_pending_q[g] <= 1'b1;
        end
        if (commit_is_last) final_seen_q[g] <= 1'b1;
      end
    end
  end

  // Combinational fault output (no state mutation on rejected events).
  wire rs_attr_fault = rs_mac_i && rs_active_owner && rs_stream && rs_hit && !rs_rec.consumed &&
                       (!rs_tag_ext_ok || !rs_gen_ok || !rs_tk_ok || !rs_txn_ok);
  wire consume_fault = rst_n && !flush_i && !supply_i.cancel[rs_ctx] && consume_i &&
                       (!rs_mac_i || !mac_ready_o);
  assign fault_o = fill_bad || (|mac_lane_fault) || rs_attr_fault || (|group_rs_fault) ||
                   consume_fault || commit_fault;

  wire [1:0] group_busy = {live_q[1] && !kill[1], live_q[0] && !kill[0]};
  assign busy_o = stage_live || (|group_busy) || (|sb_live);

  // Staging slot payload and state registers.
  always_ff @(posedge clk) begin
    if (fill_fire) begin
      l_ctx <= fill_ctx_i;
      l_gen <= fill_gen_i;
      l_frag_q <= supply_i.fill.fragment;
      l_txn <= fill_txn_i;
      l_seq <= fill_seq_i;
      l_group <= fill_group_i;
      l_side <= fill_side_i;
      l_row <= fill_row_i;
      l_row_bytes <= supply_i.fill.bytes;
      l_last_word <= fill_last_word;
      for (int w = 0; w < 8; w++) begin
        for (int b = 0; b < 4; b++) begin
          stage_data_q[w][b*8 +: 8] <= (6'(w*4 + b) < supply_i.fill.bytes) ?
              fill_data_i[(w*4 + b)*8 +: 8] : 8'd0;
        end
      end
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      stage_valid_q <= 1'b0;
      l_word <= '0;
    end else if (fill_fire) begin
      stage_valid_q <= 1'b1;
      l_word <= '0;
    end else if (!stage_live || l_done) begin
      stage_valid_q <= 1'b0;
      l_word <= '0;
    end else if (write_fire) begin
      l_word <= l_word + 3'd1;
    end
  end

  // Per-context monotonic slice/incarnation history and cancel fence.
  for (genvar c = 0; c < 2; c++) begin : g_history
    wire start_slice = write_fire && (l_ctx == c[0]) && (l_word == 3'd0) && !live_q[l_group];
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        hist_gen_q[c] <= '0;
        hist_phase_q[c] <= '0;
        hist_fenced_q[c] <= 1'b0;
        for (int b = 0; b < CHAINS; b++) hist_chain_q[c][b] <= '0;
      end else begin
        if (!hist_match[c]) begin
          hist_gen_q[c] <= generation_i[c];
          hist_phase_q[c] <= supply_i.phase[c];
          hist_fenced_q[c] <= flush_i || supply_i.cancel[c];
          for (int b = 0; b < CHAINS; b++) hist_chain_q[c][b] <= '0;
          if (!(flush_i || supply_i.cancel[c]) && start_slice && l_block < 6'd10) begin
            hist_chain_q[c][l_block[3:0]].valid <= 1'b1;
            hist_chain_q[c][l_block[3:0]].incarnation <= l_incarnation;
          end
        end else if (flush_i || supply_i.cancel[c]) begin
          hist_fenced_q[c] <= 1'b1;
        end else begin
          if (start_slice && l_block < 6'd10) begin
            if (!hist_chain_q[c][l_block[3:0]].valid ||
                l_incarnation > hist_chain_q[c][l_block[3:0]].incarnation) begin
              hist_chain_q[c][l_block[3:0]].valid <= 1'b1;
              hist_chain_q[c][l_block[3:0]].incarnation <= l_incarnation;
              hist_chain_q[c][l_block[3:0]].closed_valid <= 2'b00;
              hist_chain_q[c][l_block[3:0]].closed_slice <= '0;
            end
          end
          for (int g = 0; g < 2; g++) begin
            if (release_fire[g] && ctx_q[g] == c[0] && block_q[g] < 6'd10) begin
              if (!hist_chain_q[c][block_q[g][3:0]].valid ||
                  incarnation_q[g] == hist_chain_q[c][block_q[g][3:0]].incarnation) begin
                hist_chain_q[c][block_q[g][3:0]].valid <= 1'b1;
                hist_chain_q[c][block_q[g][3:0]].incarnation <= incarnation_q[g];
                hist_chain_q[c][block_q[g][3:0]].closed_valid[g] <= 1'b1;
                if (!hist_chain_q[c][block_q[g][3:0]].closed_valid[g] ||
                    slice_q[g] > hist_chain_q[c][block_q[g][3:0]].closed_slice[g]) begin
                  hist_chain_q[c][block_q[g][3:0]].closed_slice[g] <= slice_q[g];
                end
              end
            end
          end
        end
      end
    end
  end

  // Tag scoreboard register update.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      for (int s = 0; s < SB_DEPTH; s++) sb_q[s] <= '0;
    end else begin
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_kill[s] || (commit_valid_fire && commit_hit_vec[s])) begin
          sb_q[s] <= '0;
        end else if (tracked_consume && rs_hit_vec[s]) begin
          sb_q[s].consumed <= 1'b1;
          if (rs_rec.preload) begin
            sb_q[s].group_id <= rs_group;
            sb_q[s].group_gen <= group_gen_q[rs_group];
          end
        end
      end
      for (int l = 0; l < 4; l++) begin
        if (mac_valid_insert[l]) begin
          sb_q[mac_alloc_idx[l]] <= '{
            valid: 1'b1,
            preload: supply_i.mac[l].preload,
            consumed: 1'b0,
            group_id: 1'b0,
            group_gen: 32'd0,
            tag: supply_i.mac[l].tag,
            fragment: supply_i.mac[l].fragment,
            txn: supply_i.mac[l].txn,
            row_index: supply_i.mac[l].row_index,
            tk2: supply_i.mac[l].tk2
          };
        end
      end
    end
  end
endmodule
`endif

`ifdef CN_CU_V4_EXEC
module cu_v4_operand_store import cu_r5_slice_pkg::*; #(
  parameter int INSTANCE = 0,
  parameter bit CHECK_TXN = 1
) (
  input  logic clk, rst_n, flush_i,
  input  logic [1:0][15:0] generation_i,
  input  logic [1:0][9:0] first_group_i,
  input  supply_t supply_i,
  input  logic rs_mac_i,
  input  logic [63:0] rs_tag_i,
  input  logic [2:0] rs_tk_i,
  input  logic [31:0] rs_txn_i,
  input  logic consume_i, commit_valid_i,
  input  logic [63:0] commit_tag_i,
  output logic fill_ready_o, busy_o, fault_o, mac_ready_o, preload_o,
  output logic [19:0] chain_busy_o,
  output logic [7:0] supply_filled_o,
  output logic [511:0] a_o, b_o
);
  localparam logic [3:0] MY_ROUTE = 4'(4'd1 << INSTANCE);
  localparam int SB_DEPTH = MAC_RECEIPTS;
  localparam int CHAINS = 10;

  function automatic logic current(input logic c, input logic [15:0] gen,
                                   input logic [63:0] phase);
    return rst_n && !flush_i && !supply_i.cancel[c] && supply_i.stream[c] &&
           generation_i[c] == gen && phase != 64'd0 && supply_i.phase[c] == phase;
  endfunction

  function automatic logic same_frag_id(input fragment_t x, input fragment_t y);
    return x.phase == y.phase && x.incarnation == y.incarnation &&
           x.slice_index == y.slice_index && x.block_id == y.block_id;
  endfunction

  // Group state and probe aliases mirroring cu_r5_operand_store.
  logic [1:0] live_q, ctx_q, slot_q, last_pending_q, final_seen_q, chain_bound_q;
  logic [1:0][15:0] gen_q;
  logic [1:0][63:0] phase_q, incarnation_q, last_tag_q;
  logic [1:0][31:0] slice_q, chain_q, group_gen_q;
  logic [1:0][5:0] block_q, rows_limit_q, cursor_q;
  logic [1:0][4:0] step_q;
  logic [1:0][1:0][31:0] rows_q, txn_q;
  logic [1:0] owner_ok, ready, release_fire, kill;
  logic [1:0] final_seen_eff, other_refs;
  logic [1:0][511:0] a, b;

  // Mandatory fill_*_i probe intermediates from supply_i.fill.
  wire fill_ctx_i = supply_i.fill.ctx;
  wire [15:0] fill_gen_i = supply_i.fill.gen;
  wire [63:0] fill_phase_i = supply_i.fill.fragment.phase;
  wire [5:0] fill_block_i = supply_i.fill.fragment.block_id;
  wire [3:0] fill_bidx = (fill_block_i < 6'd10) ? fill_block_i[3:0] : 4'd0;
  wire fill_fg = first_group_i[fill_ctx_i][fill_bidx];
  wire fill_group_i;
  wire [31:0] fill_txn_i = supply_i.fill.txn;
  wire fill_side_i = supply_i.fill.side;
  wire [4:0] fill_row_i = supply_i.fill.row_index;
  wire [31:0] fill_seq_i = supply_i.fill.seq;
  wire [255:0] fill_data_i = supply_i.fill.data;
  wire [5:0] fill_bytes_m1 = supply_i.fill.bytes - 6'd1;
  wire [2:0] fill_last_word = fill_bytes_m1[4:2];

  // Bounded per-(ctx, block_id) watermark history for current (gen, phase).
  typedef struct packed {
    logic valid;
    logic [63:0] incarnation;
    logic [1:0] closed_valid;
    logic [1:0][31:0] closed_slice;
  } chain_hist_t;
  logic [1:0][15:0] hist_gen_q;
  logic [1:0][63:0] hist_phase_q;
  logic [1:0] hist_fenced_q;
  chain_hist_t hist_chain_q [0:1][0:CHAINS-1];
  logic [1:0] hist_match, hist_fenced;
  for (genvar c = 0; c < 2; c++) begin : g_hist_match
    assign hist_match[c] = (hist_gen_q[c] == generation_i[c]) &&
                           (hist_phase_q[c] == supply_i.phase[c]);
    assign hist_fenced[c] = hist_match[c] && hist_fenced_q[c];
  end

  // Finite 32-entry tag scoreboard for authenticated E2 MAC settlements.
  // Latches per-chain first_group on insert so RS head cannot diverge on teardown.
  typedef struct packed {
    logic valid;
    logic preload;
    logic consumed;
    logic first_group;
    logic group_id;
    logic [31:0] group_gen;
    logic [63:0] tag;
    fragment_t fragment;
    logic [31:0] txn;
    logic [4:0] row_index;
    logic tk2;
  } sb_entry_t;
  sb_entry_t sb_q [0:SB_DEPTH-1];
  logic [SB_DEPTH-1:0] sb_live, sb_kill;
  for (genvar s = 0; s < SB_DEPTH; s++) begin : g_sb_live
    wire sc = sb_q[s].tag[0];
    wire [15:0] sgen = sb_q[s].tag[60:45];
    wire owner_alive = rst_n && !flush_i && !supply_i.cancel[sc] &&
                       supply_i.stream[sc] && generation_i[sc] == sgen &&
                       (!sb_q[s].preload || (sb_q[s].fragment.phase != 64'd0 &&
                                             supply_i.phase[sc] == sb_q[s].fragment.phase));
    assign sb_live[s] = sb_q[s].valid && owner_alive;
    assign sb_kill[s] = sb_q[s].valid && !owner_alive;
  end

  // One backpressured W4 return staging slot.
  logic stage_valid_q, l_ctx, l_group, l_side;
  logic [15:0] l_gen;
  fragment_t l_frag_q;
  logic [31:0] l_txn, l_seq;
  logic [4:0] l_row;
  logic [5:0] l_row_bytes;
  logic [2:0] l_word, l_last_word;
  logic [7:0][31:0] stage_data_q;
  wire [63:0] l_phase = l_frag_q.phase;
  wire [63:0] l_incarnation = l_frag_q.incarnation;
  wire [31:0] l_slice = l_frag_q.slice_index;
  wire [5:0] l_block = l_frag_q.block_id;
  wire [31:0] l_data = stage_data_q[l_word];
  wire stage_live = stage_valid_q && current(l_ctx, l_gen, l_phase) && !hist_fenced[l_ctx];
  wire write_fire = stage_live;
  wire l_fire = write_fire;
  wire l_done = write_fire && (l_word == l_last_word);
  wire [5:0] l_word_offset = {1'b0, l_word, 2'b00};
  wire [5:0] l_rem_bytes = (l_row_bytes > l_word_offset) ? (l_row_bytes - l_word_offset) : 6'd0;
  wire [2:0] l_bytes = write_fire ? ((l_rem_bytes >= 6'd4) ? 3'd4 : l_rem_bytes[2:0]) : 3'd0;

  // Pre-decoded per-group fill checks (strictly independent of fill_group_i -> acyclic).
  wire fill_sel = supply_i.fill.route == MY_ROUTE;
  wire fill_route_bad = supply_i.fill.route[INSTANCE] && !$onehot(supply_i.fill.route);
  wire fill_cancel_or_flush = flush_i || supply_i.cancel[fill_ctx_i];
  wire fill_owner_ok = current(fill_ctx_i, fill_gen_i, fill_phase_i);
  wire fill_struct_ok = (supply_i.fill.fragment.incarnation != 64'd0) &&
                        (fill_block_i < 6'd10) &&
                        (supply_i.fill.fragment.rows >= 6'd1) &&
                        (supply_i.fill.fragment.rows <= 6'd32) &&
                        ({1'b0, fill_row_i} < supply_i.fill.fragment.rows) &&
                        (supply_i.fill.bytes >= 6'd1) &&
                        (supply_i.fill.bytes <= 6'd32);
  wire chain_hist_t fill_ch = hist_match[fill_ctx_i] ? hist_chain_q[fill_ctx_i][fill_bidx] : '0;
  wire fill_old_inc = fill_ch.valid && (supply_i.fill.fragment.incarnation < fill_ch.incarnation);
  wire stage_dup_row = stage_live && l_ctx == fill_ctx_i && l_gen == fill_gen_i &&
                       same_frag_id(l_frag_q, supply_i.fill.fragment) &&
                       l_side == fill_side_i && l_row == fill_row_i;
  wire stage_meta_bad = stage_live && l_ctx == fill_ctx_i && l_gen == fill_gen_i &&
                        same_frag_id(l_frag_q, supply_i.fill.fragment) &&
                        (l_frag_q.slot != supply_i.fill.fragment.slot ||
                         l_frag_q.rows != supply_i.fill.fragment.rows);

  logic [1:0] g_live, g_same_owner, g_same_slice, g_meta_bad, g_dup_row;
  logic [1:0] g_older_slice, g_older_inc, g_same_inc_closed, g_replay, g_peer_inc_busy;
  for (genvar g = 0; g < 2; g++) begin : g_fill_predec
    localparam int PEER = 1 - g;
    assign g_live[g] = live_q[g] && !kill[g];
    assign g_same_owner[g] = g_live[g] && ctx_q[g] == fill_ctx_i &&
                             gen_q[g] == fill_gen_i &&
                             phase_q[g] == fill_phase_i;
    assign g_same_slice[g] = g_same_owner[g] &&
                             incarnation_q[g] == supply_i.fill.fragment.incarnation &&
                             block_q[g] == fill_block_i &&
                             slice_q[g] == supply_i.fill.fragment.slice_index;
    assign g_meta_bad[g] = g_same_slice[g] &&
                           (slot_q[g] != supply_i.fill.fragment.slot ||
                            rows_limit_q[g] != supply_i.fill.fragment.rows);
    assign g_dup_row[g] = g_same_slice[g] && rows_q[g][fill_side_i][fill_row_i];
    assign g_older_slice[g] = g_same_owner[g] &&
                              incarnation_q[g] == supply_i.fill.fragment.incarnation &&
                              block_q[g] == fill_block_i &&
                              supply_i.fill.fragment.slice_index < slice_q[g];
    assign g_older_inc[g] = g_same_owner[g] && block_q[g] == fill_block_i &&
                            supply_i.fill.fragment.incarnation < incarnation_q[g];
    assign g_same_inc_closed[g] = fill_ch.valid &&
                                  (supply_i.fill.fragment.incarnation == fill_ch.incarnation) &&
                                  fill_ch.closed_valid[g] &&
                                  (supply_i.fill.fragment.slice_index <= fill_ch.closed_slice[g]);
    assign g_replay[g] = hist_fenced[fill_ctx_i] || fill_old_inc ||
                         g_same_inc_closed[g] || g_older_slice[g] || g_older_inc[g];
    assign g_peer_inc_busy[g] = live_q[PEER] && !kill[PEER] &&
                                ctx_q[PEER] == fill_ctx_i &&
                                gen_q[PEER] == fill_gen_i &&
                                phase_q[PEER] == fill_phase_i &&
                                block_q[PEER] == fill_block_i &&
                                incarnation_q[PEER] != supply_i.fill.fragment.incarnation;
  end

  // 4-lane MAC first_group & slice_lsb extraction for the proven leaf gate.
  logic [3:0] mac_fg, mac_slsb, mac_group_vec;
  for (genvar l = 0; l < 4; l++) begin : g_mac_fg
    wire l_mc = supply_i.mac[l].tag[0];
    wire [3:0] l_bidx = (supply_i.mac[l].fragment.block_id < 6'd10) ?
                        supply_i.mac[l].fragment.block_id[3:0] : 4'd0;
    assign mac_fg[l] = first_group_i[l_mc][l_bidx];
    assign mac_slsb[l] = supply_i.mac[l].fragment.slice_index[0];
  end

  // RS head lookup (moved above u_grp_gate so rs_rec.first_group feeds u_grp_gate acyclically).
  wire rs_ctx = rs_tag_i[0];
  wire [15:0] rs_gen = rs_tag_i[60:45];
  wire rs_tag_ext_ok = (rs_tag_i[63:61] == 3'b000);
  wire rs_gen_ok = (rs_gen == generation_i[rs_ctx]);
  wire rs_stream = supply_i.stream[rs_ctx];
  wire rs_active_owner = rst_n && !flush_i && !supply_i.cancel[rs_ctx];
  logic [SB_DEPTH-1:0] rs_hit_vec;
  logic [4:0] rs_idx;
  logic rs_hit;
  sb_entry_t rs_rec;
  always_comb begin
    rs_hit_vec = '0;
    rs_idx = '0;
    rs_hit = 1'b0;
    for (int s = 0; s < SB_DEPTH; s++) begin
      if (rs_mac_i && rs_stream && sb_live[s] && sb_q[s].tag == rs_tag_i) begin
        rs_hit_vec[s] = 1'b1;
        rs_idx = s[4:0];
        rs_hit = 1'b1;
      end
    end
    rs_rec = rs_hit ? sb_q[rs_idx] : '0;
  end

  wire rs_group, fill_bad;
  cu_v4_operand_group_gate u_grp_gate (
    .fill_first_group_i(fill_fg),
    .fill_slice_lsb_i(supply_i.fill.fragment.slice_index[0]),
    .mac_first_group_i(mac_fg),
    .mac_slice_lsb_i(mac_slsb),
    .rs_first_group_i(rs_rec.first_group),
    .rs_slice_lsb_i(rs_rec.fragment.slice_index[0]),
    .g_live_i(g_live),
    .g_same_slice_i(g_same_slice),
    .g_meta_bad_i(g_meta_bad),
    .g_dup_row_i(g_dup_row),
    .g_replay_i(g_replay),
    .g_peer_inc_busy_i(g_peer_inc_busy),
    .fill_sel_i(fill_sel),
    .fill_route_bad_i(fill_route_bad),
    .fill_cancel_or_flush_i(fill_cancel_or_flush),
    .fill_owner_ok_i(fill_owner_ok),
    .fill_struct_ok_i(fill_struct_ok),
    .stage_valid_i(stage_valid_q),
    .stage_dup_row_i(stage_dup_row),
    .stage_meta_bad_i(stage_meta_bad),
    .owner_ok_all_i(&owner_ok),
    .rel_live_i(live_q),
    .rel_kill_i(kill),
    .rel_last_pending_i(last_pending_q),
    .rel_final_seen_i(final_seen_eff),
    .rel_other_refs_i(other_refs),
    .fill_group_o(fill_group_i),
    .mac_group_o(mac_group_vec),
    .rs_group_o(rs_group),
    .fill_bad_o(fill_bad),
    .fill_ready_o(fill_ready_o),
    .release_o(release_fire)
  );
  wire fill_fire = fill_sel && fill_ready_o;

  logic [SB_DEPTH-1:0] commit_hit_vec;
  logic [4:0] commit_idx;
  logic commit_hit, commit_valid_fire, commit_fault;
  // Validate and allocate up to 4 settled supply_i.mac lanes into sb_q.
  logic [3:0] mac_sel, mac_route_bad, mac_valid_insert, mac_lane_fault;
  logic [3:0][4:0] mac_alloc_idx;
  always_comb begin
    logic [SB_DEPTH-1:0] free_mask;
    free_mask = ~sb_live | (commit_valid_fire ? commit_hit_vec : '0);
    mac_sel = '0;
    mac_route_bad = '0;
    mac_valid_insert = '0;
    mac_lane_fault = '0;
    mac_alloc_idx = '0;
    for (int l = 0; l < 4; l++) begin
      mac_t m;
      logic mc, mg, m_cancel, m_tag_ok, m_frag_ok, m_live_replay, m_replay, m_dup, found_slot;
      logic [15:0] mgen;
      logic [3:0] mbidx;
      logic [5:0] m_end;
      chain_hist_t mch;
      m = supply_i.mac[l];
      mac_sel[l] = (m.route == MY_ROUTE);
      mac_route_bad[l] = m.route[INSTANCE] && !$onehot(m.route);
      mc = m.tag[0];
      mgen = m.tag[60:45];
      m_cancel = flush_i || supply_i.cancel[mc];
      m_tag_ok = (m.tag[63:61] == 3'b000) && (mgen == generation_i[mc]) && supply_i.stream[mc];
      m_end = {1'b0, m.row_index} + (m.tk2 ? 6'd2 : 6'd1);
      m_frag_ok = !m.preload ||
                  (m.fragment.phase != 64'd0 &&
                   m.fragment.phase == supply_i.phase[mc] &&
                   m.fragment.incarnation != 64'd0 &&
                   m.fragment.block_id < 6'd10 &&
                   m.fragment.rows >= 6'd1 && m.fragment.rows <= 6'd32 &&
                   m_end <= m.fragment.rows);
      mbidx = (m.fragment.block_id < 6'd10) ? m.fragment.block_id[3:0] : 4'd0;
      mg = mac_group_vec[l];
      mch = hist_match[mc] ? hist_chain_q[mc][mbidx] : '0;
      m_live_replay = m.preload && live_q[mg] && !kill[mg] &&
                      ctx_q[mg] == mc && gen_q[mg] == mgen &&
                      phase_q[mg] == m.fragment.phase && block_q[mg] == m.fragment.block_id &&
                      ((m.fragment.incarnation < incarnation_q[mg]) ||
                       (m.fragment.incarnation == incarnation_q[mg] &&
                        (m.fragment.slice_index < slice_q[mg] ||
                         (m.fragment.slice_index == slice_q[mg] && last_pending_q[mg]))));
      m_replay = hist_fenced[mc] || m_live_replay ||
                 (m.preload && mch.valid &&
                  ((m.fragment.incarnation < mch.incarnation) ||
                   (m.fragment.incarnation == mch.incarnation &&
                    mch.closed_valid[mg] &&
                    m.fragment.slice_index <= mch.closed_slice[mg])));
      m_dup = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_live[s] && sb_q[s].tag == m.tag) m_dup = 1'b1;
      end
      for (int p = 0; p < l; p++) begin
        if (mac_sel[p] && supply_i.mac[p].tag == m.tag) m_dup = 1'b1;
      end
      found_slot = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (!found_slot && free_mask[s]) begin
          found_slot = 1'b1;
          mac_alloc_idx[l] = s[4:0];
        end
      end
      if (mac_route_bad[l]) begin
        mac_lane_fault[l] = 1'b1;
      end else if (mac_sel[l] && !m_cancel) begin
        if (!m_tag_ok || !m_frag_ok || m_replay || m_dup || !found_slot) begin
          mac_lane_fault[l] = 1'b1;
        end else begin
          mac_valid_insert[l] = 1'b1;
          free_mask[mac_alloc_idx[l]] = 1'b0;
        end
      end
    end
  end

  // Match commit_tag_i against live scoreboard entries.
  always_comb begin
    commit_hit_vec = '0;
    commit_idx = '0;
    commit_hit = 1'b0;
    for (int s = 0; s < SB_DEPTH; s++) begin
      if (commit_valid_i && sb_live[s] && sb_q[s].tag == commit_tag_i) begin
        commit_hit_vec[s] = 1'b1;
        commit_idx = s[4:0];
        commit_hit = 1'b1;
      end
    end
    commit_valid_fire = commit_hit && sb_q[commit_idx].consumed;
    commit_fault = commit_hit && !sb_q[commit_idx].consumed;
  end

  wire rs_tk_ok = rs_rec.tk2 ? (rs_tk_i == 3'd2) : (rs_tk_i == 3'd1);
  wire rs_txn_ok = !CHECK_TXN || (rs_txn_i == rs_rec.txn);
  wire rs_hit_preload = rs_hit && rs_rec.preload;
  wire rs_head_auth = rs_mac_i && rs_active_owner && rs_stream && rs_hit &&
                      !rs_rec.consumed && rs_tag_ext_ok && rs_gen_ok && rs_tk_ok && rs_txn_ok;
  wire rs_head_vrf = rs_head_auth && !rs_rec.preload;
  wire rs_head_preload = rs_head_auth && rs_rec.preload &&
                         current(rs_ctx, rs_gen, rs_rec.fragment.phase) && !hist_fenced[rs_ctx];

  // Mandatory mac_*_i and step_o probe aliases.
  wire mac_ctx_i = rs_ctx;
  wire [15:0] mac_gen_i = rs_gen;
  wire [63:0] mac_phase_i = rs_hit_preload ? rs_rec.fragment.phase : 64'd0;
  wire [63:0] mac_incarnation = rs_hit_preload ? rs_rec.fragment.incarnation : 64'd0;
  wire [31:0] mac_slice = rs_hit_preload ? rs_rec.fragment.slice_index : 32'd0;
  wire [5:0] mac_block_i = rs_hit_preload ? rs_rec.fragment.block_id : 6'd0;
  wire mac_group_i = rs_hit_preload ? rs_group : 1'b0;
  wire [63:0] mac_tag_i = rs_tag_i;
  wire [31:0] mac_txn_i = rs_hit_preload ? rs_rec.txn : rs_txn_i;
  wire [4:0] mac_row = rs_hit_preload ? rs_rec.row_index : 5'd0;
  wire mac_tk2 = rs_hit_preload ? rs_rec.tk2 : 1'b0;
  wire [4:0] step_o = rs_hit_preload ? step_q[rs_group] : 5'd0;

  logic [1:0] group_rs_fault;
  wire [4:0] rs_row0 = rs_rec.row_index;
  wire [4:0] rs_row1 = rs_rec.row_index + 5'd1;

  // RS head outputs and consumption fires.
  wire rs_untracked = rs_mac_i && rs_active_owner && !rs_stream;
  assign preload_o = rs_head_preload;
  assign mac_ready_o = rs_untracked || rs_head_vrf || (rs_head_preload && ready[rs_group]);
  assign a_o = a[mac_group_i];
  assign b_o = b[mac_group_i];
  wire tracked_consume = consume_i && rs_mac_i && mac_ready_o && rs_stream;
  wire consume_fire = tracked_consume && preload_o;

  // Two physical operand groups per VME instance, indexed by (first_group ^ slice_index[0]).
  for (genvar g = 0; g < 2; g++) begin : g_group
    localparam bit G = g[0];
    assign kill[g] = !current(ctx_q[g], gen_q[g], phase_q[g]) || hist_fenced[ctx_q[g]];
    assign owner_ok[g] = !live_q[g] || kill[g] ||
                         (ctx_q[g] == fill_ctx_i && gen_q[g] == fill_gen_i &&
                          phase_q[g] == fill_phase_i);

    wire same_slice_id = live_q[g] && !kill[g] && rs_hit_preload && (rs_group == G) &&
                         ctx_q[g] == rs_ctx && gen_q[g] == rs_gen &&
                         phase_q[g] == rs_rec.fragment.phase &&
                         incarnation_q[g] == rs_rec.fragment.incarnation &&
                         slice_q[g] == rs_rec.fragment.slice_index &&
                         block_q[g] == rs_rec.fragment.block_id;
    wire same_slice_meta = same_slice_id &&
                           slot_q[g] == rs_rec.fragment.slot &&
                           rows_limit_q[g] == rs_rec.fragment.rows;
    wire chain_ok = !chain_bound_q[g] || (chain_q[g] == rs_rec.txn);
    wire cursor_ok = ({1'b0, rs_rec.row_index} == cursor_q[g]);
    wire match_g = rs_head_preload && same_slice_meta && chain_ok && cursor_ok;

    assign group_rs_fault[g] = rs_head_preload && same_slice_id &&
                               (!same_slice_meta || !chain_ok || !cursor_ok || last_pending_q[g]);

    wire valid_a0 = rows_q[g][0][rs_row0];
    wire valid_b0 = rows_q[g][1][rs_row0];
    wire valid_a1 = rs_rec.tk2 ? rows_q[g][0][rs_row1] : 1'b1;
    wire valid_b1 = rs_rec.tk2 ? rows_q[g][1][rs_row1] : 1'b1;

    cu_operand_gate u_gate (
      .live_i(live_q[g]),
      .match_i(match_g),
      .valid_a0_i(valid_a0), .valid_a1_i(valid_a1),
      .valid_b0_i(valid_b0), .valid_b1_i(valid_b1),
      .last_pending_i(last_pending_q[g]), .kill_i(kill[g]),
      .commit_match_i(1'b0),
      .ready_o(ready[g]), .release_o()
    );

    wire commit_is_group = commit_valid_fire && sb_q[commit_idx].preload &&
                           sb_q[commit_idx].group_id == G &&
                           sb_q[commit_idx].group_gen == group_gen_q[g];
    wire commit_is_last = commit_is_group && last_pending_q[g] &&
                          (commit_tag_i == last_tag_q[g]);
    assign final_seen_eff[g] = final_seen_q[g] || commit_is_last;
    always_comb begin
      other_refs[g] = 1'b0;
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_live[s] && sb_q[s].preload && sb_q[s].consumed &&
            sb_q[s].group_id == G && sb_q[s].group_gen == group_gen_q[g] &&
            !(commit_valid_fire && commit_hit_vec[s])) begin
          other_refs[g] = 1'b1;
        end
      end
    end

    logic [7:0][31:0] data [0:1][0:31];
    logic [2:0] last_word [0:1][0:31];
    always_ff @(posedge clk) begin
      if (write_fire && l_group == G) begin
        data[l_side][l_row][l_word] <= l_data;
        if (l_done) last_word[l_side][l_row] <= l_word;
      end
    end
    function automatic logic [255:0] read_row(input logic side, input logic [4:0] row);
      for (int w = 0; w < 8; w++)
        read_row[w*32 +: 32] = w <= int'(last_word[side][row]) ? data[side][row][w] : '0;
    endfunction

    wire readable = ready[g] ||
                    (live_q[g] && !kill[g] && rs_mac_i && rs_hit_preload && rs_rec.consumed &&
                     same_slice_meta && rs_rec.group_id == G &&
                     rs_rec.group_gen == group_gen_q[g]);
    assign a[g] = readable ? {(rs_rec.tk2 ? read_row(0, rs_row1) : 256'd0), read_row(0, rs_row0)} : 512'd0;
    assign b[g] = readable ? {(rs_rec.tk2 ? read_row(1, rs_row1) : 256'd0), read_row(1, rs_row0)} : 512'd0;

    wire [5:0] next_cursor = cursor_q[g] + (rs_rec.tk2 ? 6'd2 : 6'd1);
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        live_q[g] <= 1'b0;
        ctx_q[g] <= 1'b0;
        slot_q[g] <= 1'b0;
        gen_q[g] <= '0;
        phase_q[g] <= '0;
        incarnation_q[g] <= '0;
        slice_q[g] <= '0;
        block_q[g] <= '0;
        rows_limit_q[g] <= '0;
        cursor_q[g] <= '0;
        step_q[g] <= '0;
        rows_q[g] <= '0;
        txn_q[g] <= '0;
        chain_q[g] <= '0;
        chain_bound_q[g] <= 1'b0;
        last_tag_q[g] <= '0;
        last_pending_q[g] <= 1'b0;
        final_seen_q[g] <= 1'b0;
        group_gen_q[g] <= '0;
      end else if ((live_q[g] && kill[g]) || release_fire[g]) begin
        live_q[g] <= 1'b0;
        ctx_q[g] <= 1'b0;
        slot_q[g] <= 1'b0;
        gen_q[g] <= '0;
        phase_q[g] <= '0;
        incarnation_q[g] <= '0;
        slice_q[g] <= '0;
        block_q[g] <= '0;
        rows_limit_q[g] <= '0;
        cursor_q[g] <= '0;
        step_q[g] <= '0;
        rows_q[g] <= '0;
        txn_q[g] <= '0;
        chain_q[g] <= '0;
        chain_bound_q[g] <= 1'b0;
        last_tag_q[g] <= '0;
        last_pending_q[g] <= 1'b0;
        final_seen_q[g] <= 1'b0;
      end else begin
        if (write_fire && l_group == G && l_word == 3'd0) begin
          if (!live_q[g]) begin
            live_q[g] <= 1'b1;
            ctx_q[g] <= l_ctx;
            slot_q[g] <= l_frag_q.slot;
            gen_q[g] <= l_gen;
            phase_q[g] <= l_frag_q.phase;
            incarnation_q[g] <= l_frag_q.incarnation;
            slice_q[g] <= l_frag_q.slice_index;
            block_q[g] <= l_frag_q.block_id;
            rows_limit_q[g] <= l_frag_q.rows;
            cursor_q[g] <= '0;
            chain_bound_q[g] <= 1'b0;
            last_pending_q[g] <= 1'b0;
            final_seen_q[g] <= 1'b0;
            group_gen_q[g] <= group_gen_q[g] + 32'd1;
          end
          txn_q[g][l_side] <= l_txn;
        end
        if (l_done && l_group == G) begin
          rows_q[g][l_side][l_row] <= 1'b1;
        end
        if (consume_fire && mac_group_i == G) begin
          if (!chain_bound_q[g]) begin
            chain_q[g] <= rs_rec.txn;
            chain_bound_q[g] <= 1'b1;
          end
          last_tag_q[g] <= rs_tag_i;
          cursor_q[g] <= next_cursor;
          step_q[g] <= step_q[g] + 5'd1;
          if (next_cursor == rows_limit_q[g]) last_pending_q[g] <= 1'b1;
        end
        if (commit_is_last) final_seen_q[g] <= 1'b1;
      end
    end
  end

  // Combinational fault output (no state mutation on rejected events).
  wire rs_attr_fault = rs_mac_i && rs_active_owner && rs_stream && rs_hit && !rs_rec.consumed &&
                       (!rs_tag_ext_ok || !rs_gen_ok || !rs_tk_ok || !rs_txn_ok);
  wire consume_fault = rst_n && !flush_i && !supply_i.cancel[rs_ctx] && consume_i &&
                       (!rs_mac_i || !mac_ready_o);
  assign fault_o = fill_bad || (|mac_lane_fault) || rs_attr_fault || (|group_rs_fault) ||
                   consume_fault || commit_fault;

  wire [1:0] group_busy = {live_q[1] && !kill[1], live_q[0] && !kill[0]};
  assign busy_o = stage_live || (|group_busy) || (|sb_live);

  // Staging slot payload and state registers.
  always_ff @(posedge clk) begin
    if (fill_fire) begin
      l_ctx <= fill_ctx_i;
      l_gen <= fill_gen_i;
      l_frag_q <= supply_i.fill.fragment;
      l_txn <= fill_txn_i;
      l_seq <= fill_seq_i;
      l_group <= fill_group_i;
      l_side <= fill_side_i;
      l_row <= fill_row_i;
      l_row_bytes <= supply_i.fill.bytes;
      l_last_word <= fill_last_word;
      for (int w = 0; w < 8; w++) begin
        for (int b = 0; b < 4; b++) begin
          stage_data_q[w][b*8 +: 8] <= (6'(w*4 + b) < supply_i.fill.bytes) ?
              fill_data_i[(w*4 + b)*8 +: 8] : 8'd0;
        end
      end
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      stage_valid_q <= 1'b0;
      l_word <= '0;
    end else if (fill_fire) begin
      stage_valid_q <= 1'b1;
      l_word <= '0;
    end else if (!stage_live || l_done) begin
      stage_valid_q <= 1'b0;
      l_word <= '0;
    end else if (write_fire) begin
      l_word <= l_word + 3'd1;
    end
  end

  // Per-context monotonic slice/incarnation history and cancel fence.
  for (genvar c = 0; c < 2; c++) begin : g_history
    wire start_slice = write_fire && (l_ctx == c[0]) && (l_word == 3'd0) && !live_q[l_group];
    always_ff @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        hist_gen_q[c] <= '0;
        hist_phase_q[c] <= '0;
        hist_fenced_q[c] <= 1'b0;
        for (int b = 0; b < CHAINS; b++) hist_chain_q[c][b] <= '0;
      end else begin
        if (!hist_match[c]) begin
          hist_gen_q[c] <= generation_i[c];
          hist_phase_q[c] <= supply_i.phase[c];
          hist_fenced_q[c] <= flush_i || supply_i.cancel[c];
          for (int b = 0; b < CHAINS; b++) hist_chain_q[c][b] <= '0;
          if (!(flush_i || supply_i.cancel[c]) && start_slice && l_block < 6'd10) begin
            hist_chain_q[c][l_block[3:0]].valid <= 1'b1;
            hist_chain_q[c][l_block[3:0]].incarnation <= l_incarnation;
          end
        end else if (flush_i || supply_i.cancel[c]) begin
          hist_fenced_q[c] <= 1'b1;
        end else begin
          if (start_slice && l_block < 6'd10) begin
            if (!hist_chain_q[c][l_block[3:0]].valid ||
                l_incarnation > hist_chain_q[c][l_block[3:0]].incarnation) begin
              hist_chain_q[c][l_block[3:0]].valid <= 1'b1;
              hist_chain_q[c][l_block[3:0]].incarnation <= l_incarnation;
              hist_chain_q[c][l_block[3:0]].closed_valid <= 2'b00;
              hist_chain_q[c][l_block[3:0]].closed_slice <= '0;
            end
          end
          for (int g = 0; g < 2; g++) begin
            if (release_fire[g] && ctx_q[g] == c[0] && block_q[g] < 6'd10) begin
              if (!hist_chain_q[c][block_q[g][3:0]].valid ||
                  incarnation_q[g] == hist_chain_q[c][block_q[g][3:0]].incarnation) begin
                hist_chain_q[c][block_q[g][3:0]].valid <= 1'b1;
                hist_chain_q[c][block_q[g][3:0]].incarnation <= incarnation_q[g];
                hist_chain_q[c][block_q[g][3:0]].closed_valid[g] <= 1'b1;
                if (!hist_chain_q[c][block_q[g][3:0]].closed_valid[g] ||
                    slice_q[g] > hist_chain_q[c][block_q[g][3:0]].closed_slice[g]) begin
                  hist_chain_q[c][block_q[g][3:0]].closed_slice[g] <= slice_q[g];
                end
              end
            end
          end
        end
      end
    end
  end

  // Tag scoreboard register update.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      for (int s = 0; s < SB_DEPTH; s++) sb_q[s] <= '0;
    end else begin
      for (int s = 0; s < SB_DEPTH; s++) begin
        if (sb_kill[s] || (commit_valid_fire && commit_hit_vec[s])) begin
          sb_q[s] <= '0;
        end else if (tracked_consume && rs_hit_vec[s]) begin
          sb_q[s].consumed <= 1'b1;
          if (rs_rec.preload) begin
            sb_q[s].group_id <= rs_group;
            sb_q[s].group_gen <= group_gen_q[rs_group];
          end
        end
      end
      for (int l = 0; l < 4; l++) begin
        if (mac_valid_insert[l]) begin
          sb_q[mac_alloc_idx[l]] <= '{
            valid: 1'b1,
            preload: supply_i.mac[l].preload,
            consumed: 1'b0,
            first_group: supply_i.mac[l].preload ? mac_fg[l] : 1'b0,
            group_id: 1'b0,
            group_gen: 32'd0,
            tag: supply_i.mac[l].tag,
            fragment: supply_i.mac[l].fragment,
            txn: supply_i.mac[l].txn,
            row_index: supply_i.mac[l].row_index,
            tk2: supply_i.mac[l].tk2
          };
        end
      end
    end
  end

  always_comb begin
    chain_busy_o = 20'd0;
    if (stage_live) begin
      if (l_block < 6'd10) chain_busy_o[int'(l_ctx)*10 + int'(l_block[3:0])] = 1'b1;
      else                 chain_busy_o[int'(l_ctx)*10 +: 10] = 10'h3ff;
    end
    for (int g = 0; g < 2; g++) begin
      if (group_busy[g]) begin
        if (block_q[g] < 6'd10) chain_busy_o[int'(ctx_q[g])*10 + int'(block_q[g][3:0])] = 1'b1;
        else                    chain_busy_o[int'(ctx_q[g])*10 +: 10] = 10'h3ff;
      end
    end
    for (int s = 0; s < SB_DEPTH; s++) begin
      if (sb_live[s]) begin
        if (sb_q[s].fragment.block_id < 6'd10)
          chain_busy_o[int'(sb_q[s].tag[0])*10 + int'(sb_q[s].fragment.block_id[3:0])] = 1'b1;
        else
          chain_busy_o[int'(sb_q[s].tag[0])*10 +: 10] = 10'h3ff;
      end
    end
  end

  // V4-24: Registered per-instance filled row count across live non-killed groups (0..128).
  // Pipelined by 1 cycle to sever any combinational path from supply_i.{cancel,stream,phase}
  // to the UCE supply arbiter (VME_Cluster_Scheduler_v0.1.md §3).
  logic [7:0] supply_filled_d, supply_filled_q;
  always_comb begin
    supply_filled_d = 8'd0;
    for (int g = 0; g < 2; g++) begin
      if (live_q[g] && !kill[g]) begin
        for (int s = 0; s < 2; s++) begin
          for (int r = 0; r < 32; r++) begin
            supply_filled_d = supply_filled_d + {7'd0, rows_q[g][s][r]};
          end
        end
      end
    end
  end
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) supply_filled_q <= 8'd0;
    else        supply_filled_q <= supply_filled_d;
  end
  assign supply_filled_o = supply_filled_q;
endmodule
`endif
