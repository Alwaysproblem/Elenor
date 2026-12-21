// vme_settle_tracker.sv — C048 real per-op settlement matching.
//
// The C044 lease must decrement accepted-unsettled only for a REAL completion
// of the op that E2 accepted, with the same owner identity. Aggregate engine
// "done" levels are never used. This module keeps a bounded per-Context table
// of the accepted VME tile-op tags (pushed at E2 with the accepted instruction's
// own rob_tag and Context generation) and clears exactly the entry whose tag
// and generation a real completion beat names. A completion with no accepted
// entry is a protocol fault (SETTLE_WITHOUT_ACCEPT), except for an exact echo
// of a confirmed isolation on CU. An accept with no free entry is an overflow
// fault and is never silently dropped.
//
// Ordering is irrelevant: each accepted op is found by exact tag+generation
// match, so out-of-order block completion cannot settle the wrong op.
`timescale 1ns/1ps
`ifdef CN_CU_MULTI
`define CN_CU_ISO_BARRIER
`elsif CN_CU_V4_EXEC
`define CN_CU_ISO_BARRIER
`endif
module vme_settle_tracker
  import vme_region_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = 2,
  parameter int unsigned ACCEPT_LANES  = 4,
  parameter int unsigned COMPLETE_LANES= 4,
  parameter int unsigned DEPTH         = 16,
  parameter int unsigned TAG_W         = 64,
  parameter int unsigned GEN_W         = 16,
  parameter int unsigned CTX_BITS      = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT),
  parameter int unsigned OUT_BITS      = (DEPTH <= 1) ? 1 : $clog2(DEPTH + 1),
  parameter int unsigned RV_RETIRE_LANES = 8
) (
  input  logic                              clk_i,
  input  logic                              rst_ni,

  // E2 accepted beats: only accepted TILE ops enter the table.
  input  logic [ACCEPT_LANES-1:0]           e2_accept_valid_i,
  input  logic [ACCEPT_LANES-1:0]           e2_accept_is_tile_i,
  input  logic [ACCEPT_LANES-1:0][CTX_BITS-1:0] e2_accept_ctx_i,
  input  logic [ACCEPT_LANES-1:0][GEN_W-1:0] e2_accept_gen_i,
  input  logic [ACCEPT_LANES-1:0][TAG_W-1:0] e2_accept_tag_i,
`ifdef CN_CU_MULTI
  // A VMERT from another physical instance is not a completion, even if it
  // accidentally carries an otherwise current parent tag.
  input logic [CONTEXT_COUNT-1:0][COMPLETE_LANES-1:0] route_i,
`endif
`ifdef CN_CU_ISO_BARRIER
  input logic [ACCEPT_LANES-1:0] drain_i,
  // Issuing is stopped, the owner's backend and all physical response
  // queues are drained. A canceled parent may no longer have a VMERT or
  // architectural retirement. Account for one such identity per edge.
  input logic [CONTEXT_COUNT-1:0] isolate_i,
  // Current non-wrapping Context generation, also valid outside isolation.
  input logic [CONTEXT_COUNT-1:0][GEN_W-1:0] isolate_gen_i,
  output logic [CONTEXT_COUNT-1:0] isolated_o,
  output logic [CONTEXT_COUNT-1:0][TAG_W-1:0] isolated_tag_o,
  output logic [CONTEXT_COUNT-1:0][4:0] late_delta_o,
`endif
`ifdef CN_CU_V4_EXEC
  input  logic [ACCEPT_LANES-1:0][31:0]  e2_txn_i,
  input  logic [CONTEXT_COUNT-1:0][31:0] query_txn_i,
  output logic [CONTEXT_COUNT-1:0]       chain_settled_o,
`endif

  // Real VME block completions (C046 per-block fnpexp valid + tag).
  input  logic [COMPLETE_LANES-1:0]         completion_valid_i,
  input  logic [COMPLETE_LANES-1:0][CTX_BITS-1:0] completion_ctx_i,
  input  logic [COMPLETE_LANES-1:0][GEN_W-1:0] completion_gen_i,
  input  logic [COMPLETE_LANES-1:0][TAG_W-1:0] completion_tag_i,
  // Architectural RVV retirement completion for ops that never reach vmeRt
  // (VTMV.V.T is excluded from vmeRt by zvt_ctrl). Match on the saved E2
  // tag's owner op_seq + gen, not on PC.
  input  logic [RV_RETIRE_LANES-1:0]           rvv_valid_i,
  input  logic [RV_RETIRE_LANES-1:0][CTX_BITS-1:0] rvv_ctx_i,
  input  logic [RV_RETIRE_LANES-1:0][GEN_W-1:0] rvv_gen_i,
  input  logic [RV_RETIRE_LANES-1:0][31:0]     rvv_op_seq_i,
  input  logic [RV_RETIRE_LANES-1:0]           rvv_is_vtmv_i,
  // Policy-rejected but E2-accepted tile ops (cancel path): settle exactly
  // the accepted entry named by the settlement tag, never a blanket clear.
  input  logic [ACCEPT_LANES-1:0]              reject_valid_i,
  input  logic [ACCEPT_LANES-1:0][CTX_BITS-1:0] reject_ctx_i,
  input  logic [ACCEPT_LANES-1:0][GEN_W-1:0]   reject_gen_i,
  input  logic [ACCEPT_LANES-1:0][TAG_W-1:0]   reject_tag_i,

  input  logic [CONTEXT_COUNT-1:0]          ctx_reset_i,

  // Settlement pulse/count to vme_region_lease.op_settle_*.
  output logic [CONTEXT_COUNT-1:0]          settle_valid_o,
  output logic [CONTEXT_COUNT-1:0][2:0]     settle_count_o,

  output logic [CONTEXT_COUNT-1:0][OUT_BITS-1:0] outstanding_o,
  output logic [CONTEXT_COUNT-1:0]          stale_completion_o,
  output logic [CONTEXT_COUNT-1:0]          overflow_o,
  output logic                              fault_o
);

  logic                 ent_valid [CONTEXT_COUNT][DEPTH];
  logic [TAG_W-1:0]     ent_tag   [CONTEXT_COUNT][DEPTH];
  logic [GEN_W-1:0]     ent_gen   [CONTEXT_COUNT][DEPTH];
