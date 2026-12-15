// Each accepted static input MOVE reserves one of two L1 halves per side.
// The last distinct 32 B read transfers ownership to W3, not to the PE:
// W3 independently holds the operand group through its final MAC consumer.
`timescale 1ns/1ps
module cu_operand_ingress (
  input logic clk, rst_n,
  input logic [1:0] live_i, entry_i, cancel_i, stream_i,
  input logic [1:0][15:0] generation_i,
  input logic [1:0][63:0] phase_i,
  input logic [1:0][1:0][3:0] mapping_i,
  input logic offer_i, accepted_i, ctx_i, slot_i, group_i, side_i,
  input logic [5:0] block_i,
  input logic [31:0] move_txn_i, base_i,
  input logic [4:0] event_i,
  input logic [1:0][31:0] consumed_i,
  output logic allow_o,

  // The single outstanding vector bridge supplies the held request address.
  // vec_match_i checks the full response owner, successful status and mask.
  input logic vec_valid_i, vec_ctx_i, vec_match_i,
  input logic [15:0] vec_gen_i,
  input logic [31:0] vec_addr_i, vec_seq_i,
  input logic [255:0] vec_data_i,
  output logic stall_o, fault_o,
  output logic [1:0] busy_o,

  output logic [3:0] fill_route_o,
  input logic fill_ready_i,
  output logic fill_ctx_o,
  output logic [15:0] fill_gen_o,
  output logic [63:0] fill_phase_o,
  output logic [31:0] fill_txn_o, fill_seq_o,
  output logic [5:0] fill_block_o,
  output logic fill_group_o, fill_side_o,
  output logic [4:0] fill_row_o,
  output logic [255:0] fill_data_o
);
  typedef struct packed {
    logic [63:0] phase_id;
    logic [3:0] route;
  } lease_t;
  typedef struct packed {
    logic [31:0] base, txn;
    logic [15:0] generation;
    logic [4:0] event_id;
    logic [5:0] block_id;
    logic slot, group_id;
    lease_t lease;
    logic [31:0] rows;
  } half_t;
  // The high index bit is the side. The low bit is a free reservation,
  // independent of both the L1 address and the destination operand group.
  logic [1:0][3:0] valid;
  half_t halves[2][4];
  lease_t grant[2][2];
  wire [1:0] current={2{rst_n}} & live_i & stream_i & ~(entry_i | cancel_i);
  for(genvar c=0;c<2;c++) begin : g_owner
    assign busy_o[c]=|valid[c];
    for(genvar s=0;s<2;s++) begin : g_slot
      // Phase ID alone survives release; only the actual mapping confers authority.
      assign grant[c][s]=phase_i[c]!=0 && $onehot(mapping_i[c][s]) ?
                          {phase_i[c],mapping_i[c][s]} : '0;
    end
  end

  // Compare against both sides, including partial overlap. Never recycle on
  // the edge accepting the old final row, nor borrow its WAIT incarnation.
  wire [1:0] used=side_i ? valid[ctx_i][3:2] : valid[ctx_i][1:0];
  wire [1:0] free_index={side_i,used[0]};
  wire range_ok=base_i[4:0]==0 && base_i<=32'hffff_fc00;
  logic [3:0] conflict, same_event, hit;
  for(genvar h=0;h<4;h++) begin : g_compare
    wire [31:0] old_base=halves[ctx_i][h].base;
    wire [31:0] read_base=halves[vec_ctx_i][h].base;
    assign conflict[h]=valid[ctx_i][h] && {1'b0,base_i}<{1'b0,old_base}+33'd1024 &&
                        {1'b0,old_base}<{1'b0,base_i}+33'd1024;
    assign same_event[h]=valid[ctx_i][h] && halves[ctx_i][h].event_id==event_i;
    assign hit[h]=valid[vec_ctx_i][h] && vec_addr_i>=read_base &&
                  {1'b0,vec_addr_i}<{1'b0,read_base}+33'd1024;
  end
  wire overlap=|conflict;
  assign allow_o=!offer_i || (current[ctx_i] && range_ok && !overlap && !(|same_event) && !(&used));
  wire allocate=offer_i && allow_o && accepted_i;

  // Non-operand reads (including later RVV postprocessing) bypass this path.
  // An invalid hit must drain as an error, not block W4 or change the bitmap.
  wire [1:0] read_index={|hit[3:2],hit[1] || hit[3]};
  half_t selected;
  lease_t active, bound;
  assign selected=halves[vec_ctx_i][read_index];
  assign active=grant[vec_ctx_i][selected.slot];
  assign bound=selected.lease.route!=0 ? selected.lease : active;
  assign fill_ctx_o=vec_ctx_i;
  assign fill_gen_o=selected.generation;
  assign fill_phase_o=bound.phase_id;
  assign fill_txn_o=selected.txn;
  assign fill_seq_o=vec_seq_i;
  assign fill_block_o=selected.block_id;
  assign fill_group_o=selected.group_id;
  assign fill_side_o=read_index[1];
  assign fill_row_o=vec_addr_i[9:5]-selected.base[9:5];
  assign fill_data_o=vec_data_i;
  wire covered=vec_valid_i && current[vec_ctx_i] && |hit;
  wire authorized=$onehot(hit) && vec_match_i && vec_addr_i[4:0]==0 &&
                  vec_gen_i==selected.generation && vec_gen_i==generation_i[vec_ctx_i] &&
                  active.route!=0 && active==bound && consumed_i[vec_ctx_i][selected.event_id] &&
                  !selected.rows[fill_row_o];
  assign fault_o=(covered && !authorized) || (offer_i && current[ctx_i] && !range_ok);
  assign fill_route_o=covered && authorized ? bound.route : '0;
  assign stall_o=|fill_route_o && !fill_ready_i;
  wire fill_fire=|fill_route_o && fill_ready_i;
  wire [31:0] rows_after=selected.rows | (32'b1 << fill_row_o);
  wire half_release=fill_fire && (&rows_after);

  for(genvar c=0;c<2;c++) begin : g_context
    for(genvar h=0;h<4;h++) begin : g_half
      always_ff @(posedge clk) begin
        if(!current[c]) valid[c][h]<=0;
        else if(allocate && ctx_i==1'(c) && free_index==2'(h)) begin
          valid[c][h]<=1;
          halves[c][h]<='{base:base_i,txn:move_txn_i,generation:generation_i[c],
            event_id:event_i,block_id:block_i,slot:slot_i,group_id:group_i,
            lease:grant[c][slot_i],rows:'0};
        end else if(fill_fire && vec_ctx_i==1'(c) && hit[h]) begin
          // A MOVE may precede its grant. Bind a pre-grant half on its
          // first accepted read, using the phase group's latched mapping.
          if(halves[c][h].lease.route==0) halves[c][h].lease<=bound;
          halves[c][h].rows<=rows_after;
          if(half_release) valid[c][h]<=0;
        end
      end
    end
  end
endmodule

`ifdef CN_CU_R5_EXEC
`include "cu_r5_slice.svh"
module cu_r5_operand_ingress import cu_r5_slice_pkg::*; (
  input logic clk, rst_n,
  input logic [1:0] live_i, entry_i, cancel_i, stream_i,
  input logic [1:0][15:0] generation_i,
  input logic [1:0][63:0] phase_i,
  input logic [1:0][5:0] phase_ordinal_i,
  input logic [1:0][1:0][3:0] mapping_i,
  input source_t sources_i[2][10],
  input logic [1:0][9:0][63:0] incarnation_i,
  input logic [31:0] frame_base_i,
  input logic [1:0] frame_valid_i,
  input logic [1:0][63:0] frame_gen_i, frame_size_i,
  // [Context][0] scalar: address of byte 0, low 1/2/4 enables (may cross
  // a line). [Context][1] vector: aligned bus line, exact DBus enables.
  input logic [1:0][1:0] store_valid_i,
  input logic [1:0][1:0][15:0] store_gen_i,
  input logic [1:0][1:0][31:0] store_addr_i, store_mask_i,
  output logic [1:0][1:0] store_hold_o,
  input logic [1:0][63:0] text_base_i,
  input logic offer_i, accepted_i, ctx_i,
  input logic [31:0] move_txn_i, base_i, length_i, move_pc_i,
  input logic [4:0] event_i,
  input logic [1:0][31:0] consumed_i,
  output logic allow_o,
  input logic req_fire_i, req_ctx_i,
  input logic [15:0] req_gen_i,
  input logic [31:0] req_addr_i, req_pc_i, req_mask_i, req_seq_i,
  input logic [7:0] req_sub_i,
  input logic rsp_valid_i, rsp_ctx_i, rsp_match_i,
  input logic [15:0] rsp_gen_i,
  input logic [31:0] rsp_seq_i, rsp_mask_i,
  input logic [7:0] rsp_sub_i,
  input logic [255:0] rsp_data_i,
  output logic stall_o, fault_o,
  output logic [1:0] busy_o,
  output fill_t fill_o,
  input logic fill_ready_i
);
  localparam int MAX_CHAINS = 10;
  localparam int MAX_CONSUMERS = MAX_CHAINS * 2;
  // A waited MOVE can remain pinned past W6 retirement, up to one per
  // local event. Index by that event; the held transaction prevents ABA.
  localparam int MAX_MOVES = 32;
  localparam int MOVE_IDX_W = $clog2(MAX_MOVES);

  localparam logic [1:0] KIND_NONE    = 2'd0;
  localparam logic [1:0] KIND_BYPASS  = 2'd1;
  localparam logic [1:0] KIND_PRELOAD = 2'd2;
  localparam logic [1:0] KIND_FAULT   = 2'd3;

  typedef struct packed {
    logic valid;
    logic [31:0] base;
    logic [32:0] end_addr;
    logic [31:0] txn;
    logic [15:0] gen;
    logic [5:0] phase_ord;
    logic [MAX_CONSUMERS-1:0] consumers;
    logic [36:0] rem_rows;
  } move_lock_t;

  // Finite sliding 2-slice window per (context, chain, side): at most two
  // consecutive slices (group 0 and group 1) may be filling simultaneously.
  typedef struct packed {
    logic active;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [31:0] base_slice;
    logic [31:0] rows_bm0;
    logic [31:0] rows_bm1;
  } cons_state_t;

  // Single globally outstanding vector bridge read (B_LAUNCH -> B_WAIT).
  typedef struct packed {
    logic [1:0] kind;
    logic draining;
    logic ctx;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [3:0] route;
    logic [3:0] chain;
    logic slot;
    logic side;
    logic [31:0] slice_index;
    logic [5:0] slice_rows;
    logic [4:0] row_index;
    logic [5:0] bytes;
    logic [31:0] row_addr;
    logic [5:0] n0;
    logic [5:0] n1;
    logic is_split;
    logic is_line1;
    logic [MOVE_IDX_W-1:0] move_idx;
    logic [31:0] move_txn;
    logic [31:0] seq, pc;
    logic [7:0] sub;
    logic [31:0] req_mask;
  } inflight_t;

  // Per-context assembly buffer for a single split 2-line VLE row (<= 32 B).
  typedef struct packed {
    logic valid;
    logic has_hi;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [3:0] route;
    logic [3:0] chain;
    logic slot;
    logic side;
    logic [31:0] slice_index;
    logic [4:0] row_index;
    logic [MOVE_IDX_W-1:0] move_idx;
    logic [31:0] move_txn;
    logic [31:0] seq, pc;
    logic [255:0] data;
  } partial_t;

  function automatic logic [5:0] slice_row_count(
    input logic [31:0] k_total,
    input logic [5:0] slice_k,
    input logic [31:0] slice_idx
  );
    logic [63:0] start_k;
    logic [63:0] rem_k;
    start_k = {32'd0, slice_idx} * {58'd0, slice_k};
    if (start_k >= {32'd0, k_total}) return 6'd0;
    rem_k = {32'd0, k_total} - start_k;
    return (rem_k < {58'd0, slice_k}) ? rem_k[5:0] : slice_k;
  endfunction

  function automatic logic [31:0] slice_complete_mask(
    input logic [31:0] k_total, input logic [5:0] slice_k, input logic [31:0] slice_idx
  );
    logic [5:0] rows;
    rows = slice_row_count(k_total, slice_k, slice_idx);
    return (32'd1 << rows) - 32'd1;
  endfunction
  function automatic logic [255:0] low_bytes_mask(input logic [5:0] nbytes);
    logic [255:0] m;
    m = '0;
    for (int b = 0; b < 32; b++) begin
      if (b < int'(nbytes)) m[b*8+:8] = 8'hff;
    end
    return m;
  endfunction

  // source.valid is asserted only after full-width slot validation, including
  // K, stride, span, grant ordinal, view and PC bounds. For each MOVE endpoint
  // count complete rows to its left; a cut through a row is not a producer.
  typedef struct packed { logic cut; logic [31:0] rows; } boundary_t;
  function automatic boundary_t boundary(
    input logic [32:0] addr, start, input side_t sd, input logic [31:0] k
  );
    logic [32:0] delta, q, r;
    if (addr <= start) return '0;
    delta = addr - start;
    q = delta / {1'b0,sd.stride};
    if (q >= {1'b0,k}) return '{cut:1'b0,rows:k};
    r = delta % {1'b0,sd.stride};
    return '{cut:(r != 0 && r < 33'(sd.bytes)), rows:q[31:0]+32'(r >= 33'(sd.bytes))};
  endfunction

  move_lock_t moves[2][MAX_MOVES];
  cons_state_t cons[2][MAX_CHAINS][2];
  inflight_t inflight;
  partial_t partial[2];

  // W1 pins one disjoint placement per Context. All locks in a Context
  // share this entry receipt: neither a changed live generation alone nor
  // a repeated entry for the canceled owner authorizes the old bytes.
  logic [1:0][15:0] entry_gen;
  logic [1:0][63:0] entry_arena;
  logic [1:0][32:0] frame_end;
  logic [1:0] armed, current, read_pending, draining;
  wire [1:0] ctx_active = {2{rst_n}} & live_i & ~(entry_i | cancel_i);
  for (genvar c=0;c<2;c++) begin : g_placement
    wire fresh = frame_gen_i[c]!=0 && frame_gen_i[c][63:32]==0 &&
        (entry_arena[c]==0 || (generation_i[c]!=entry_gen[c] && frame_gen_i[c]!=entry_arena[c]));
    always_ff @(posedge clk) begin
      if (!rst_n) begin
        armed[c]<=0;
        entry_gen[c]<='0;
        entry_arena[c]<='0;
      end else if (cancel_i[c]) armed[c]<=0;
      else if (entry_i[c]) begin
        armed[c]<=fresh;
        if (fresh) begin
          entry_gen[c]<=generation_i[c];
          entry_arena[c]<=frame_gen_i[c];
        end
      end
    end
    assign frame_end[c]={1'b0,frame_base_i}+{1'b0,frame_size_i[c][31:0]};
    assign current[c]=ctx_active[c] && stream_i[c] && armed[c] && frame_valid_i[c] &&
        entry_gen[c]==generation_i[c] && entry_arena[c]==frame_gen_i[c] &&
        frame_size_i[c][63:32]==0 && frame_size_i[c]!=0 && frame_end[c]<=33'h1_0000_0000;
    assign read_pending[c]=inflight.kind==KIND_PRELOAD && inflight.ctx==1'(c);
    assign draining[c]=read_pending[c] && (inflight.draining || !current[c]);
  end

  // Context liveness & busy reporting (contexts are strictly independent).
  logic [1:0][MAX_MOVES-1:0] move_live;
  for (genvar c = 0; c < 2; c++) begin : g_busy
    for (genvar m = 0; m < MAX_MOVES; m++) begin : g_mv_live
      assign move_live[c][m] = current[c] && moves[c][m].valid && (moves[c][m].gen == generation_i[c]);
    end
    assign busy_o[c] = (|move_live[c]) ||
                       read_pending[c] ||
                       (current[c] && partial[c].valid && partial[c].gen == generation_i[c]);
  end

  // Match covered rows independently per consumer. No event edge chooses a reader.
  wire [32:0] offer_start = {1'b0, base_i};
  wire [32:0] offer_end = {1'b0, base_i} + {1'b0, length_i};
  wire move_range_ok = length_i != 0 && base_i >= frame_base_i && offer_end <= frame_end[ctx_i];

  // Project a half-open interval onto the offered byte lanes. Keep the
  // carry even for an unaligned scalar straddling the top of address space.
  function automatic logic [31:0] lanes_in(
    input logic [31:0] addr, input logic [32:0] lo, hi
  );
    logic [32:0] first, limit;
    first={1'b0,addr};
    limit=first+33'd32;
    if (limit<=lo || first>=hi) return '0;
    return (first>=lo ? '1 : 32'hffff_ffff << 5'(lo-first)) &
           (limit<=hi ? '1 : 32'hffff_ffff >> 5'(limit-hi));
  endfunction

  // A MOVE owns its source interval through every consumer, including
  // both beats of split rows and a final response held by W3. Only the
  // registered lock participates here: no fill-ready -> store-ready path.
  // Cancellation revokes future consumers, not the read already accepted
  // by W4. Retain its logical row, including both sides of a split read.
  wire [32:0] drain_start={1'b0,inflight.row_addr};
  wire [32:0] drain_end=drain_start+33'(inflight.bytes);
  logic [1:0][1:0] store_fault, store_before_move;
  for (genvar c=0;c<2;c++) begin : g_store_ctx
    for (genvar p=0;p<2;p++) begin : g_port
      wire [31:0] addr=store_addr_i[c][p];
      wire [31:0] mask=store_mask_i[c][p];
      wire shape_ok=p==0 ? (mask inside {32'd1,32'd3,32'd15}) : (addr[4:0]==0 && mask!=0);
      wire known=shape_ok && store_gen_i[c][p]==generation_i[c] &&
          (mask & ~lanes_in(addr,{1'b0,frame_base_i},frame_end[c]))==0;
      logic [MAX_MOVES-1:0] hits;
      for (genvar m=0;m<MAX_MOVES;m++) begin : g_intersect
        assign hits[m]=move_live[c][m] &&
            |(mask & lanes_in(addr,{1'b0,moves[c][m].base},moves[c][m].end_addr));
      end
      wire offered=store_valid_i[c][p] && live_i[c] && stream_i[c];
      assign store_fault[c][p]=offered && current[c] && !draining[c] && !known;
      // N1 can still present queued scalar stores after live/stream drop.
      // Only a known disjoint store of that same old placement may pass.
      wire drain_hold=draining[c] && store_valid_i[c][p] &&
          (!known || store_gen_i[c][p]!=inflight.gen || frame_gen_i[c]!=entry_arena[c] ||
           frame_size_i[c][63:32]!=0 || frame_end[c]>33'h1_0000_0000 ||
           |(mask & lanes_in(addr,drain_start,drain_end)));
      assign store_hold_o[c][p]=drain_hold || (offered && (!current[c] || draining[c] || !known || |hits));
      // Give an older store priority over a simultaneous new MOVE. Do
      // not feed the MOVE handshake back into the core request channel.
      assign store_before_move[c][p]=offered && (!known || |(mask & lanes_in(addr,offer_start,offer_end)));
    end
  end
  logic offer_conflict;
  always_comb begin
    offer_conflict = move_live[ctx_i][event_i] || draining[ctx_i] || |store_before_move[ctx_i];
    for (int m=0;m<MAX_MOVES;m++)
      if (move_live[ctx_i][m] && offer_start < moves[ctx_i][m].end_addr &&
          {1'b0,moves[ctx_i][m].base} < offer_end) offer_conflict = 1'b1;
  end

  logic [MAX_CONSUMERS-1:0] cand_hit, cand_phase_hit, cand_partial_cut;
  logic [31:0] cand_rows[MAX_CONSUMERS];
  logic [5:0] cand_phase[MAX_CONSUMERS];
  always_comb begin : match_rows
    source_t sc;
    side_t sd;
    boundary_t lo, hi;
    logic [32:0] start;
    for (int i=0;i<MAX_CONSUMERS;i++) begin
      sc=sources_i[ctx_i][i/2];
      sd=sc.src[i%2];
      start={1'b0,frame_base_i}+{1'b0,sd.base};
      lo='0;
      hi='0;
      // A read-only view can be prefetched via a separate writable view
      // before it opens. A later scratch MOVE must not revive a closed site.
      if (offer_i && sc.valid && move_range_ok && move_pc_i<sd.view_end &&
          (!sd.writable || move_pc_i>=sd.view_begin)) begin
        lo=boundary(offer_start,start,sd,sc.k);
        hi=boundary(offer_end,start,sd,sc.k);
      end
      cand_phase[i]=sc.phase;
      cand_partial_cut[i]=lo.cut || hi.cut;
      cand_rows[i]=hi.rows-lo.rows;
      cand_hit[i]=hi.rows>lo.rows;
      cand_phase_hit[i]=cand_hit[i] && phase_ordinal_i[ctx_i]==sc.phase;
    end
  end

  // Select phase-consistent consumer set for this MOVE.
  // If the context has an active phase and any matched consumer belongs to it,
  // lock all matching consumers of that active phase. Otherwise (pre-grant or
  // prefetch for a future phase), all matched consumers must share one phase.
  logic [MAX_CONSUMERS-1:0] offer_consumers;
  logic [5:0] offer_phase_ord;
  logic [36:0] offer_total_rows;
  logic offer_phase_ambig, offer_partial_err;

  always_comb begin : comb_offer_select
    logic use_active_phase;
    logic seen_phase;
    logic [5:0] first_phase;

    use_active_phase = (phase_i[ctx_i] != 64'd0) && (phase_ordinal_i[ctx_i] != 6'h3f) && (|cand_phase_hit);
    offer_consumers = use_active_phase ? cand_phase_hit : cand_hit;
    offer_phase_ord = 6'd0;
    offer_total_rows = 37'd0;
    offer_phase_ambig = 1'b0;
    offer_partial_err = 1'b0;
    seen_phase = 1'b0;
    first_phase = 6'd0;

    for (int i = 0; i < MAX_CONSUMERS; i++) begin
      if (cand_partial_cut[i]) begin
        if (!use_active_phase || cand_phase[i] == phase_ordinal_i[ctx_i])
          offer_partial_err = 1'b1;
      end
      if (offer_consumers[i]) begin
        if (!seen_phase) begin
          seen_phase = 1'b1;
          first_phase = cand_phase[i];
        end else if (cand_phase[i] != first_phase) begin
          offer_phase_ambig = 1'b1;
        end
        offer_total_rows = offer_total_rows + {5'd0, cand_rows[i]};
      end
    end
    offer_phase_ord = first_phase;
  end

  wire offer_is_preload = |offer_consumers;
  wire move_fault = offer_i && current[ctx_i] &&
      (!move_range_ok || move_pc_i[1:0]!=0 || offer_partial_err || offer_phase_ambig);
  // Ordinary VRF MOVEs (non-stream programs or MOVEs matching no preload source)
  // are never locked, though an overlap against an active preload lock still
  // stalls until the live preload consumers release that range.
  assign allow_o = !offer_i || (current[ctx_i] && !move_fault && !offer_conflict) || !stream_i[ctx_i];
  wire move_allocate = offer_i && current[ctx_i] && offer_is_preload && allow_o && accepted_i;

  // =========================================================================
  // 2. Vector read request binding (at req_fire_i; never re-selected at rsp)
  // =========================================================================
  logic [4:0] req_first_bit, req_last_bit;
  logic [5:0] req_beat_bytes;
  logic req_mask_contig;
  always_comb begin : comb_req_mask
    logic found_first;
    logic [31:0] lo_mask, hi_mask, expected_mask;
    req_first_bit = 5'd0;
    req_last_bit = 5'd0;
    found_first = 1'b0;
    for (int b = 0; b < 32; b++) begin
      if (req_mask_i[b]) begin
        if (!found_first) begin
          req_first_bit = 5'(b);
          found_first = 1'b1;
        end
        req_last_bit = 5'(b);
      end
    end
    req_beat_bytes = found_first ? ({1'b0, req_last_bit} - {1'b0, req_first_bit} + 6'd1) : 6'd0;
    lo_mask = 32'hffff_ffff << req_first_bit;
    hi_mask = 32'hffff_ffff >> (5'd31 - req_last_bit);
    expected_mask = lo_mask & hi_mask;
    req_mask_contig = found_first && (req_mask_i == expected_mask);
  end

  // Check whether any requested byte touches a live locked preload MOVE range,
  // or whether req_pc_i falls inside any declared preload load PC window.
  wire [63:0] req_pc_ext = {32'd0, req_pc_i};
  wire [63:0] req_pc_delta = req_pc_ext - text_base_i[req_ctx_i];
  wire req_pc_rel_ok = (req_pc_i[1:0] == 2'b00) && (req_pc_ext >= text_base_i[req_ctx_i]) &&
      (req_pc_delta < 64'h0000_0001_0000_0000);
  wire [31:0] req_rel_pc = req_pc_rel_ok ? req_pc_delta[31:0] : 32'hffff_ffff;

  // MOVE locks never overlap. Find the containing producer once for the
  // actual byte interval, not once per chain/side. The complete row (even
  // when split across bus lines) must fit this same MOVE.
  wire [32:0] req_start={1'b0,req_addr_i}+33'(req_first_bit);
  wire [32:0] req_end={1'b0,req_addr_i}+33'(req_last_bit)+33'd1;
  logic [MAX_MOVES-1:0] intersects;
  logic [MOVE_IDX_W-1:0] req_move;
  always_comb begin
    req_move='0;
    for (int m=0;m<MAX_MOVES;m++) begin
      intersects[m]=move_live[req_ctx_i][m] && (|req_mask_i) &&
          req_start < moves[req_ctx_i][m].end_addr && req_end > {1'b0,moves[req_ctx_i][m].base};
      if (intersects[m]) req_move=MOVE_IDX_W'(m);
    end
  end

  function automatic logic same_partial(input partial_t p, input inflight_t r);
    return p.valid && r.is_split && p.has_hi!=r.is_line1 && p.pc==r.pc && p.seq==r.seq &&
        p.gen==r.gen && p.phase==r.phase && p.incarnation==r.incarnation &&
        p.route==r.route && p.chain==r.chain && p.slot==r.slot && p.side==r.side &&
        p.slice_index==r.slice_index && p.row_index==r.row_index &&
        p.move_idx==r.move_idx && p.move_txn==r.move_txn;
  endfunction

  // Classify the observed beat by its exact contiguous byte mask. The two
  // halves can arrive in either order. The parent PC and sequence are stable;
  // the response to each individual sub-operation must echo its own sub-ID.
  function automatic inflight_t bind_read(input int idx, input source_t sc,
      input move_lock_t mv, input cons_state_t cs);
    inflight_t r;
    side_t sd;
    logic [32:0] start, base, delta, k;
    logic [31:0] first, bitmap;
    r='0;
    r.ctx=req_ctx_i;
    r.chain=4'(idx/2);
    r.side=idx[0];
    r.slot=sc.slot;
    r.gen=req_gen_i;
    r.phase=phase_i[r.ctx];
    r.incarnation=incarnation_i[r.ctx][r.chain];
    r.route=mapping_i[r.ctx][r.slot];
    if (!mv.consumers[idx] || mv.phase_ord!=sc.phase || phase_ordinal_i[r.ctx]!=sc.phase ||
        r.phase==0 || r.incarnation==0 || !$onehot(r.route)) return '0;
    sd=sc.src[r.side];
    if (req_beat_bytes>sd.bytes) return '0;
    r.bytes=sd.bytes;
    r.is_split=req_beat_bytes<sd.bytes;
    r.is_line1=r.is_split && req_first_bit==0;
    if (r.is_split && !r.is_line1 && req_last_bit!=31) return '0;
    r.n0=r.is_line1 ? sd.bytes-req_beat_bytes : req_beat_bytes;
    r.n1=sd.bytes-r.n0;
    start=r.is_line1 ? req_end-33'(sd.bytes) : req_start;
    r.row_addr=start[31:0];
    base={1'b0,frame_base_i}+{1'b0,sd.base};
    if (start<base || start<{1'b0,mv.base} || start+33'(sd.bytes)>mv.end_addr) return '0;
    delta=start-base;
    k=delta/{1'b0,sd.stride};
    if (delta%{1'b0,sd.stride}!=0 || k>={1'b0,sc.k}) return '0;
    r.slice_index=k[31:0]/32'(sc.slice_k);
    r.row_index=5'(k[31:0]%32'(sc.slice_k));
    r.slice_rows=slice_row_count(sc.k,sc.slice_k,r.slice_index);
    if (!cs.active || cs.gen!=r.gen || cs.phase!=r.phase || cs.incarnation!=r.incarnation) cs='0;
    first=cs.base_slice;
    if (r.slice_index!=first && r.slice_index!=first+1) return '0;
    bitmap=r.slice_index==first ? cs.rows_bm0 : cs.rows_bm1;
    if (bitmap[r.row_index]) return '0;
    r.move_idx=req_move;
    r.move_txn=mv.txn;
    r.pc=req_pc_i;
    r.seq=req_seq_i;
    r.sub=req_sub_i;
    r.req_mask=req_mask_i;
    if (partial[r.ctx].valid && !same_partial(partial[r.ctx],r)) return '0;
    r.kind=KIND_PRELOAD;
    return r;
  endfunction

  logic req_is_preload,req_fault;
  inflight_t req_latched;
  always_comb begin : classify
    source_t sc;
    side_t sd;
    inflight_t candidate;
    logic [MAX_CONSUMERS-1:0] matched;
    matched='0;
    req_is_preload=|intersects;
    req_latched='0;
    for (int i=0;i<MAX_CONSUMERS;i++) begin
      sc=sources_i[req_ctx_i][i/2];
      sd=sc.src[i%2];
      candidate='0;
      if (req_fire_i && current[req_ctx_i] && sc.valid && req_pc_rel_ok &&
          req_rel_pc>=sd.pc_begin && req_rel_pc<sd.pc_end) begin
        req_is_preload=1'b1;
        if ($onehot(intersects) && consumed_i[req_ctx_i][req_move] && req_mask_contig &&
            req_addr_i[4:0]==0 && req_gen_i==generation_i[req_ctx_i]) begin
          candidate=bind_read(i,sc,moves[req_ctx_i][req_move],cons[req_ctx_i][i/2][i%2]);
          if (candidate.kind==KIND_PRELOAD) begin
            req_latched=candidate;
            matched[i]=1'b1;
          end
        end
      end
    end
    req_fault=req_fire_i && current[req_ctx_i] &&
        ((req_is_preload && !$onehot(matched)) || inflight.kind!=KIND_NONE);
    if (!current[req_ctx_i] || !req_is_preload || req_fault) begin
      req_latched='0;
      req_latched.kind=(req_fault || !ctx_active[req_ctx_i]) ? KIND_FAULT : KIND_BYPASS;
      req_latched.ctx=req_ctx_i;
      req_latched.gen=req_gen_i;
      req_latched.seq=req_seq_i;
      req_latched.sub=req_sub_i;
    end
  end

  // =========================================================================
  // 3. Vector read response verification, cross-line assembly & W3 handoff
  // =========================================================================
  wire rsp_c = inflight.ctx;
  wire [3:0] rsp_ch = inflight.chain;
  wire [3:0] rsp_ch_safe = (rsp_ch < 4'(MAX_CHAINS)) ? rsp_ch : 4'd0;
  wire rsp_s = inflight.side;
  wire [MOVE_IDX_W-1:0] rsp_mv = inflight.move_idx;

  // Re-verify consumer sliding-window non-duplication at response time so a
  // stale/replayed response can never advance a row twice.
  logic rsp_win_ok;
  logic [31:0] rsp_eff_base, rsp_eff_bm0, rsp_eff_bm1;
  always_comb begin : comb_rsp_win
    cons_state_t cs;
    cs = cons[rsp_c][rsp_ch_safe][rsp_s];
    if (cs.active && cs.gen == generation_i[rsp_c] &&
        cs.phase == inflight.phase && cs.incarnation == inflight.incarnation) begin
      rsp_eff_base = cs.base_slice;
      rsp_eff_bm0 = cs.rows_bm0;
      rsp_eff_bm1 = cs.rows_bm1;
    end else begin
      rsp_eff_base = 32'd0;
      rsp_eff_bm0 = 32'd0;
      rsp_eff_bm1 = 32'd0;
    end
    rsp_win_ok = (inflight.slice_index == rsp_eff_base && !rsp_eff_bm0[inflight.row_index]) ||
                 (inflight.slice_index == (rsp_eff_base + 32'd1) && !rsp_eff_bm1[inflight.row_index]);
  end

  wire rsp_partial_match = same_partial(partial[rsp_c],inflight);

  wire rsp_partial_ok = !partial[rsp_c].valid || rsp_partial_match;

  wire rsp_identity = rsp_ctx_i==rsp_c && rsp_gen_i==inflight.gen &&
                      rsp_seq_i==inflight.seq && rsp_sub_i==inflight.sub;
  wire rsp_preload_active = rsp_valid_i && read_pending[rsp_c] && !draining[rsp_c];
  wire rsp_preload_auth = rsp_preload_active &&
      rsp_identity && (inflight.gen == generation_i[rsp_c]) &&
      rsp_match_i && ((rsp_mask_i & inflight.req_mask) == inflight.req_mask) &&
      (phase_i[rsp_c] == inflight.phase) && (inflight.phase != 64'd0) &&
      (phase_ordinal_i[rsp_c] != 6'h3f) &&
      (phase_ordinal_i[rsp_c] == sources_i[rsp_c][rsp_ch_safe].phase) &&
      (mapping_i[rsp_c][inflight.slot] == inflight.route) && $onehot(inflight.route) &&
      (incarnation_i[rsp_c][rsp_ch_safe] == inflight.incarnation) && (inflight.incarnation != 64'd0) &&
      move_live[rsp_c][rsp_mv] &&
      (moves[rsp_c][rsp_mv].txn == inflight.move_txn) &&
      (moves[rsp_c][rsp_mv].rem_rows != 37'd0) &&
      consumed_i[rsp_c][rsp_mv] &&
      rsp_win_ok && rsp_partial_ok;

  wire rsp_bypass_mismatch = rsp_valid_i && (inflight.kind == KIND_BYPASS) &&
      current[rsp_ctx_i] &&
      ((rsp_ctx_i != inflight.ctx) || (rsp_gen_i != inflight.gen) ||
       (rsp_seq_i != inflight.seq) || (rsp_sub_i != inflight.sub));
  // Replay denial: an unexpected response with no outstanding request on a live
  // streaming context raises fault_o and never supplies a fill or mutates state.
  wire rsp_unexpected = rsp_valid_i && (inflight.kind == KIND_NONE) && current[rsp_ctx_i];
  wire rsp_fault_ctx_mismatch = rsp_valid_i && (inflight.kind == KIND_FAULT) &&
      current[rsp_ctx_i] && (rsp_ctx_i != inflight.ctx);
  wire rsp_preload_fault = rsp_preload_active && !rsp_preload_auth;
  wire rsp_fault = rsp_preload_fault || rsp_bypass_mismatch || rsp_unexpected || rsp_fault_ctx_mismatch;

  assign fault_o = move_fault || req_fault || rsp_fault || |store_fault;

  // Extract and pack bytes for this beat into [255:0] with upper bytes zeroed.
  logic [255:0] beat_packed, assembled_data;
  always_comb begin : comb_pack_data
    logic [255:0] lo_shift, hi_shift;
    lo_shift = (rsp_data_i >> {1'b0, inflight.row_addr[4:0], 3'b000}) & low_bytes_mask(inflight.n0);
    hi_shift = (rsp_data_i & low_bytes_mask(inflight.n1)) << {inflight.n0, 3'b000};
    if (!inflight.is_split) begin
      beat_packed = (rsp_data_i >> {1'b0, inflight.row_addr[4:0], 3'b000}) & low_bytes_mask(inflight.bytes);
      assembled_data = beat_packed;
    end else begin
      beat_packed = inflight.is_line1 ? hi_shift : lo_shift;
      assembled_data = partial[rsp_c].valid ? (partial[rsp_c].data | beat_packed) : beat_packed;
    end
  end

  wire rsp_completes_row = rsp_preload_auth && (!inflight.is_split || rsp_partial_match);
  wire rsp_buffers_half  = rsp_preload_auth && inflight.is_split && !partial[rsp_c].valid;
  // Ensure W3 fill never fires on any error affecting this context/channel.
  wire fill_offer = rsp_completes_row && !rsp_fault &&
      !(req_fault && req_ctx_i == rsp_c) && !(move_fault && ctx_i == rsp_c);
  assign stall_o = fill_offer && !fill_ready_i;
  wire fill_fire = fill_offer && fill_ready_i;
  // Final handoff of a locked source range (only when its last consumer hands
  // off its last covered row; never on an earlier consumer's completion).
  wire half_release = fill_fire && (moves[rsp_c][rsp_mv].rem_rows == 37'd1);

  always_comb begin : comb_fill_out
    fill_o = '0;
    if (fill_offer) begin
      fill_o.route                = inflight.route;
      fill_o.ctx                  = rsp_c;
      fill_o.gen                  = inflight.gen;
      fill_o.fragment.phase       = inflight.phase;
      fill_o.fragment.incarnation = inflight.incarnation;
      fill_o.fragment.slice_index = inflight.slice_index;
      fill_o.fragment.block_id    = {2'd0, rsp_ch};
      fill_o.fragment.slot        = inflight.slot;
      fill_o.fragment.rows        = inflight.slice_rows;
      fill_o.txn                  = inflight.move_txn;
      fill_o.seq                  = inflight.seq;
      fill_o.side                 = rsp_s;
      fill_o.row_index            = inflight.row_index;
      fill_o.bytes                = inflight.bytes;
      fill_o.data                 = assembled_data;
    end
  end

  // Next 2-slice sliding window state upon fill_fire.
  logic [31:0] next_base_slice, next_bm0, next_bm1;
  always_comb begin : comb_next_window
    logic [31:0] bm0_u, bm1_u, full0, full1;
    source_t sc;
    sc = sources_i[rsp_c][rsp_ch_safe];
    bm0_u = rsp_eff_bm0;
    bm1_u = rsp_eff_bm1;
    if (inflight.slice_index == rsp_eff_base)
      bm0_u[inflight.row_index] = 1'b1;
    else
      bm1_u[inflight.row_index] = 1'b1;

    full0 = slice_complete_mask(sc.k, sc.slice_k, rsp_eff_base);
    full1 = slice_complete_mask(sc.k, sc.slice_k, rsp_eff_base + 32'd1);
    if (full0 != 32'd0 && (bm0_u & full0) == full0) begin
      if (full1 != 32'd0 && (bm1_u & full1) == full1) begin
        next_base_slice = rsp_eff_base + 32'd2;
        next_bm0 = 32'd0;
        next_bm1 = 32'd0;
      end else begin
        next_base_slice = rsp_eff_base + 32'd1;
        next_bm0 = bm1_u;
        next_bm1 = 32'd0;
      end
    end else begin
      next_base_slice = rsp_eff_base;
      next_bm0 = bm0_u;
      next_bm1 = bm1_u;
    end
  end

  // =========================================================================
  // 4. Sequential state updates
  // =========================================================================
  always_ff @(posedge clk) begin : seq_state
    if (!rst_n) begin
      inflight <= '0;
      for (int c = 0; c < 2; c++) begin
        partial[c] <= '0;
        for (int m = 0; m < MAX_MOVES; m++) moves[c][m] <= '0;
        for (int ch = 0; ch < MAX_CHAINS; ch++) begin
          cons[c][ch][0] <= '0;
          cons[c][ch][1] <= '0;
        end
      end
    end else begin
      // Per-context invalidation, MOVE tracking, consumer progress & partial row.
      for (int c = 0; c < 2; c++) begin
        if (entry_i[c] || cancel_i[c]) begin
          partial[c] <= '0;
          for (int m = 0; m < MAX_MOVES; m++) moves[c][m] <= '0;
          for (int ch = 0; ch < MAX_CHAINS; ch++) begin
            cons[c][ch][0] <= '0;
            cons[c][ch][1] <= '0;
          end
        end else if (current[c]) begin
          // Expire partial split-row buffer on phase/generation/incarnation invalidation.
          if (partial[c].valid &&
              (partial[c].gen != generation_i[c] ||
               partial[c].phase != phase_i[c] ||
               partial[c].phase == 64'd0 ||
               phase_ordinal_i[c] == 6'h3f ||
               mapping_i[c][partial[c].slot] != partial[c].route ||
               partial[c].chain >= 4'(MAX_CHAINS) ||
               phase_ordinal_i[c] !=
                 sources_i[c][(partial[c].chain < 4'(MAX_CHAINS)) ? partial[c].chain : 4'd0].phase ||
               incarnation_i[c][(partial[c].chain < 4'(MAX_CHAINS)) ? partial[c].chain : 4'd0] !=
                 partial[c].incarnation)) begin
            partial[c] <= '0;
          end

          // Allocate a newly accepted preload MOVE lock.
          if (move_allocate && ctx_i == 1'(c)) begin
            moves[c][event_i] <= '{
              valid:     1'b1,
              base:      base_i,
              end_addr:  offer_end,
              txn:       move_txn_i,
              gen:       generation_i[c],
              phase_ord: offer_phase_ord,
              consumers: offer_consumers,
              rem_rows:  offer_total_rows
            };
          end

          // First beat of a split 2-line VLE: buffer assembled half.
          if (rsp_buffers_half && rsp_c == 1'(c)) begin
            partial[c] <= '{
              valid:       1'b1,
              has_hi:      inflight.is_line1,
              gen:         inflight.gen,
              phase:       inflight.phase,
              incarnation: inflight.incarnation,
              route:       inflight.route,
              chain:       rsp_ch,
              slot:        inflight.slot,
              side:        rsp_s,
              slice_index: inflight.slice_index,
              row_index:   inflight.row_index,
              move_idx:    rsp_mv,
              move_txn:    inflight.move_txn,
              seq:         inflight.seq,
              pc:          inflight.pc,
              data:        beat_packed
            };
          end

          // Complete row accepted by W3: advance consumer 2-slice window and
          // decrement MOVE remaining rows (release only on final consumer's last row).
          if (fill_fire && rsp_c == 1'(c)) begin
            cons[c][rsp_ch_safe][rsp_s] <= '{
              active:      1'b1,
              gen:         inflight.gen,
              phase:       inflight.phase,
              incarnation: inflight.incarnation,
              base_slice:  next_base_slice,
              rows_bm0:    next_bm0,
              rows_bm1:    next_bm1
            };
            if (half_release) begin
              moves[c][rsp_mv] <= '0;
            end else begin
              moves[c][rsp_mv].rem_rows <= moves[c][rsp_mv].rem_rows - 37'd1;
            end
            if (inflight.is_split) partial[c] <= '0;
          end else if ((rsp_preload_fault && rsp_identity && rsp_c == 1'(c) && partial[c].valid &&
                        partial[c].seq == inflight.seq) ||
                       (req_fault && req_ctx_i == 1'(c) && partial[c].valid &&
                        (partial[c].seq == req_seq_i || req_is_preload))) begin
            partial[c] <= '0;
          end
        end
      end

      // A revoked consumer no longer needs its partial row, but W4 still
      // owes the accepted beat. An owner-exact ISOLATED terminal drains it
      // too. A foreign echo retires neither a draining nor a live claim,
      // including the second beat of a partially assembled row.
      if (rsp_valid_i && !stall_o && (inflight.kind!=KIND_PRELOAD || rsp_identity)) begin
        if (inflight.kind != KIND_NONE &&
            !(inflight.kind == KIND_FAULT && rsp_ctx_i != inflight.ctx))
          inflight <= '0;
      end else if (draining[rsp_c]) begin
        inflight.draining <= 1'b1;
      end

      if (req_fire_i && inflight.kind==KIND_NONE) inflight<=req_latched;
    end
  end
endmodule
`endif
