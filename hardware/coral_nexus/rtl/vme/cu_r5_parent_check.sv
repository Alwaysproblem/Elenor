// One monitor per Context. The issue controller supplies the open logical ordinals
// and either N1's sole chain or the transaction captured by the multi selector.
`timescale 1ns/1ps
`ifdef CN_CU_R5_EXEC
module cu_r5_parent_check import vme_policy_pkg::*; #(
  parameter bit MULTI=0,
  parameter bit V4_N1=0,
  parameter int LANES=4
)(
  input logic clk,rst_n,live_i,entry_i,
  input logic [15:0] generation_i,
  input logic [63:0] text_base_i,
  input logic [5:0] count_i,
  input logic [7:0][63:0] operations_i[32],
  input logic [9:0] active_i,
  input logic open_i, input logic [5:0] open_chain_i, parent_i,
  input logic [18:0][63:0] shape_i,
  input logic [4:0] selected_i,
`ifdef CN_CU_V4_EXEC
  input logic n1_live_lease_i,
  input logic n1_select_attempt_i,
  input logic [1:0] n1_open_i,
  input logic [1:0] n1_closing_i,
  input logic [1:0][5:0] n1_ord_i,
  input logic [1:0][31:0] n1_txn_i,
  output logic [LANES-1:0] n1_e2_valid_o,
  output logic [LANES-1:0] n1_e2_bank_o,
  output logic [LANES-1:0][5:0] n1_e2_chain_o,
  output logic [LANES-1:0][31:0] n1_e2_txn_o,
  output logic [LANES-1:0] n1_settle_bank_o,
  output logic [LANES-1:0][5:0] n1_settle_chain_o,
  output logic [LANES-1:0][31:0] n1_settle_txn_o,
  output logic [1:0] drained_banks_o,
  output logic [1:0] drain_started_banks_o,
`endif
  input logic [LANES-1:0] accept_i, valid_i, fire_i, tn_i, prev_vl_i,
  input logic [LANES-1:0][63:0] accept_tag_i, tag_i,
  input logic [LANES-1:0][31:0] accept_pc_i, pc_i, mtype_i, vtype_i, drain_i,
  input logic [LANES-1:0][3:0] accept_step_i, step_i, tile_i,
  input logic [LANES-1:0][7:0] vl_i,
  output logic [LANES-1:0] reject_o,
  output logic [LANES-1:0][31:0] slice_o,
  output logic [LANES-1:0][4:0] first_row_o,
  output logic [LANES-1:0][5:0] rows_o,
  output logic [LANES-1:0] paired_o,
  output logic drained_o
);
  `include "cu_r5_modes.svh"
  typedef struct packed {
    logic tail;
    logic [4:0] n;
    logic [15:0] row_mask;
    logic [31:0] k;
    logic [5:0] slice_k;
  } shape_t;
  typedef struct packed {
    logic seeded;
    logic drain_started;
    logic [3:0] mt;
    logic [31:0] consumed;
    logic [31:0] slice_index;
    logic [4:0] first_row;
    logic [15:0] rows;
  } progress_t;
  shape_t shape[10];
  progress_t progress[10];
  logic [9:0] tail;
  for(genvar c=0;c<10;c++) assign tail[c]=shape[c].tail;

`ifdef CN_CU_V4_EXEC
  if (V4_N1) begin : g_v4_n1
    logic [LANES-1:0] receipt;
    logic [LANES-1:0][63:0] expected_tag;
    logic [LANES-1:0][31:0] expected_pc;
    logic [LANES-1:0][3:0] expected_step;
    logic [LANES-1:0] expected_match;
    logic [LANES-1:0] expected_bank;
    logic [LANES-1:0][5:0] expected_chain;
    logic [LANES-1:0][31:0] expected_txn;
    logic [LANES-1:0] expected_fault;
    logic [2:0] mode_q;

    wire [LANES-1:0] e2_match_valid, e2_bank, e2_ambiguous, e2_unmatched, e2_select_fault;
    wire [LANES-1:0][5:0] e2_chain;
    wire [LANES-1:0][31:0] e2_txn;

    for (genvar l = 0; l < LANES; l++) begin : g_n1_e2
      wire e2_seed  = accept_step_i[l] == VME_OP_TILE_SEED;
      wire e2_mac   = accept_step_i[l] == VME_OP_TILE_MAC;
      wire e2_drain = accept_step_i[l] == VME_OP_TILE_DRAIN_MV;
      wire e2_parent = e2_seed || e2_mac || e2_drain;
      wire e2_pc_ok = accept_pc_i[l][1:0] == 2'b00 && 64'(accept_pc_i[l]) >= text_base_i;
      wire [63:0] e2_rel = 64'(accept_pc_i[l]) - text_base_i;
      logic [31:0] hit0_vec, hit1_vec;
      for (genvar j = 0; j < 32; j++) begin : g_e2_op
        wire [7:0][63:0] op = operations_i[j];
        wire step_ok = (j < int'(count_i)) &&
            op[1] == 64'(e2_seed) && op[2] == 64'(e2_mac) && op[3] == 64'(e2_drain) &&
            e2_rel >= op[4] && e2_rel < op[5];
        assign hit0_vec[j] = step_ok && op[0] == 64'(n1_ord_i[0]);
        assign hit1_vec[j] = step_ok && op[0] == 64'(n1_ord_i[1]);
      end
      cu_v4_n1_select_gate u_n1_gate (
        .live_lease_i(n1_live_lease_i),
        .pc_valid_i(accept_i[l] && e2_parent && e2_pc_ok),
        .select_attempt_i(n1_select_attempt_i),
        .open0_i(n1_open_i[0]),
        .open1_i(n1_open_i[1]),
        .closing0_i(n1_closing_i[0]),
        .closing1_i(n1_closing_i[1]),
        .ord0_i(n1_ord_i[0]),
        .ord1_i(n1_ord_i[1]),
        .txn0_i(n1_txn_i[0]),
        .txn1_i(n1_txn_i[1]),
        .hit0_i(|hit0_vec),
        .hit1_i(|hit1_vec),
        .match_valid_o(e2_match_valid[l]),
        .bank_o(e2_bank[l]),
        .chain_o(e2_chain[l]),
        .txn_o(e2_txn[l]),
        .ambiguous_o(e2_ambiguous[l]),
        .unmatched_o(e2_unmatched[l]),
        .select_fault_o(e2_select_fault[l])
      );
      assign n1_e2_valid_o[l] = accept_i[l] && e2_parent && e2_match_valid[l];
      assign n1_e2_bank_o[l]  = e2_bank[l];
      assign n1_e2_chain_o[l] = e2_chain[l];
      assign n1_e2_txn_o[l]   = e2_txn[l];
      assign n1_settle_bank_o[l]  = expected_bank[l];
      assign n1_settle_chain_o[l] = expected_chain[l];
      assign n1_settle_txn_o[l]   = expected_txn[l];
    end

    wire [3:0] idx0 = (n1_ord_i[0] < 6'd10) ? n1_ord_i[0][3:0] : 4'd0;
    wire [3:0] idx1 = (n1_ord_i[1] < 6'd10) ? n1_ord_i[1][3:0] : 4'd0;
    wire b0_live = n1_live_lease_i && n1_open_i[0] && !n1_closing_i[0] &&
                   n1_ord_i[0] < 6'd10 && active_i[idx0];
    wire b1_live = n1_live_lease_i && n1_open_i[1] && !n1_closing_i[1] &&
                   n1_ord_i[1] < 6'd10 && active_i[idx1];
    assign drained_banks_o[0] = b0_live && shape[idx0].row_mask != 16'd0 &&
                                progress[idx0].rows == shape[idx0].row_mask;
    assign drained_banks_o[1] = b1_live && shape[idx1].row_mask != 16'd0 &&
                                progress[idx1].rows == shape[idx1].row_mask;
    logic [1:0] e2_drain_hit;
    always_comb begin
      e2_drain_hit = 2'b00;
      for (int l = 0; l < LANES; l++) begin
        if (n1_e2_valid_o[l] && accept_step_i[l] == VME_OP_TILE_DRAIN_MV)
          e2_drain_hit[n1_e2_bank_o[l]] = 1'b1;
        if (receipt[l] && expected_step[l] == VME_OP_TILE_DRAIN_MV)
          e2_drain_hit[expected_bank[l]] = 1'b1;
      end
    end
    assign drain_started_banks_o[0] = b0_live &&
        (progress[idx0].drain_started || (|progress[idx0].rows) || e2_drain_hit[0]);
    assign drain_started_banks_o[1] = b1_live &&
        (progress[idx1].drain_started || (|progress[idx1].rows) || e2_drain_hit[1]);
    assign drained_o = drained_banks_o[0];

    wire [2:0] fold_mode[LANES];
    wire progress_t fold_prog0[LANES], fold_prog1[LANES];
    wire [LANES-1:0] fold_dirty0, fold_dirty1;

    for (genvar i = 0; i < LANES; i++) begin : g_settle_n1
      wire [2:0] prior_mode;
      wire progress_t prior0, prior1;
      wire prior_d0, prior_d1;
      logic [2:0] next_mode;
      progress_t after0, after1;
      logic next_d0, next_d1;
      if (i == 0) begin : g_first
        assign prior_mode = mode_q;
        assign prior0 = progress[idx0];
        assign prior1 = progress[idx1];
        assign prior_d0 = 1'b0;
        assign prior_d1 = 1'b0;
      end else begin : g_next
        assign prior_mode = g_settle_n1[i-1].next_mode;
        assign prior0 = g_settle_n1[i-1].after0;
        assign prior1 = g_settle_n1[i-1].after1;
        assign prior_d0 = g_settle_n1[i-1].next_d0;
        assign prior_d1 = g_settle_n1[i-1].next_d1;
      end

      wire lb = expected_bank[i];
      wire [5:0] lc = expected_chain[i];
      wire [3:0] lidx = (lc < 6'd10) ? lc[3:0] : 4'd0;
      wire lbound = expected_match[i] && !expected_fault[i] && n1_live_lease_i &&
                    n1_open_i[lb] && !n1_closing_i[lb] && n1_ord_i[lb] == lc &&
                    lc < 6'd10 && active_i[lidx];
      wire shape_t current = shape[lidx];
      wire progress_t prior = lb ? prior1 : prior0;
      wire progress_t other = lb ? prior0 : prior1;
      wire other_open = n1_open_i[!lb] && !n1_closing_i[!lb] && n1_ord_i[!lb] < 6'd10;
      wire [3:0] other_idx = (n1_ord_i[!lb] < 6'd10) ? n1_ord_i[!lb][3:0] : 4'd0;
      wire sibling_partial_drain = other_open && (other.rows != 16'd0) &&
                                   (other.rows != shape[other_idx].row_mask);
      wire drain_allowed = !sibling_partial_drain;

      wire seed = step_i[i] == VME_OP_TILE_SEED;
      wire mac = step_i[i] == VME_OP_TILE_MAC;
      wire drain = step_i[i] == VME_OP_TILE_DRAIN_MV;
      wire parent = seed || mac || drain;
      wire [2:0] observed = cu_r5_mode(mtype_i[i], vtype_i[i]);
      wire tail_mode = observed == R5_TAIL_K || observed == R5_TAIL_FP;
      wire authority, paired;
      cu_r5_mode_gate gate (
        .tail_i(current.tail), .mac_i(mac),
        .ref_fp_i(observed == R5_FP), .ref_tk1_i(observed == R5_TK1), .ref_tk2_i(observed == R5_TK2),
        .tail_fp_i(observed == R5_TAIL_FP), .tail_tk1_i(observed == R5_TAIL_K),
        .allow_o(authority), .two_o(paired)
      );
      wire [63:0] rel = 64'(pc_i[i]) - text_base_i;
      logic [31:0] permits;
      for (genvar j = 0; j < 32; j++) begin : g_permit
        wire [7:0][63:0] op = operations_i[j];
        assign permits[j] = j < int'(count_i) &&
            op[0] == 64'(lc) && op[1] == 64'(seed) && op[2] == 64'(mac) && op[3] == 64'(drain) &&
            rel >= op[4] && rel < op[5] && op[6] == 64'(mtype_i[i]) && op[7] == 64'(vtype_i[i]);
      end

      wire [31:0] remaining = current.k - prior.consumed + 32'(prior.first_row);
      wire [5:0] advance = 6'(prior.first_row) + (paired ? 6'd2 : 6'd1);
      assign rows_o[i] = remaining < 32'(current.slice_k) ? remaining[5:0] : current.slice_k;
      assign slice_o[i] = prior.slice_index;
      assign first_row_o[i] = prior.first_row;
      assign paired_o[i] = paired;
      wire overrun = mac && current.slice_k != 0 && advance > rows_o[i];
      wire [32:0] next_k = {1'b0, prior.consumed} + (paired ? 33'd2 : 33'd1);
      wire [15:0] row_bit = 16'd1 << drain_i[i][3:0];
      wire tag_match = receipt[i] && expected_match[i] && !expected_fault[i] &&
          expected_tag[i] == tag_i[i] && tag_i[i][60:45] == generation_i &&
          expected_step[i] == step_i[i] && expected_pc[i] == pc_i[i];
      wire sequence_ok = seed ? !prior.seeded : prior.seeded && prior.mt == tile_i[i] &&
          (mac ? prior.rows == 0 && next_k <= {1'b0, current.k} :
           drain_allowed && prior.consumed == current.k && (drain_i[i] & 32'h87ff_fff0) == 0 &&
           drain_i[i][30:27] == tile_i[i] && |(current.row_mask & row_bit) && !(|(prior.rows & row_bit)));
      wire parent_ok = lbound && tag_match && !n1_select_attempt_i && $onehot(permits) &&
          authority && prior_mode == observed &&
          pc_i[i][1:0] == 0 && 64'(pc_i[i]) >= text_base_i && tile_i[i][1:0] == 0 && sequence_ok &&
          vl_i[i] == (mac ? 8'(current.n) : 8'd16);
      wire config_op = step_i[i] == VME_OP_MSET || step_i[i] == VME_OP_MSET_DIM;
      wire family_live = |(active_i & (tail_mode ? tail : ~tail));
      wire config_ok = family_live && observed != R5_NONE &&
          (step_i[i] == VME_OP_MSET_DIM ? (tn_i[i] && observed == prior_mode &&
            (!prev_vl_i[i] || cu_r5_transition(prior_mode, observed))) : cu_r5_transition(prior_mode, observed));
      assign reject_o[i] = valid_i[i] && ((parent && (!parent_ok || overrun)) || (config_op && !config_ok));

      always_comb begin
        automatic progress_t upd;
        next_mode = prior_mode;
        after0 = prior0;
        after1 = prior1;
        next_d0 = prior_d0;
        next_d1 = prior_d1;
        upd = prior;
        if (valid_i[i] && !reject_o[i]) begin
          if (config_op) next_mode = observed;
          if (step_i[i] == VME_OP_VSET && prior_mode != R5_NONE) next_mode = R5_CLEAR;
          if (parent && lbound) begin
            if (seed) begin upd.seeded = 1'b1; upd.mt = tile_i[i]; end
            if (mac) begin
              upd.consumed = next_k[31:0];
              if (current.slice_k != 0) begin
                if (advance == rows_o[i]) begin
                  upd.first_row = 5'd0;
                  upd.slice_index = prior.slice_index + 32'd1;
                end else upd.first_row = advance[4:0];
              end
            end
            if (drain) begin
              upd.rows = prior.rows | row_bit;
              upd.drain_started = 1'b1;
            end
            if (lb) begin after1 = upd; next_d1 = 1'b1; end
            else    begin after0 = upd; next_d0 = 1'b1; end
          end
        end
      end
      assign fold_mode[i] = next_mode;
      assign fold_prog0[i] = after0;
      assign fold_prog1[i] = after1;
      assign fold_dirty0[i] = next_d0;
      assign fold_dirty1[i] = next_d1;
    end

    always_ff @(posedge clk) begin
      if (!rst_n || !live_i || entry_i) begin
        mode_q <= R5_NONE;
        receipt <= '0;
        expected_match <= '0;
        expected_bank <= '0;
        expected_chain <= '0;
        expected_txn <= '0;
        expected_fault <= '0;
        for (int c = 0; c < 10; c++) begin shape[c] <= '0; progress[c] <= '0; end
      end else begin
        receipt <= accept_i;
        for (int i = 0; i < LANES; i++) begin
          if (accept_i[i]) begin
            expected_pc[i]    <= accept_pc_i[i];
            expected_tag[i]   <= accept_tag_i[i];
            expected_step[i]  <= accept_step_i[i];
            expected_match[i] <= e2_match_valid[i];
            expected_bank[i]  <= e2_bank[i];
            expected_chain[i] <= e2_chain[i];
            expected_txn[i]   <= e2_txn[i];
            expected_fault[i] <= e2_ambiguous[i] || e2_unmatched[i] || e2_select_fault[i];
          end
          if (valid_i[i] && fire_i[i] && !reject_o[i]) begin
            mode_q <= fold_mode[i];
            if (fold_dirty0[i] && b0_live) progress[idx0] <= fold_prog0[i];
            if (fold_dirty1[i] && b1_live) progress[idx1] <= fold_prog1[i];
          end
        end
        if (open_i && open_chain_i < 10) begin
          shape[open_chain_i[3:0]] <= '{tail:shape_i[2][0], n:shape_i[4][4:0],
              row_mask:shape_i[6][15:0], k:shape_i[5][31:0], slice_k:shape_i[8][5:0]};
          progress[open_chain_i[3:0]] <= '0;
        end
      end
    end
  end else begin : g_legacy
    assign n1_e2_valid_o = '0;
    assign n1_e2_bank_o = '0;
    assign n1_e2_chain_o = '0;
    assign n1_e2_txn_o = '0;
    assign n1_settle_bank_o = '0;
    assign n1_settle_chain_o = '0;
    assign n1_settle_txn_o = '0;
    assign drained_banks_o = '0;
    assign drain_started_banks_o = '0;
`endif
  wire [3:0] index=parent_i<10 ? parent_i[3:0] : 4'd0;
  wire bound=parent_i<10 && active_i[index];
  wire shape_t current=shape[index];
  assign drained_o=bound && current.row_mask!=0 && progress[index].rows==current.row_mask;

  // The actual rs1 and configuration settle one beat after E2. The selector's
  // logical ordinal cannot authorize a different, replayed or unaccepted parent.
  logic [LANES-1:0] receipt;
  logic [LANES-1:0][63:0] expected_tag;
  logic [LANES-1:0][31:0] expected_pc;
  logic [LANES-1:0][3:0] expected_step;
  logic [LANES-1:0][5:0] expected_chain;
  logic [2:0] mode_q;
  wire [2:0] fold_mode[LANES];
  wire progress_t fold_progress[LANES];
  for(genvar i=0;i<LANES;i++) begin : g_settle
    wire [2:0] prior_mode;
    wire progress_t prior;
    logic [2:0] next_mode;
    progress_t after_lane;
    if(i==0) begin : g_first
      assign prior_mode=mode_q;
      assign prior=progress[index];
    end else begin : g_next
      assign prior_mode=g_settle[i-1].next_mode;
      assign prior=g_settle[i-1].after_lane;
    end
    wire seed=step_i[i]==VME_OP_TILE_SEED;
    wire mac=step_i[i]==VME_OP_TILE_MAC;
    wire drain=step_i[i]==VME_OP_TILE_DRAIN_MV;
    wire parent=seed || mac || drain;
    wire [2:0] observed=cu_r5_mode(mtype_i[i],vtype_i[i]);
    wire tail_mode=observed==R5_TAIL_K || observed==R5_TAIL_FP;
    wire authority,paired;
    cu_r5_mode_gate gate(.tail_i(current.tail),.mac_i(mac),
      .ref_fp_i(observed==R5_FP),.ref_tk1_i(observed==R5_TK1),.ref_tk2_i(observed==R5_TK2),
      .tail_fp_i(observed==R5_TAIL_FP),.tail_tk1_i(observed==R5_TAIL_K),
      .allow_o(authority),.two_o(paired));
    wire [63:0] rel=64'(pc_i[i])-text_base_i;
    logic [31:0] permits;
    for(genvar j=0;j<32;j++) begin : g_permit
      wire [7:0][63:0] op=operations_i[j];
      assign permits[j]=j<int'(count_i) && (!MULTI || selected_i==5'(j)) &&
          op[0]==64'(parent_i) && op[1]==64'(seed) && op[2]==64'(mac) && op[3]==64'(drain) &&
          rel>=op[4] && rel<op[5] && op[6]==64'(mtype_i[i]) && op[7]==64'(vtype_i[i]);
    end
    // Project the ordered prefix into the accepted MAC. Keep the slice
    // cursor separate from total K and never split a TK2 across groups.
    wire [31:0] remaining=current.k-prior.consumed+32'(prior.first_row);
    wire [5:0] advance=6'(prior.first_row)+(paired ? 6'd2 : 6'd1);
    assign rows_o[i]=remaining<32'(current.slice_k) ? remaining[5:0] : current.slice_k;
    assign slice_o[i]=prior.slice_index;
    assign first_row_o[i]=prior.first_row;
    assign paired_o[i]=paired;
    wire overrun=mac && current.slice_k!=0 && advance>rows_o[i];
    wire [32:0] next_k={1'b0,prior.consumed}+(paired ? 33'd2 : 33'd1);
    wire [15:0] row_bit=16'd1 << drain_i[i][3:0];
    wire tag_match=receipt[i] && expected_tag[i]==tag_i[i] && tag_i[i][60:45]==generation_i &&
        expected_step[i]==step_i[i] && expected_pc[i]==pc_i[i] && expected_chain[i]==parent_i;
    wire sequence_ok=seed ? !prior.seeded : prior.seeded && prior.mt==tile_i[i] &&
        (mac ? prior.rows==0 && next_k<={1'b0,current.k} :
         prior.consumed==current.k && (drain_i[i] & 32'h87ff_fff0)==0 &&
         drain_i[i][30:27]==tile_i[i] && |(current.row_mask & row_bit) && !(|(prior.rows & row_bit)));
    // The FP32 transport is a whole physical row. MAC TN and the subsequent
    // narrowing/store VL, not this transport width, determine effective columns.
    wire parent_ok=bound && tag_match && $onehot(permits) && authority && prior_mode==observed &&
        pc_i[i][1:0]==0 && 64'(pc_i[i])>=text_base_i && tile_i[i][1:0]==0 && sequence_ok &&
        vl_i[i]==(mac ? 8'(current.n) : 8'd16);
    wire config_op=step_i[i]==VME_OP_MSET || step_i[i]==VME_OP_MSET_DIM;
    wire family_live=|(active_i & (tail_mode ? tail : ~tail));
    wire config_ok=family_live && observed!=R5_NONE &&
        (step_i[i]==VME_OP_MSET_DIM ? (tn_i[i] && observed==prior_mode &&
          (!prev_vl_i[i] || cu_r5_transition(prior_mode,observed))) : cu_r5_transition(prior_mode,observed));
    assign reject_o[i]=valid_i[i] && ((parent && (!parent_ok || overrun)) || (config_op && !config_ok));
    // Fold the ordered prefix: a later lane sees an earlier same-beat MSET.
    // Only fired non-rejected lanes commit below, avoiding a fire/reject ready loop.
    always_comb begin
      next_mode=prior_mode;
      after_lane=prior;
      if(valid_i[i] && !reject_o[i]) begin
        if(config_op) next_mode=observed;
        if(step_i[i]==VME_OP_VSET && prior_mode!=R5_NONE) next_mode=R5_CLEAR;
        if(seed) begin after_lane.seeded=1;after_lane.mt=tile_i[i];end
        if(mac) begin
          after_lane.consumed=next_k[31:0];
          if(current.slice_k!=0) begin
            if(advance==rows_o[i]) begin
              after_lane.first_row=0;
              after_lane.slice_index=prior.slice_index+1;
            end else after_lane.first_row=advance[4:0];
          end
        end
        if(drain) after_lane.rows=prior.rows | row_bit;
      end
    end
    assign fold_mode[i]=next_mode;
    assign fold_progress[i]=after_lane;
  end
  always_ff @(posedge clk) begin
    if(!rst_n || !live_i || entry_i) begin
      mode_q<=R5_NONE;receipt<='0;
      for(int c=0;c<10;c++) begin shape[c]<='0;progress[c]<='0;end
    end else begin
      receipt<=accept_i;
      for(int i=0;i<LANES;i++) begin
        if(accept_i[i]) begin
          expected_pc[i]<=accept_pc_i[i];expected_tag[i]<=accept_tag_i[i];
          expected_step[i]<=accept_step_i[i];expected_chain[i]<=parent_i;
        end
        if(valid_i[i] && fire_i[i] && !reject_o[i]) begin
          mode_q<=fold_mode[i];
          if(bound) progress[index]<=fold_progress[i];
        end
      end
      if(open_i && open_chain_i<10) begin
        shape[open_chain_i[3:0]]<='{tail:shape_i[2][0],n:shape_i[4][4:0],
            row_mask:shape_i[6][15:0],k:shape_i[5][31:0],slice_k:shape_i[8][5:0]};
        progress[open_chain_i[3:0]]<='0;
      end
    end
  end
`ifdef CN_CU_V4_EXEC
  end
`endif
endmodule
`endif