`ifdef CN_CU_V4_EXEC
  logic [31:0]          ent_txn   [CONTEXT_COUNT][DEPTH];
`endif
`ifdef CN_CU_ISO_BARRIER
`ifdef CN_CU_MULTI
  logic [COMPLETE_LANES-1:0] ent_route [CONTEXT_COUNT][DEPTH];
  logic [COMPLETE_LANES-1:0] isolated_route_q [CONTEXT_COUNT][DEPTH];
`else
  logic ent_drain [CONTEXT_COUNT][DEPTH];
  logic isolated_drain_q [CONTEXT_COUNT][DEPTH];
`endif

  // A cancellation stops new E2s, so at most DEPTH parents can require
  // isolation. Keep that exact set across reuse, separate from live slots.
  // A later cancellation replaces the set on its first confirmed isolation;
  // older, no longer authenticated traffic then faults rather than settling.
  logic [CONTEXT_COUNT-1:0][DEPTH-1:0] isolated_valid_q;
  logic [CONTEXT_COUNT-1:0][GEN_W-1:0] isolated_gen_q;
  logic [CONTEXT_COUNT-1:0] advanced_q;
  logic [TAG_W-1:0] isolated_tag_q [CONTEXT_COUNT][DEPTH];
  logic bad_accept [CONTEXT_COUNT][ACCEPT_LANES];

  // Called only for a valid completion for c which did not settle a live
  // parent. VMERT carries a full tag on a physical lane; a drain returns
  // only (Context, generation, owner_op_seq) at architectural retirement.
  function automatic logic late_match(input int c, input int k);
    if (isolated_gen_q[c] > isolate_gen_i[c]) return 1'b0;
    if (isolated_gen_q[c] != isolate_gen_i[c] && !advanced_q[c] &&
        !(ctx_reset_i[c] && outstanding_o[c] == '0)) return 1'b0;
    if (k < COMPLETE_LANES) begin
      if (completion_gen_i[k] != isolated_gen_q[c]) return 1'b0;
      for (int i = 0; i < DEPTH; i++)
`ifdef CN_CU_MULTI
        if (isolated_valid_q[c][i] && isolated_route_q[c][i][k] &&
            completion_tag_i[k] == isolated_tag_q[c][i]) return 1'b1;
`else
        if (isolated_valid_q[c][i] && !isolated_drain_q[c][i] &&
            completion_tag_i[k] == isolated_tag_q[c][i]) return 1'b1;
`endif
    end else begin
      automatic int r = k - COMPLETE_LANES;
      if (rvv_gen_i[r] != isolated_gen_q[c]) return 1'b0;
      for (int i = 0; i < DEPTH; i++)
`ifdef CN_CU_MULTI
        if (isolated_valid_q[c][i] && !(|isolated_route_q[c][i]) &&
            rvv_op_seq_i[r] == isolated_tag_q[c][i][13 +: 32]) return 1'b1;
`else
        if (isolated_valid_q[c][i] && isolated_drain_q[c][i] &&
            rvv_op_seq_i[r] == isolated_tag_q[c][i][13 +: 32]) return 1'b1;
`endif
    end
    return 1'b0;
  endfunction
`endif

  // ---------------------------------------------------------------- insert
  // Combinational insertion slots, computed against the occupied set after
  // this cycle's matching clears, and honoring same-cycle earlier inserts.
  int                   ins_idx [CONTEXT_COUNT][ACCEPT_LANES];
  logic                 ins_ok  [CONTEXT_COUNT][ACCEPT_LANES];

  function automatic logic completion_for_ctx(input int c, input int k);
    if (k < COMPLETE_LANES)
      return completion_valid_i[k] && (int'(completion_ctx_i[k]) == c);
    else begin
      automatic int r = k - COMPLETE_LANES;
      return rvv_valid_i[r] && rvv_is_vtmv_i[r] && (int'(rvv_ctx_i[r]) == c);
    end
  endfunction

  // matching clear of an entry by completion lane k in context c
  function automatic logic completion_matches(
    input int c, input int idx, input int k
  );
    if (!completion_for_ctx(c, k)) return 1'b0;
    if (k < COMPLETE_LANES) begin
`ifdef CN_CU_MULTI
      if(!ent_route[c][idx][k]) return 1'b0;
`elsif CN_CU_V4_EXEC
      if(ent_drain[c][idx]) return 1'b0;
`endif
      return completion_tag_i[k] == ent_tag[c][idx] && completion_gen_i[k] == ent_gen[c][idx];
    end else begin : rvv_ret
      automatic int r;
      r = k - COMPLETE_LANES;
`ifdef CN_CU_MULTI
      if(|ent_route[c][idx]) return 1'b0;
`elsif CN_CU_V4_EXEC
      if(!ent_drain[c][idx]) return 1'b0;
`endif
      return (rvv_gen_i[r] == ent_gen[c][idx]) && (ent_tag[c][idx][13 +: 32] == rvv_op_seq_i[r]);
    end
  endfunction
  localparam int unsigned ALL_LANES = COMPLETE_LANES + RV_RETIRE_LANES;

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin : insert_calc
      automatic logic occ [DEPTH];
      for (int i = 0; i < DEPTH; i++) occ[i] = ent_valid[c][i];
      // apply this cycle's clears first
      for (int i = 0; i < DEPTH; i++) begin
        for (int k = 0; k < ALL_LANES; k++) begin
          if (completion_matches(c, i, k)) occ[i] = 1'b0;
        end
        for (int k = 0; k < ACCEPT_LANES; k++) begin
          if (reject_valid_i[k] && (32'(reject_ctx_i[k]) == c) &&
              ent_valid[c][i] && (reject_tag_i[k] == ent_tag[c][i]) &&
              (reject_gen_i[k] == ent_gen[c][i])) occ[i] = 1'b0;
        end
      end
      for (int l = 0; l < ACCEPT_LANES; l++) begin
        ins_ok[c][l]  = 1'b0;
        ins_idx[c][l] = DEPTH;
`ifdef CN_CU_ISO_BARRIER
        // No tag (including a drain's abbreviated key) can become live
        // again in the isolated generation. Both advance and a fresh
        // generation are required. Only drains use the zero return route.
        bad_accept[c][l] = ctx_reset_i[c] || isolate_i[c] ||
            e2_accept_gen_i[l] != isolate_gen_i[c] ||
`ifdef CN_CU_MULTI
            (!drain_i[l] && !$onehot(route_i[c])) ||
`endif
            ((|isolated_valid_q[c]) && (!advanced_q[c] || isolate_gen_i[c] <= isolated_gen_q[c]));
        if (bad_accept[c][l]) continue;
`endif
        if (e2_accept_valid_i[l] && e2_accept_is_tile_i[l] &&
            (32'(e2_accept_ctx_i[l]) == c)) begin
          for (int i = 0; i < DEPTH; i++) begin
            if (!occ[i] && (ins_idx[c][l] == DEPTH)) begin
              occ[i]        = 1'b1;
              ins_idx[c][l] = i;
              ins_ok[c][l]  = 1'b1;
            end
          end
        end
      end
    end
  end

  // ----------------------------------------------------------------- state
`ifdef CN_CU_V4_EXEC
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (query_txn_i[c] == 32'd0) begin
        chain_settled_o[c] = (outstanding_o[c] == '0);
      end else begin
        chain_settled_o[c] = 1'b1;
        for (int i = 0; i < DEPTH; i++) begin
          if (ent_valid[c][i] &&
              (ent_txn[c][i] == 32'd0 || ent_txn[c][i] == query_txn_i[c])) begin
            chain_settled_o[c] = 1'b0;
          end
        end
      end
    end
  end
`endif
  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      fault_o <= 1'b0;
`ifdef CN_CU_ISO_BARRIER
      isolated_o <= '0;
      isolated_tag_o <= '0;
      late_delta_o <= '0;
      isolated_valid_q <= '0;
      isolated_gen_q <= '0;
      advanced_q <= '0;
`endif
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        settle_valid_o[c]     <= 1'b0;
        settle_count_o[c]     <= '0;
        outstanding_o[c]      <= '0;
        stale_completion_o[c] <= 1'b0;
        overflow_o[c]         <= 1'b0;
        for (int i = 0; i < DEPTH; i++) begin
          ent_valid[c][i] <= 1'b0;
          ent_tag[c][i]   <= '0;
          ent_gen[c][i]   <= '0;
`ifdef CN_CU_V4_EXEC
          ent_txn[c][i]   <= '0;
`endif
        end
      end
    end else begin
      fault_o <= 1'b0;
`ifdef CN_CU_ISO_BARRIER
      isolated_o <= '0;
`endif
      for (int c = 0; c < CONTEXT_COUNT; c++) begin : ctx_state
        automatic logic [2:0] settled;
        automatic logic       stale;
`ifdef CN_CU_ISO_BARRIER
        automatic logic [4:0] late = '0;
`endif
        settled = 3'd0;
        stale   = 1'b0;

`ifndef CN_CU_ISO_BARRIER
        if (ctx_reset_i[c]) begin
          for (int i = 0; i < DEPTH; i++) ent_valid[c][i] <= 1'b0;
          outstanding_o[c]      <= '0;
          stale_completion_o[c] <= 1'b0;
          overflow_o[c]         <= 1'b0;
          settle_valid_o[c]     <= 1'b0;
          settle_count_o[c]     <= '0;
        end else
`endif
        begin
          // clear the exact accepted entry for each real completion; an
          // already-cleared index can never match a second completion.
          automatic logic clr [DEPTH];
`ifdef CN_CU_ISO_BARRIER
          // Advance is a reuse barrier, not a flush. Even on the barrier
          // edge, classify each completion and preserve any live debt.
          if (ctx_reset_i[c]) begin
            if (outstanding_o[c] != '0) fault_o <= 1'b1;
            else begin
              advanced_q[c] <= 1'b1;
              overflow_o[c] <= 1'b0;
            end
          end
`endif
          for (int i = 0; i < DEPTH; i++) clr[i] = 1'b0;
          for (int k = 0; k < ALL_LANES; k++) begin
            if (completion_for_ctx(c, k)) begin
              automatic logic matched;
              matched = 1'b0;
              for (int i = 0; i < DEPTH; i++) begin
                if (!matched && !clr[i] && ent_valid[c][i] && completion_matches(c, i, k)) begin
                  ent_valid[c][i] <= 1'b0;
                  clr[i] = 1'b1;
                  matched = 1'b1;
                end
              end
              if (matched) settled = (settled == 3'd7) ? 3'd7 : settled + 3'd1;
`ifdef CN_CU_ISO_BARRIER
              else if (late_match(c, k)) late = late + 5'd1;
`endif
              else begin
                stale = 1'b1;
                fault_o <= 1'b1;
              end
            end
          end

          // cancel-path policy rejects settle exactly the accepted entry the
          // settlement tag names; unmatched reject lanes are ignored.
          for (int k = 0; k < ACCEPT_LANES; k++) begin
            if (reject_valid_i[k] && (32'(reject_ctx_i[k]) == c)) begin
              automatic logic rmatched;
              rmatched = 1'b0;
              for (int i = 0; i < DEPTH; i++) begin
                if (!rmatched && !clr[i] && ent_valid[c][i] &&
                    (reject_tag_i[k] == ent_tag[c][i]) &&
                    (reject_gen_i[k] == ent_gen[c][i])) begin
                  ent_valid[c][i] <= 1'b0;
                  clr[i] = 1'b1;
                  rmatched = 1'b1;
                end
              end
              if (rmatched) settled = (settled == 3'd7) ? 3'd7 : settled + 3'd1;
            end
          end

`ifdef CN_CU_ISO_BARRIER
          late_delta_o[c] <= late;
          // The regular exact-tag completions above win races. Isolation
          // cannot acknowledge another generation or a fresh insertion.
          if (isolate_i[c]) begin
            automatic logic found = 1'b0;
            for (int i=0; i<DEPTH; i++) begin
              if (!found && ent_valid[c][i] && !clr[i] && ent_gen[c][i]==isolate_gen_i[c]) begin
                found = 1'b1;
                clr[i] = 1'b1;
                ent_valid[c][i] <= 1'b0;
                isolated_o[c] <= 1'b1;
                isolated_tag_o[c] <= ent_tag[c][i];
                isolated_valid_q[c] <= (isolated_gen_q[c] == ent_gen[c][i] ?
                    isolated_valid_q[c] : '0) | (DEPTH'(1) << i);
                isolated_gen_q[c] <= ent_gen[c][i];
                advanced_q[c] <= 1'b0;
                isolated_tag_q[c][i] <= ent_tag[c][i];
`ifdef CN_CU_MULTI
                isolated_route_q[c][i] <= ent_route[c][i];
`else
                isolated_drain_q[c][i] <= ent_drain[c][i];
`endif
                settled = (settled == 3'd7) ? 3'd7 : settled + 3'd1;
              end
            end
          end
`endif
          // insert this cycle's accepted tile ops
          for (int l = 0; l < ACCEPT_LANES; l++) begin
            if (e2_accept_valid_i[l] && e2_accept_is_tile_i[l] &&
                (32'(e2_accept_ctx_i[l]) == c)) begin
`ifdef CN_CU_ISO_BARRIER
              if (bad_accept[c][l]) fault_o <= 1'b1;
              else
`endif
              if (ins_ok[c][l]) begin
                ent_valid[c][ins_idx[c][l]] <= 1'b1;
                ent_tag[c][ins_idx[c][l]]   <= e2_accept_tag_i[l];
                ent_gen[c][ins_idx[c][l]]   <= e2_accept_gen_i[l];
`ifdef CN_CU_V4_EXEC
                ent_txn[c][ins_idx[c][l]]   <= e2_txn_i[l];
`endif
`ifdef CN_CU_MULTI
                ent_route[c][ins_idx[c][l]] <= drain_i[l] ? '0 : route_i[c];
`elsif CN_CU_V4_EXEC
                ent_drain[c][ins_idx[c][l]] <= drain_i[l];
`endif
              end else begin
                overflow_o[c] <= 1'b1;
                fault_o       <= 1'b1;
              end
            end
          end

          // outstanding after this cycle's clears+inserts
          begin : outstanding_calc
            automatic int used;
            used = 0;
            for (int i = 0; i < DEPTH; i++) begin
              automatic logic nv;
              nv = ent_valid[c][i];
              if (clr[i]) nv = 1'b0;
              for (int l = 0; l < ACCEPT_LANES; l++)
                if (ins_ok[c][l] && (ins_idx[c][l] == i)) nv = 1'b1;
              if (nv) used = used + 1;
            end
            outstanding_o[c] <= OUT_BITS'(used);
          end

          stale_completion_o[c] <= stale;
          settle_valid_o[c]     <= (settled != 3'd0);
          settle_count_o[c]     <= settled;
        end
      end
    end
  end

endmodule
`ifdef CN_CU_ISO_BARRIER
`undef CN_CU_ISO_BARRIER
`endif
