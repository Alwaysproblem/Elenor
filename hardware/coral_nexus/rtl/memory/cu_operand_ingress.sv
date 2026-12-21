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

`ifdef CN_CU_V4_EXEC
`include "cu_v4_slice.svh"
// ===========================================================================
// V4-11: Unified external/local source-lock & ordinary-VLE-safe PRELOAD
// ingress. Appended strictly after line 907 so legacy cu_operand_ingress and
// R5 cu_r5_operand_ingress remain 100% byte-identical for existing mutants.
// ===========================================================================
module cu_v4_operand_ingress
  import cu_r5_slice_pkg::*;
  import cu_v4_slice_pkg::*;
  import c033_event_pkg::event_key_t;
(
  input  logic clk, rst_n,
  input  logic [1:0] live_i, entry_i, cancel_i, stream_i,
  input  logic [1:0][15:0] generation_i,
  input  logic [1:0][63:0] phase_i,
  input  logic [1:0][5:0]  phase_ordinal_i,
  input  logic [1:0][1:0][3:0] mapping_i,
  input  source_t sources_i[2][10],
  input  v4_source_lock_t locks_i[2][32],
  input  v4_chain_bind_t chain_binds_i[2][10],
  input  logic [1:0][9:0][63:0] incarnation_i,
  input  logic [31:0] frame_base_i,
  input  logic [1:0][63:0] text_base_i,
  input  logic [1:0] frame_valid_i,
  input  logic [1:0][63:0] frame_gen_i, frame_size_i,
  // Core store launch ports (0 = scalar, 1 = vector) + age sequence.
  input  logic [1:0][1:0] store_valid_i,
  input  logic [1:0][1:0][15:0] store_gen_i,
  input  logic [1:0][1:0][31:0] store_addr_i, store_mask_i, store_seq_i,
  output logic [1:0][1:0] store_hold_o,
  // Functional bank-visible store completion receipts from lsu_mslot.
  input  logic [1:0] s_vis_valid_i,
  input  logic [1:0][15:0] s_vis_gen_i,
  input  logic [1:0][31:0] s_vis_pc_i, s_vis_addr_i,
  input  logic [1:0][2:0]  s_vis_bc_i,
  input  logic [1:0] v_vis_valid_i,
  input  logic [1:0][15:0] v_vis_gen_i,
  input  logic [1:0][31:0] v_vis_pc_i, v_vis_addr_i, v_vis_mask_i,
  // Inbound MOVE submission + W6 wait-release + phase-release channels.
  input  logic offer_i, accepted_i, any_in_accept_i, ctx_i,
  input  logic [4:0]  move_action_i,
  input  event_key_t  move_key_i,
  input  logic [31:0] move_txn_i, base_i, length_i, move_pc_i,
  input  logic [4:0]  event_i,
  input  logic [1:0][31:0] consumed_i,
  input  logic [1:0] wait_rel_valid_i, wait_rel_ok_i, phase_rel_i,
  input  event_key_t [1:0] wait_rel_key_i,
  output logic allow_o,
  // Vector DBus read request (sampled at vec_valid && vec_ready).
  input  logic req_fire_i, req_ctx_i,
  input  logic [15:0] req_gen_i,
  input  logic [31:0] req_addr_i, req_pc_i, req_mask_i, req_seq_i,
  input  logic [7:0]  req_sub_i,
  // Vector DBus read response (aligned with vec_rsp_valid && cu_bridge_ready).
  input  logic rsp_valid_i, rsp_ctx_i, rsp_match_i,
  input  logic [15:0] rsp_gen_i,
  input  logic [31:0] rsp_seq_i, rsp_mask_i,
  input  logic [7:0]  rsp_sub_i,
  input  logic [255:0] rsp_data_i,
  output logic stall_o, fault_o,
  output logic [1:0] busy_o,
  output logic [1:0][9:0] chain_busy_o,
  output fill_t fill_o,
  input  logic fill_ready_i
);
  localparam int MAX_CHAINS      = 10;
  localparam int MAX_CONSUMERS   = 20;
  localparam int MAX_EXT_SLOTS   = 32;
  localparam int FRAME_BYTES_MAX = 31744;
  localparam int FRAME_WORDS     = 992; // 992 * 32 = 31744

  localparam logic [1:0] KIND_NONE    = 2'd0;
  localparam logic [1:0] KIND_BYPASS  = 2'd1;
  localparam logic [1:0] KIND_PRELOAD = 2'd2;
  localparam logic [1:0] KIND_FAULT   = 2'd3;

  typedef struct packed {
    logic        valid;
    logic        waited;
    logic [4:0]  action_idx;
    logic [4:0]  event_id;
    logic [63:0] key_seq;
    logic [63:0] key_ev_gen;
    logic [31:0] base;
    logic [32:0] end_addr;
    logic [31:0] txn;
    logic [15:0] gen;
    logic [31:0] version;
    logic [31:0] eligible_mask;
    logic [31:0] claimed_mask;
    logic [31:0] active_mask;
    logic [31:0] done_mask;
  } v4_ext_mv_t;

  typedef struct packed {
    logic        active;
    logic        deps_latched;
    logic [4:0]  ext_slot;
    logic [31:0] ext_ver;
    logic [31:0] ext_txn;
    logic [36:0] rem_rows;
    logic [31:0] first_read_seq;
  } v4_lock_st_t;

  typedef struct packed {
    logic        active;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [31:0] base_slice;
    logic [31:0] rows_bm0;
    logic [31:0] rows_bm1;
  } cons_state_t;

  typedef struct packed {
    logic [1:0]  kind;
    logic        draining;
    logic        ctx;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [3:0]  route;
    logic [3:0]  chain;
    logic        slot;
    logic        side;
    logic [4:0]  lock_id;
    logic        lock_kind;
    logic [4:0]  ext_slot;
    logic [31:0] ext_ver;
    logic [31:0] ext_txn;
    logic [31:0] slice_index;
    logic [5:0]  slice_rows;
    logic [4:0]  row_index;
    logic [5:0]  bytes;
    logic [31:0] row_addr;
    logic [31:0] beat_addr;
    logic [5:0]  n0;
    logic [5:0]  n1;
    logic        is_split;
    logic        is_line1;
    logic [31:0] seq, pc;
    logic [7:0]  sub;
    logic [31:0] req_mask;
  } v4_inflight_t;

  typedef struct packed {
    logic        valid;
    logic        has_hi;
    logic [15:0] gen;
    logic [63:0] phase;
    logic [63:0] incarnation;
    logic [3:0]  route;
    logic [3:0]  chain;
    logic        slot;
    logic        side;
    logic [4:0]  lock_id;
    logic        lock_kind;
    logic [4:0]  ext_slot;
    logic [31:0] ext_ver;
    logic [31:0] ext_txn;
    logic [31:0] slice_index;
    logic [4:0]  row_index;
    logic [31:0] seq, pc;
    logic [255:0] data;
  } v4_partial_t;

  typedef struct packed { logic cut; logic [31:0] rows; } boundary_t;

  function automatic logic [5:0] slice_row_count(
    input logic [31:0] k_total, input logic [5:0] slice_k, input logic [31:0] slice_idx
  );
    logic [63:0] start_k, rem_k;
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
    for (int b = 0; b < 32; b++) if (b < int'(nbytes)) m[b*8 +: 8] = 8'hff;
    return m;
  endfunction

  function automatic boundary_t boundary(
    input logic [32:0] addr, start, input side_t sd, input logic [31:0] k
  );
    logic [32:0] delta, q, r;
    if (addr <= start) return '0;
    delta = addr - start;
    q = delta / {1'b0, sd.stride};
    if (q >= {1'b0, k}) return '{cut: 1'b0, rows: k};
    r = delta % {1'b0, sd.stride};
    return '{cut: (r != 0 && r < 33'(sd.bytes)), rows: q[31:0] + 32'(r >= 33'(sd.bytes))};
  endfunction

  function automatic logic [31:0] lanes_in(
    input logic [31:0] addr, input logic [32:0] lo, hi
  );
    logic [32:0] first, limit;
    first = {1'b0, addr};
    limit = first + 33'd32;
    if (limit <= lo || first >= hi) return '0;
    return (first >= lo ? '1 : 32'hffff_ffff << 5'(lo - first)) &
           (limit <= hi ? '1 : 32'hffff_ffff >> 5'(limit - hi));
  endfunction

  function automatic logic op_older(input logic [31:0] a_seq, input logic [31:0] b_seq);
    logic [31:0] diff;
    diff = b_seq - a_seq;
    return (diff != 32'd0) && !diff[31];
  endfunction

  // =========================================================================
  // Persistent state
  // =========================================================================
  v4_ext_mv_t   ext_mv [2][MAX_EXT_SLOTS];
  v4_lock_st_t  lock_st [2][MAX_LOCKS];
  logic [1:0][31:0] ext_ver_cnt;
  logic [1:0][9:0]  phase_closed_mask;
  logic [1:0][MAX_LOCKS-1:0] lock_done_valid;
  logic [1:0][MAX_LOCKS-1:0][5:0]  lock_done_phase;
  logic [1:0][MAX_LOCKS-1:0][63:0] lock_done_inc;
  logic [1:0][MAX_LOCKS-1:0] lock_ran_in_phase;

  // Compact single-table per-Context local byte provenance (BLOCKER-4).
  logic [31:0] loc_valid [2][FRAME_WORDS];
  logic [9:0]  loc_pc    [2][FRAME_BYTES_MAX];

  cons_state_t  cons [2][MAX_CHAINS][2];
  v4_inflight_t inflight;
  v4_partial_t  partial [2];

  // Placement & Context liveness (matches R5 placement pin discipline).
  logic [1:0][15:0] entry_gen;
  logic [1:0][63:0] entry_arena;
  logic [1:0][32:0] frame_end;
  logic [1:0] armed, current, read_pending, draining;
  wire [1:0] ctx_active = {2{rst_n}} & live_i & ~(entry_i | cancel_i);

  for (genvar c = 0; c < 2; c++) begin : g_v4_placement
    wire fresh = frame_gen_i[c] != 0 && frame_gen_i[c][63:32] == 0 &&
        (entry_arena[c] == 0 || (generation_i[c] != entry_gen[c] && frame_gen_i[c] != entry_arena[c]));
    always_ff @(posedge clk) begin
      if (!rst_n) begin
        armed[c] <= 1'b0;
        entry_gen[c] <= '0;
        entry_arena[c] <= '0;
      end else if (cancel_i[c]) begin
        armed[c] <= 1'b0;
      end else if (entry_i[c]) begin
        armed[c] <= fresh;
        if (fresh) begin
          entry_gen[c] <= generation_i[c];
          entry_arena[c] <= frame_gen_i[c];
        end
      end
    end
    assign frame_end[c] = {1'b0, frame_base_i} + {1'b0, frame_size_i[c][31:0]};
    assign current[c] = ctx_active[c] && stream_i[c] && armed[c] && frame_valid_i[c] &&
        entry_gen[c] == generation_i[c] && entry_arena[c] == frame_gen_i[c] &&
        frame_size_i[c][63:32] == 0 && frame_size_i[c] != 0 &&
        frame_size_i[c] <= 64'(FRAME_BYTES_MAX) && frame_end[c] <= 33'h1_0000_0000;
    assign read_pending[c] = (inflight.kind == KIND_PRELOAD) && (inflight.ctx == 1'(c));
    assign draining[c] = read_pending[c] && (inflight.draining || !current[c]);
  end

  // Per-lock derived liveness, incarnation completion, and active-phase unclaimed status.
  logic [1:0][MAX_LOCKS-1:0] lock_active_vec, lock_blocks_close, sl_done_now, sl_ext_unclaimed_act_ph;
  logic [1:0][MAX_LOCKS-1:0] sl_ext_ready_valid;
  logic [1:0][MAX_LOCKS-1:0][4:0] sl_ext_ready_slot;

  for (genvar c = 0; c < 2; c++) begin : g_v4_lock_meta
    for (genvar sl = 0; sl < MAX_LOCKS; sl++) begin : g_sl
      wire [3:0] fc = (locks_i[c][sl].first_chain < 4'(MAX_CHAINS)) ? locks_i[c][sl].first_chain : 4'd0;
      assign lock_active_vec[c][sl] = current[c] && locks_i[c][sl].valid && lock_st[c][sl].active;
      // Hold phase/Task close only once the lock's final consuming phase is reached (or idle 6'h3f).
      assign lock_blocks_close[c][sl] =
          lock_active_vec[c][sl] && (phase_ordinal_i[c] >= locks_i[c][sl].max_phase);
      assign sl_done_now[c][sl] = lock_done_valid[c][sl] &&
          (phase_ordinal_i[c] != 6'h3f) &&
          (lock_done_phase[c][sl] == phase_ordinal_i[c]) &&
          (lock_done_inc[c][sl] == incarnation_i[c][fc]);

      wire in_active_phase = (phase_i[c] != 64'd0) && (phase_ordinal_i[c] != 6'h3f) &&
          (phase_ordinal_i[c] < 6'd10) && locks_i[c][sl].phase_mask[phase_ordinal_i[c][3:0]];

      logic unclaimed_ap, found_ext;
      logic [4:0] ext_idx;
      always_comb begin
        unclaimed_ap = 1'b0;
        found_ext = 1'b0;
        ext_idx = 5'd0;
        if (current[c] && locks_i[c][sl].valid && !locks_i[c][sl].producer_kind) begin
          for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
            if (ext_mv[c][m].valid && (ext_mv[c][m].gen == generation_i[c]) &&
                ext_mv[c][m].eligible_mask[sl] && !ext_mv[c][m].claimed_mask[sl]) begin
              if (in_active_phase && !sl_done_now[c][sl]) unclaimed_ap = 1'b1;
              if (!found_ext && ext_mv[c][m].waited) begin
                found_ext = 1'b1;
                ext_idx = m[4:0];
              end
            end
          end
        end
      end
      assign sl_ext_unclaimed_act_ph[c][sl] = unclaimed_ap;
      assign sl_ext_ready_valid[c][sl] = found_ext;
      assign sl_ext_ready_slot[c][sl] = ext_idx;
    end
    // Busy holds phase/Task close ONLY for active locks at/past max_phase (incl. idle 6'h3f),
    // in-flight preload beat, or split partial. Earlier phases release while store_block_o stays live.
    assign busy_o[c] = (|lock_blocks_close[c]) ||
                       read_pending[c] ||
                       (current[c] && partial[c].valid && (partial[c].gen == generation_i[c]));
    for (genvar ch = 0; ch < MAX_CHAINS; ch++) begin : g_v4_chain_busy
      logic sole_lock_busy;
      always_comb begin
        logic shared;
        sole_lock_busy = 1'b0;
        shared = 1'b0;
        if (sources_i[c][ch].valid) begin
          for (int sl = 0; sl < MAX_LOCKS; sl++) begin
            if (lock_blocks_close[c][sl] &&
                (chain_binds_i[c][ch].a_lock == sl[4:0] ||
                 chain_binds_i[c][ch].b_lock == sl[4:0])) begin
              shared = 1'b0;
              for (int ch2 = 0; ch2 < MAX_CHAINS; ch2++) begin
                if (ch2 != ch && sources_i[c][ch2].valid &&
                    (chain_binds_i[c][ch2].a_lock == sl[4:0] ||
                     chain_binds_i[c][ch2].b_lock == sl[4:0])) begin
                  shared = 1'b1;
                end
              end
              if (!shared) sole_lock_busy = 1'b1;
            end
          end
        end
      end
      assign chain_busy_o[c][ch] =
          (read_pending[c] && (inflight.chain == 4'(ch) || inflight.chain >= 4'd10)) ||
          (current[c] && partial[c].valid && (partial[c].gen == generation_i[c]) &&
           (partial[c].chain == 4'(ch) || partial[c].chain >= 4'd10)) ||
          sole_lock_busy;
    end
  end

  // =========================================================================
  // 1. Store hold (age-gated for active local locks, per-unclaimed-lock for ext)
  //    & inbound MOVE offer / allocation
  // =========================================================================
  wire [32:0] offer_start = {1'b0, base_i};
  wire [32:0] offer_end   = {1'b0, base_i} + {1'b0, length_i};
  wire move_range_ok = (length_i != 32'd0) && (base_i >= frame_base_i) && (offer_end <= frame_end[ctx_i]);

  wire [32:0] drain_start = {1'b0, inflight.row_addr};
  wire [32:0] drain_end   = drain_start + 33'(inflight.bytes);

  logic [1:0][1:0] store_fault, store_before_move;
  for (genvar c = 0; c < 2; c++) begin : g_v4_store_ctx
    for (genvar p = 0; p < 2; p++) begin : g_v4_store_port
      wire [31:0] addr = store_addr_i[c][p];
      wire [31:0] mask = store_mask_i[c][p];
      wire [31:0] sseq = store_seq_i[c][p];
      wire shape_ok = (p == 0) ? (mask inside {32'd1, 32'd3, 32'd15}) : (addr[4:0] == 5'd0 && mask != 32'd0);
      wire known = shape_ok && (store_gen_i[c][p] == generation_i[c]) &&
          ((mask & ~lanes_in(addr, {1'b0, frame_base_i}, frame_end[c])) == 32'd0);
      logic [MAX_LOCKS-1:0] lock_hits;
      for (genvar sl = 0; sl < MAX_LOCKS; sl++) begin : g_v4_st_lock
        wire [32:0] l_lo = {1'b0, frame_base_i} + {1'b0, locks_i[c][sl].frame_offset};
        wire [32:0] l_hi = l_lo + {1'b0, locks_i[c][sl].byte_length};
        wire st_ov = |(mask & lanes_in(addr, l_lo, l_hi));
        wire st_older = op_older(sseq, lock_st[c][sl].first_read_seq);
        wire sb_gate;
        cu_v4_source_lock_gate u_st_gate (
          .ctx_current_i(current[c]),
          .req_fire_i(1'b0), .in_preload_pc_i(1'b0),
          .side_kind_i(locks_i[c][sl].producer_kind),
          .lock_valid_i(locks_i[c][sl].valid),
          .lock_kind_i(locks_i[c][sl].producer_kind),
          .lock_done_now_i(sl_done_now[c][sl]),
          .deps_met_i(1'b0), .deps_latched_i(1'b0),
          .lock_active_i(lock_active_vec[c][sl]),
          .rem_nz_i(1'b0), .overlap_conflict_i(1'b0),
          .ext_valid_i(1'b0), .ext_waited_i(1'b0), .ext_unclaimed_i(1'b0),
          .ext_ver_match_i(1'b0),
          .ext_unclaimed_active_phase_i(sl_ext_unclaimed_act_ph[c][sl]),
          .local_row_cov_i(1'b0), .geom_win_ok_i(1'b0),
          .store_older_i(st_older),
          .fill_fire_i(1'b0), .rem_is_one_i(1'b0),
          .bypass_o(), .req_auth_o(), .req_fault_o(), .rsp_auth_o(), .release_o(),
          .store_block_o(sb_gate)
        );
        assign lock_hits[sl] = st_ov && sb_gate;
      end
      wire offered = store_valid_i[c][p] && live_i[c] && stream_i[c];
      assign store_fault[c][p] = offered && current[c] && !draining[c] && !known;
      wire drain_hold = draining[c] && store_valid_i[c][p] &&
          (!known || store_gen_i[c][p] != inflight.gen || frame_gen_i[c] != entry_arena[c] ||
           frame_size_i[c][63:32] != 0 || frame_end[c] > 33'h1_0000_0000 ||
           |(mask & lanes_in(addr, drain_start, drain_end)));
      assign store_hold_o[c][p] = drain_hold ||
          (offered && (!current[c] || draining[c] || !known || (|lock_hits)));
      assign store_before_move[c][p] = offered &&
          (!known || |(mask & lanes_in(addr, offer_start, offer_end)));
    end
  end

  // Evaluate inbound MOVE eligibility, partial-row cuts, and conflicts.
  logic [MAX_LOCKS-1:0] offer_eligible;
  logic offer_partial_err, offer_conflict, ext_free_found;
  logic [4:0] ext_free_slot;

  always_comb begin : comb_v4_move_offer
    logic [32:0] l_lo, l_hi, s_lo;
    source_t sc;
    side_t sd;
    boundary_t blo, bhi;
    v4_source_lock_t lk;
    logic ph_open_ok, sk;
    logic [4:0] slid;

    l_lo = '0; l_hi = '0; s_lo = '0;
    sc = '0; sd = '0; blo = '0; bhi = '0; lk = '0;
    ph_open_ok = 1'b0; sk = 1'b0; slid = 5'd0;
    offer_eligible = '0;
    offer_partial_err = 1'b0;
    offer_conflict = draining[ctx_i] || (|store_before_move[ctx_i]);
    ext_free_found = 1'b0;
    ext_free_slot = 5'd0;

    for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
      if (!ext_free_found && !ext_mv[ctx_i][m].valid) begin
        ext_free_found = 1'b1;
        ext_free_slot = m[4:0];
      end
    end

    for (int sl = 0; sl < MAX_LOCKS; sl++) begin
      lk = locks_i[ctx_i][sl];
      if (lk.valid) begin
        l_lo = {1'b0, frame_base_i} + {1'b0, lk.frame_offset};
        l_hi = l_lo + {1'b0, lk.byte_length};
        // Conflict with ANY currently active lock (ext or local) or active-phase unclaimed ext lock.
        if ((lock_active_vec[ctx_i][sl] || sl_ext_unclaimed_act_ph[ctx_i][sl]) &&
            offer_start < l_hi && l_lo < offer_end) begin
          offer_conflict = 1'b1;
        end
        // Kind-0 eligibility (Checkpoint 2 Precision Note 2: filter by closed phases ONLY;
        // sl_done_now is enforced at claim/protection/reclamation so loop prefetch works!).
        ph_open_ok = |(lk.phase_mask & ~phase_closed_mask[ctx_i]) &&
            !(phase_i[ctx_i] != 64'd0 && phase_ordinal_i[ctx_i] != 6'h3f &&
              lk.max_phase < phase_ordinal_i[ctx_i]);
        if (offer_i && move_range_ok && !lk.producer_kind &&
            lk.producer_ref == move_action_i && ph_open_ok &&
            offer_start <= l_lo && l_hi <= offer_end) begin
          offer_eligible[sl] = 1'b1;
        end
      end
    end

    // Reject any inbound MOVE that partially cuts a matching kind-0 preload row.
    for (int i = 0; i < MAX_CONSUMERS; i++) begin
      sc = sources_i[ctx_i][i/2];
      sd = sc.src[i%2];
      if (offer_i && sc.valid && move_range_ok) begin
        sk = (i % 2 == 0) ? chain_binds_i[ctx_i][i/2].a_kind : chain_binds_i[ctx_i][i/2].b_kind;
        slid = (i % 2 == 0) ? chain_binds_i[ctx_i][i/2].a_lock : chain_binds_i[ctx_i][i/2].b_lock;
        if (!sk && locks_i[ctx_i][slid].valid && locks_i[ctx_i][slid].producer_ref == move_action_i) begin
          s_lo = {1'b0, frame_base_i} + {1'b0, sd.base};
          blo = boundary(offer_start, s_lo, sd, sc.k);
          bhi = boundary(offer_end, s_lo, sd, sc.k);
          if (blo.cut || bhi.cut) offer_partial_err = 1'b1;
        end
      end
    end

    if ((|offer_eligible) && !ext_free_found) offer_conflict = 1'b1;
  end

  wire move_fault = offer_i && current[ctx_i] &&
      (!move_range_ok || (move_pc_i[1:0] != 2'b00) || offer_partial_err);
  assign allow_o = !offer_i || (current[ctx_i] && !move_fault && !offer_conflict) || !stream_i[ctx_i];
  wire move_allocate = offer_i && current[ctx_i] && (|offer_eligible) && allow_o && accepted_i;

  // =========================================================================
  // 2. Vector read request classification (strictly PC-window gated;
  //    ordinary VLEs outside preload PC windows take KIND_BYPASS!)
  // =========================================================================
  logic [4:0] req_first_bit, req_last_bit;
  logic [5:0] req_beat_bytes;
  logic req_mask_contig;
  always_comb begin : comb_v4_req_mask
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

  wire [63:0] req_pc_ext   = {32'd0, req_pc_i};
  wire [63:0] req_pc_delta = req_pc_ext - text_base_i[req_ctx_i];
  wire req_pc_rel_ok = (req_pc_i[1:0] == 2'b00) && (req_pc_ext >= text_base_i[req_ctx_i]) &&
      (req_pc_delta < 64'h0000_0001_0000_0000);
  wire [31:0] req_rel_pc = req_pc_rel_ok ? req_pc_delta[31:0] : 32'hffff_ffff;
  wire [32:0] req_start  = {1'b0, req_addr_i} + 33'(req_first_bit);
  wire [32:0] req_end    = {1'b0, req_addr_i} + 33'(req_last_bit) + 33'd1;

  function automatic logic same_partial(input v4_partial_t p, input v4_inflight_t r);
    return p.valid && r.is_split && (p.has_hi != r.is_line1) &&
        (p.pc == r.pc) && (p.seq == r.seq) && (p.gen == r.gen) &&
        (p.phase == r.phase) && (p.incarnation == r.incarnation) &&
        (p.route == r.route) && (p.chain == r.chain) && (p.slot == r.slot) &&
        (p.side == r.side) && (p.lock_id == r.lock_id) && (p.lock_kind == r.lock_kind) &&
        (p.slice_index == r.slice_index) && (p.row_index == r.row_index) &&
        (p.lock_kind || (p.ext_slot == r.ext_slot && p.ext_ver == r.ext_ver && p.ext_txn == r.ext_txn));
  endfunction

  // Per-consumer geometry & source-lock gate evaluation.
  logic [MAX_CONSUMERS-1:0] cand_in_pc, cand_auth, cand_fault;
  v4_inflight_t cand_rec [MAX_CONSUMERS];

  for (genvar i = 0; i < MAX_CONSUMERS; i++) begin : g_v4_cand
    localparam int CH = i / 2;
    localparam bit SD = i[0];

    wire source_t sc = sources_i[req_ctx_i][CH];
    wire side_t   sd = sc.src[SD];
    wire logic    sk = SD ? chain_binds_i[req_ctx_i][CH].b_kind : chain_binds_i[req_ctx_i][CH].a_kind;
    wire [4:0]    sl = SD ? chain_binds_i[req_ctx_i][CH].b_lock : chain_binds_i[req_ctx_i][CH].a_lock;
    wire v4_source_lock_t lk = locks_i[req_ctx_i][sl];
    wire v4_lock_st_t     ls = lock_st[req_ctx_i][sl];
    wire cons_state_t     cs_raw = cons[req_ctx_i][CH][SD];

    assign cand_in_pc[i] = sc.valid && req_pc_rel_ok &&
        (req_rel_pc >= sd.pc_begin) && (req_rel_pc < sd.pc_end);

    wire [4:0] sel_ext_s = ls.active ? ls.ext_slot : sl_ext_ready_slot[req_ctx_i][sl];
    wire v4_ext_mv_t em = ext_mv[req_ctx_i][sel_ext_s];
    wire ext_vld = ls.active ? (em.valid && em.gen == generation_i[req_ctx_i])
                             : sl_ext_ready_valid[req_ctx_i][sl];
    wire ext_wtd = ls.active ? em.waited : (sl_ext_ready_valid[req_ctx_i][sl] && em.waited);
    wire ext_unc = !em.claimed_mask[sl];
    wire ext_vm  = ls.active ? (em.version == ls.ext_ver) : 1'b1;

    // For kind 0, the MOVE's own event wait is proved by em.waited (exact alloc_key!),
    // while any OTHER depends_mask bits must be satisfied in consumed_i.
    wire [31:0] other_deps = lk.producer_kind ? lk.depends_mask
                                              : (lk.depends_mask & ~(32'd1 << lk.move_event));
    wire deps_met = (consumed_i[req_ctx_i] & other_deps) == other_deps;

    logic ov_conflict;
    always_comb begin
      logic [32:0] lo1, hi1, lo2, hi2;
      lo1 = '0; hi1 = '0; lo2 = '0; hi2 = '0;
      ov_conflict = 1'b0;
      for (int sl2 = 0; sl2 < MAX_LOCKS; sl2++) begin
        if (sl2 != int'(sl) && lock_active_vec[req_ctx_i][sl2]) begin
          lo1 = {1'b0, lk.frame_offset};
          hi1 = lo1 + {1'b0, lk.byte_length};
          lo2 = {1'b0, locks_i[req_ctx_i][sl2].frame_offset};
          hi2 = lo2 + {1'b0, locks_i[req_ctx_i][sl2].byte_length};
          if (lk.temporal_excl_mask[sl2] ||
              ((lo1 < hi2 && lo2 < hi1) && (lk.producer_kind != locks_i[req_ctx_i][sl2].producer_kind)))
            ov_conflict = 1'b1;
        end
      end
    end

    logic geom_ok;
    v4_inflight_t rec_tmp;
    always_comb begin : comb_geom
      cons_state_t cs;
      logic [32:0] rstart, sbase, llo, lhi, delta, k_val;
      logic [31:0] first_sl, bm;
      logic [3:0]  rt;
      logic [63:0] ph, inc;
      geom_ok = 1'b0;
      rec_tmp = '0;
      cs = '0; rstart = '0; sbase = '0; llo = '0; lhi = '0; delta = '0; k_val = '0;
      first_sl = '0; bm = '0;
      ph  = phase_i[req_ctx_i];
      inc = incarnation_i[req_ctx_i][CH];
      rt  = mapping_i[req_ctx_i][sc.slot];
      if (cand_in_pc[i] && req_mask_contig && (req_addr_i[4:0] == 5'd0) &&
          (req_gen_i == generation_i[req_ctx_i]) &&
          (phase_ordinal_i[req_ctx_i] == sc.phase) && (ph != 64'd0) &&
          (inc != 64'd0) && $onehot(rt) && (req_beat_bytes <= sd.bytes)) begin
        rec_tmp.kind        = KIND_PRELOAD;
        rec_tmp.ctx         = req_ctx_i;
        rec_tmp.gen         = req_gen_i;
        rec_tmp.phase       = ph;
        rec_tmp.incarnation = inc;
        rec_tmp.route       = rt;
        rec_tmp.chain       = CH[3:0];
        rec_tmp.slot        = sc.slot;
        rec_tmp.side        = SD;
        rec_tmp.lock_id     = sl;
        rec_tmp.lock_kind   = lk.producer_kind;
        rec_tmp.ext_slot    = sel_ext_s;
        rec_tmp.ext_ver     = ls.active ? ls.ext_ver : em.version;
        rec_tmp.ext_txn     = lk.producer_kind ? 32'd0 : (ls.active ? ls.ext_txn : em.txn);
        rec_tmp.bytes       = sd.bytes;
        rec_tmp.is_split    = (req_beat_bytes < sd.bytes);
        rec_tmp.is_line1    = rec_tmp.is_split && (req_first_bit == 5'd0);
        rec_tmp.n0          = rec_tmp.is_line1 ? (sd.bytes - req_beat_bytes) : req_beat_bytes;
        rec_tmp.n1          = sd.bytes - rec_tmp.n0;
        rstart              = rec_tmp.is_line1 ? (req_end - 33'(sd.bytes)) : req_start;
        rec_tmp.row_addr    = rstart[31:0];
        rec_tmp.beat_addr   = req_addr_i;
        rec_tmp.pc          = req_pc_i;
        rec_tmp.seq         = req_seq_i;
        rec_tmp.sub         = req_sub_i;
        rec_tmp.req_mask    = req_mask_i;

        sbase = {1'b0, frame_base_i} + {1'b0, sd.base};
        llo   = {1'b0, frame_base_i} + {1'b0, lk.frame_offset};
        lhi   = llo + {1'b0, lk.byte_length};
        if (!(rec_tmp.is_split && !rec_tmp.is_line1 && req_last_bit != 5'd31) &&
            rstart >= sbase && rstart >= llo && (rstart + 33'(sd.bytes)) <= lhi &&
            (lk.producer_kind || (rstart >= {1'b0, em.base} && (rstart + 33'(sd.bytes)) <= em.end_addr))) begin
          delta = rstart - sbase;
          k_val = delta / {1'b0, sd.stride};
          if ((delta % {1'b0, sd.stride}) == 33'd0 && k_val < {1'b0, sc.k}) begin
            rec_tmp.slice_index = k_val[31:0] / 32'(sc.slice_k);
            rec_tmp.row_index   = 5'(k_val[31:0] % 32'(sc.slice_k));
            rec_tmp.slice_rows  = slice_row_count(sc.k, sc.slice_k, rec_tmp.slice_index);
            cs = cs_raw;
            if (!cs.active || cs.gen != rec_tmp.gen || cs.phase != ph || cs.incarnation != inc)
              cs = '0;
            first_sl = cs.base_slice;
            bm = (rec_tmp.slice_index == first_sl) ? cs.rows_bm0 : cs.rows_bm1;
            if ((rec_tmp.slice_index == first_sl || rec_tmp.slice_index == (first_sl + 32'd1)) &&
                !bm[rec_tmp.row_index] &&
                (!partial[req_ctx_i].valid || same_partial(partial[req_ctx_i], rec_tmp))) begin
              geom_ok = 1'b1;
            end
          end
        end
      end
    end

    assign cand_rec[i] = rec_tmp;

    cu_v4_source_lock_gate u_req_gate (
      .ctx_current_i(current[req_ctx_i]),
      .req_fire_i(req_fire_i),
      .in_preload_pc_i(cand_in_pc[i]),
      .side_kind_i(sk),
      .lock_valid_i(lk.valid),
      .lock_kind_i(lk.producer_kind),
      .lock_done_now_i(sl_done_now[req_ctx_i][sl]),
      .deps_met_i(deps_met),
      .deps_latched_i(ls.deps_latched),
      .lock_active_i(lock_active_vec[req_ctx_i][sl]),
      .rem_nz_i(ls.rem_rows != 37'd0),
      .overlap_conflict_i(ov_conflict),
      .ext_valid_i(ext_vld),
      .ext_waited_i(ext_wtd),
      .ext_unclaimed_i(ext_unc),
      .ext_ver_match_i(ext_vm),
      .ext_unclaimed_active_phase_i(1'b0),
      .local_row_cov_i(1'b0),
      .geom_win_ok_i(geom_ok),
      .store_older_i(1'b0),
      .fill_fire_i(1'b0),
      .rem_is_one_i(1'b0),
      .bypass_o(),
      .req_auth_o(cand_auth[i]),
      .req_fault_o(cand_fault[i]),
      .rsp_auth_o(),
      .release_o(),
      .store_block_o()
    );
  end

  wire req_in_preload_pc = |cand_in_pc;
  wire req_bypass_gate;
  cu_v4_source_lock_gate u_bypass_gate (
    .ctx_current_i(current[req_ctx_i]),
    .req_fire_i(req_fire_i),
    .in_preload_pc_i(req_in_preload_pc),
    .side_kind_i(1'b0), .lock_valid_i(1'b0), .lock_kind_i(1'b0), .lock_done_now_i(1'b0),
    .deps_met_i(1'b0), .deps_latched_i(1'b0), .lock_active_i(1'b0), .rem_nz_i(1'b0),
    .overlap_conflict_i(1'b0), .ext_valid_i(1'b0), .ext_waited_i(1'b0),
    .ext_unclaimed_i(1'b0), .ext_ver_match_i(1'b0), .ext_unclaimed_active_phase_i(1'b0),
    .local_row_cov_i(1'b0), .geom_win_ok_i(1'b0), .store_older_i(1'b0),
    .fill_fire_i(1'b0), .rem_is_one_i(1'b0),
    .bypass_o(req_bypass_gate),
    .req_auth_o(), .req_fault_o(), .rsp_auth_o(), .release_o(), .store_block_o()
  );

  logic req_fault;
  v4_inflight_t req_latched;
  always_comb begin : comb_v4_classify
    req_latched = '0;
    for (int i = 0; i < MAX_CONSUMERS; i++) begin
      if (cand_auth[i]) req_latched = cand_rec[i];
    end
    req_fault = req_fire_i && current[req_ctx_i] &&
        ((req_in_preload_pc && !$onehot(cand_auth)) || (inflight.kind != KIND_NONE));
    if (!current[req_ctx_i] || req_bypass_gate || !req_in_preload_pc || req_fault) begin
      req_latched = '0;
      req_latched.kind = (req_fault || !ctx_active[req_ctx_i]) ? KIND_FAULT : KIND_BYPASS;
      req_latched.ctx  = req_ctx_i;
      req_latched.gen  = req_gen_i;
      req_latched.seq  = req_seq_i;
      req_latched.sub  = req_sub_i;
    end
  end

  wire req_preload_fire = req_fire_i && current[req_ctx_i] && !req_fault &&
                          (req_latched.kind == KIND_PRELOAD);

  // =========================================================================
  // 3. Vector read response verification (including per-row local byte
  //    provenance & external validity re-check!), cross-line assembly, W3 fill
  // =========================================================================
  wire rsp_c = inflight.ctx;
  wire [3:0] rsp_ch = inflight.chain;
  wire [3:0] rsp_ch_safe = (rsp_ch < 4'(MAX_CHAINS)) ? rsp_ch : 4'd0;
  wire rsp_s = inflight.side;
  wire [4:0] rsp_sl = inflight.lock_id;
  wire [4:0] rsp_es = inflight.ext_slot;
  wire v4_source_lock_t rsp_lk = locks_i[rsp_c][rsp_sl];
  wire v4_lock_st_t     rsp_ls = lock_st[rsp_c][rsp_sl];
  wire v4_ext_mv_t      rsp_em = ext_mv[rsp_c][rsp_es];
  wire rsp_sk = rsp_s ? chain_binds_i[rsp_c][rsp_ch_safe].b_kind
                      : chain_binds_i[rsp_c][rsp_ch_safe].a_kind;

  // Check exact per-byte bank-visible local provenance for every active byte
  // in this response beat against [writer_pc_begin, writer_pc_end) (BLOCKER-1 & 4).
  logic rsp_local_cov_ok;
  always_comb begin : comb_v4_rsp_local_cov
    logic [32:0] b_addr, b_off;
    logic [31:0] wpc;
    b_addr = '0; b_off = '0; wpc = '0;
    rsp_local_cov_ok = (inflight.req_mask != 32'd0);
    for (int b = 0; b < 32; b++) begin
      if (inflight.req_mask[b]) begin
        b_addr = {1'b0, inflight.beat_addr} + 33'(b);
        if (b_addr < {1'b0, frame_base_i} || b_addr >= frame_end[rsp_c]) begin
          rsp_local_cov_ok = 1'b0;
        end else begin
          b_off = b_addr - {1'b0, frame_base_i};
          if (b_off >= 33'(FRAME_BYTES_MAX)) begin
            rsp_local_cov_ok = 1'b0;
          end else begin
            wpc = {20'd0, loc_pc[rsp_c][b_off[14:0]], 2'b00};
            if (!loc_valid[rsp_c][b_off[14:5]][b_off[4:0]] ||
                wpc < rsp_lk.writer_pc_begin || wpc >= rsp_lk.writer_pc_end) begin
              rsp_local_cov_ok = 1'b0;
            end
          end
        end
      end
    end
  end

  logic rsp_win_ok;
  logic [31:0] rsp_eff_base, rsp_eff_bm0, rsp_eff_bm1;
  always_comb begin : comb_v4_rsp_win
    cons_state_t cs;
    cs = cons[rsp_c][rsp_ch_safe][rsp_s];
    if (cs.active && (cs.gen == generation_i[rsp_c]) &&
        (cs.phase == inflight.phase) && (cs.incarnation == inflight.incarnation)) begin
      rsp_eff_base = cs.base_slice;
      rsp_eff_bm0  = cs.rows_bm0;
      rsp_eff_bm1  = cs.rows_bm1;
    end else begin
      rsp_eff_base = 32'd0;
      rsp_eff_bm0  = 32'd0;
      rsp_eff_bm1  = 32'd0;
    end
    rsp_win_ok = (inflight.slice_index == rsp_eff_base && !rsp_eff_bm0[inflight.row_index]) ||
                 (inflight.slice_index == (rsp_eff_base + 32'd1) && !rsp_eff_bm1[inflight.row_index]);
  end

  wire rsp_partial_match = same_partial(partial[rsp_c], inflight);
  wire rsp_partial_ok    = !partial[rsp_c].valid || rsp_partial_match;
  wire rsp_identity = (rsp_ctx_i == rsp_c) && (rsp_gen_i == inflight.gen) &&
                      (rsp_seq_i == inflight.seq) && (rsp_sub_i == inflight.sub);
  wire rsp_preload_active = rsp_valid_i && read_pending[rsp_c] && !draining[rsp_c];

  wire rsp_gate_auth, half_release;
  wire fill_fire;
  cu_v4_source_lock_gate u_rsp_gate (
    .ctx_current_i(current[rsp_c]),
    .req_fire_i(1'b0), .in_preload_pc_i(1'b0),
    .side_kind_i(rsp_sk),
    .lock_valid_i(rsp_lk.valid),
    .lock_kind_i(rsp_lk.producer_kind),
    .lock_done_now_i(1'b0),
    .deps_met_i(1'b0),
    .deps_latched_i(rsp_ls.deps_latched),
    .lock_active_i(lock_active_vec[rsp_c][rsp_sl]),
    .rem_nz_i(rsp_ls.rem_rows != 37'd0),
    .overlap_conflict_i(1'b0),
    .ext_valid_i(rsp_em.valid && (rsp_em.gen == generation_i[rsp_c])),
    .ext_waited_i(rsp_em.waited),
    .ext_unclaimed_i(1'b0),
    .ext_ver_match_i(rsp_em.version == rsp_ls.ext_ver && rsp_ls.ext_ver == inflight.ext_ver),
    .ext_unclaimed_active_phase_i(1'b0),
    .local_row_cov_i(rsp_local_cov_ok),
    .geom_win_ok_i(1'b0),
    .store_older_i(1'b0),
    .fill_fire_i(fill_fire),
    .rem_is_one_i(rsp_ls.rem_rows == 37'd1),
    .bypass_o(), .req_auth_o(), .req_fault_o(),
    .rsp_auth_o(rsp_gate_auth),
    .release_o(half_release),
    .store_block_o()
  );

  wire rsp_preload_auth = rsp_preload_active && rsp_gate_auth &&
      rsp_identity && (inflight.gen == generation_i[rsp_c]) &&
      rsp_match_i && ((rsp_mask_i & inflight.req_mask) == inflight.req_mask) &&
      (phase_i[rsp_c] == inflight.phase) && (inflight.phase != 64'd0) &&
      (phase_ordinal_i[rsp_c] != 6'h3f) &&
      (phase_ordinal_i[rsp_c] == sources_i[rsp_c][rsp_ch_safe].phase) &&
      (mapping_i[rsp_c][inflight.slot] == inflight.route) && $onehot(inflight.route) &&
      (incarnation_i[rsp_c][rsp_ch_safe] == inflight.incarnation) && (inflight.incarnation != 64'd0) &&
      rsp_win_ok && rsp_partial_ok;

  wire rsp_bypass_mismatch = rsp_valid_i && (inflight.kind == KIND_BYPASS) &&
      current[rsp_ctx_i] &&
      ((rsp_ctx_i != inflight.ctx) || (rsp_gen_i != inflight.gen) ||
       (rsp_seq_i != inflight.seq) || (rsp_sub_i != inflight.sub));
  wire rsp_unexpected = rsp_valid_i && (inflight.kind == KIND_NONE) && current[rsp_ctx_i];
  wire rsp_fault_ctx_mismatch = rsp_valid_i && (inflight.kind == KIND_FAULT) &&
      current[rsp_ctx_i] && (rsp_ctx_i != inflight.ctx);
  wire rsp_preload_fault = rsp_preload_active && !rsp_preload_auth;
  wire rsp_fault = rsp_preload_fault || rsp_bypass_mismatch || rsp_unexpected || rsp_fault_ctx_mismatch;

  assign fault_o = move_fault || req_fault || rsp_fault || (|store_fault);

  // Extract and pack bytes for this beat into [255:0] with upper bytes zeroed.
  logic [255:0] beat_packed, assembled_data;
  always_comb begin : comb_v4_pack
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
  wire fill_offer = rsp_completes_row && !rsp_fault &&
      !(req_fault && req_ctx_i == rsp_c) && !(move_fault && ctx_i == rsp_c);
  assign stall_o = fill_offer && !fill_ready_i;
  assign fill_fire = fill_offer && fill_ready_i;

  // Read-only V4 probe wires (tapped in cu_probe_inc.svh; zero feedback to functional logic).
  wire        rsp_is_preload      = rsp_preload_auth && !rsp_fault && !stall_o &&
      !(req_fault && req_ctx_i == rsp_c) && !(move_fault && ctx_i == rsp_c);
  wire        rsp_source_kind     = rsp_is_preload ? inflight.lock_kind : 1'b0;
  wire [5:0]  rsp_source_lock_id  = rsp_is_preload ? {1'b0, rsp_sl} : 6'h3f;
  wire        rsp_side_obs        = rsp_is_preload ? rsp_s : 1'b0;
  wire [31:0] rsp_move_txn        = rsp_is_preload ? (inflight.lock_kind ? 32'd0 : inflight.ext_txn) : 32'd0;
  wire        rsp_ctx_obs         = rsp_is_preload ? rsp_c : 1'b0;
  wire        fill_is_preload     = fill_fire;
  wire        fill_source_kind    = fill_fire ? inflight.lock_kind : 1'b0;
  wire [5:0]  fill_source_lock_id = fill_fire ? {1'b0, rsp_sl} : 6'h3f;
  wire        fill_side           = fill_fire ? rsp_s : 1'b0;
  wire [31:0] fill_move_txn       = fill_fire ? (inflight.lock_kind ? 32'd0 : inflight.ext_txn) : 32'd0;
  wire        fill_ctx_obs        = fill_fire ? rsp_c : 1'b0;

  always_comb begin : comb_v4_fill_out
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
      // Local producers NEVER forge a synthetic MOVE ID (move_txn = 0).
      fill_o.txn                  = inflight.lock_kind ? 32'd0 : inflight.ext_txn;
      fill_o.seq                  = inflight.seq;
      fill_o.side                 = rsp_s;
      fill_o.row_index            = inflight.row_index;
      fill_o.bytes                = inflight.bytes;
      fill_o.data                 = assembled_data;
    end
  end

  // Next 2-slice sliding window state upon fill_fire.
  logic [31:0] next_base_slice, next_bm0, next_bm1;
  always_comb begin : comb_v4_next_window
    logic [31:0] bm0_u, bm1_u, full0, full1;
    source_t sc;
    sc = sources_i[rsp_c][rsp_ch_safe];
    bm0_u = rsp_eff_bm0;
    bm1_u = rsp_eff_bm1;
    if (inflight.slice_index == rsp_eff_base) bm0_u[inflight.row_index] = 1'b1;
    else                                      bm1_u[inflight.row_index] = 1'b1;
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
  always_ff @(posedge clk) begin : seq_v4_state
    if (!rst_n) begin
      inflight <= '0;
      ext_ver_cnt <= '0;
      phase_closed_mask <= '0;
      lock_done_valid <= '0;
      lock_done_phase <= '0;
      lock_done_inc <= '0;
      lock_ran_in_phase <= '0;
      for (int c = 0; c < 2; c++) begin
        partial[c] <= '0;
        for (int m = 0; m < MAX_EXT_SLOTS; m++) ext_mv[c][m] <= '0;
        for (int sl = 0; sl < MAX_LOCKS; sl++) lock_st[c][sl] <= '0;
        for (int ch = 0; ch < MAX_CHAINS; ch++) begin
          cons[c][ch][0] <= '0;
          cons[c][ch][1] <= '0;
        end
        // verilator unroll_disable
        for (int w = 0; w < FRAME_WORDS; w++) loc_valid[c][w] <= 32'd0;
      end
    end else begin
      for (int c = 0; c < 2; c++) begin
        if (entry_i[c] || cancel_i[c]) begin
          partial[c] <= '0;
          phase_closed_mask[c] <= '0;
          lock_done_valid[c] <= '0;
          lock_done_phase[c] <= '0;
          lock_done_inc[c] <= '0;
          lock_ran_in_phase[c] <= '0;
          for (int m = 0; m < MAX_EXT_SLOTS; m++) ext_mv[c][m] <= '0;
          for (int sl = 0; sl < MAX_LOCKS; sl++) lock_st[c][sl] <= '0;
          for (int ch = 0; ch < MAX_CHAINS; ch++) begin
            cons[c][ch][0] <= '0;
            cons[c][ch][1] <= '0;
          end
          // verilator unroll_disable
          for (int w = 0; w < FRAME_WORDS; w++) loc_valid[c][w] <= 32'd0;
        end else if (current[c]) begin
          logic        s_w0_v, s_w1_v, v_w0_v, v_w1_v;
          logic [9:0]  s_w0, s_w1, v_w0, v_w1;
          logic [31:0] s_set0, s_clr0, s_set1, s_clr1;
          logic [31:0] v_set0, v_clr0, v_set1, v_clr1;
          logic        do_move_clr, do_rel_clr, do_phase_clr;
          logic [9:0]  next_closed_clr;
          logic [32:0] mlo, mhi, rlo, rhi;

          s_w0_v = 1'b0; s_w1_v = 1'b0; v_w0_v = 1'b0; v_w1_v = 1'b0;
          s_w0 = 10'd0; s_w1 = 10'd0; v_w0 = 10'd0; v_w1 = 10'd0;
          s_set0 = 32'd0; s_clr0 = 32'd0; s_set1 = 32'd0; s_clr1 = 32'd0;
          v_set0 = 32'd0; v_clr0 = 32'd0; v_set1 = 32'd0; v_clr1 = 32'd0;
          do_move_clr = 1'b0; do_rel_clr = 1'b0; do_phase_clr = 1'b0;
          next_closed_clr = 10'd0;
          mlo = 33'd0; mhi = 33'd0; rlo = 33'd0; rhi = 33'd0;

          // 4a. Expire split partial buffer on phase/gen/incarnation invalidation.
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

          // 4b. Permanent W6 wait latch on exact (event_id, seq, event_generation).
          if (wait_rel_valid_i[c] && wait_rel_ok_i[c]) begin
            for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
              if (ext_mv[c][m].valid && (ext_mv[c][m].gen == generation_i[c]) &&
                  (64'(ext_mv[c][m].event_id) == wait_rel_key_i[c].local_event_id) &&
                  (ext_mv[c][m].key_seq == wait_rel_key_i[c].seq) &&
                  (ext_mv[c][m].key_ev_gen == wait_rel_key_i[c].event_generation)) begin
                ext_mv[c][m].waited <= 1'b1;
              end
            end
          end

          // 4c. Bank-visible scalar store provenance update + unclaimed ext_mv clobber (ADVISORY-R2-1).
          if (s_vis_valid_i[c] && (s_vis_gen_i[c] == generation_i[c])) begin
            logic [63:0] spc_ext, spc_rel;
            logic spc_ok;
            logic [32:0] sa_lo, sa_hi;
            spc_ext = {32'd0, s_vis_pc_i[c]};
            spc_rel = spc_ext - text_base_i[c];
            spc_ok  = (s_vis_pc_i[c][1:0] == 2'b00) && (spc_ext >= text_base_i[c]) && (spc_rel < 64'd4096);
            sa_lo   = {1'b0, s_vis_addr_i[c]};
            sa_hi   = sa_lo + 33'(s_vis_bc_i[c]);
            for (int b = 0; b < 4; b++) begin
              if (b < int'(s_vis_bc_i[c])) begin
                logic [32:0] ba, bo;
                ba = sa_lo + 33'(b);
                if (ba >= {1'b0, frame_base_i} && ba < frame_end[c]) begin
                  bo = ba - {1'b0, frame_base_i};
                  if (bo < 33'(FRAME_BYTES_MAX)) begin
                    if (!s_w0_v || (bo[14:5] == s_w0)) begin
                      s_w0_v = 1'b1;
                      s_w0   = bo[14:5];
                      if (spc_ok) s_set0[bo[4:0]] = 1'b1;
                      else        s_clr0[bo[4:0]] = 1'b1;
                    end else begin
                      s_w1_v = 1'b1;
                      s_w1   = bo[14:5];
                      if (spc_ok) s_set1[bo[4:0]] = 1'b1;
                      else        s_clr1[bo[4:0]] = 1'b1;
                    end
                    if (spc_ok) loc_pc[c][bo[14:0]] <= spc_rel[11:2];
                  end
                end
              end
            end
            for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
              if (ext_mv[c][m].valid && (ext_mv[c][m].active_mask == 32'd0) &&
                  sa_lo < ext_mv[c][m].end_addr && {1'b0, ext_mv[c][m].base} < sa_hi) begin
                ext_mv[c][m].valid <= 1'b0;
              end
            end
          end

          // 4d. Bank-visible vector store provenance update + unclaimed ext_mv clobber.
          if (v_vis_valid_i[c] && (v_vis_gen_i[c] == generation_i[c]) && (v_vis_mask_i[c] != 32'd0)) begin
            logic [63:0] vpc_ext, vpc_rel;
            logic vpc_ok;
            logic [32:0] va_lo, va_hi;
            vpc_ext = {32'd0, v_vis_pc_i[c]};
            vpc_rel = vpc_ext - text_base_i[c];
            vpc_ok  = (v_vis_pc_i[c][1:0] == 2'b00) && (vpc_ext >= text_base_i[c]) && (vpc_rel < 64'd4096);
            va_lo   = {1'b0, v_vis_addr_i[c]};
            va_hi   = va_lo + 33'd32;
            for (int b = 0; b < 32; b++) begin
              if (v_vis_mask_i[c][b]) begin
                logic [32:0] ba, bo;
                ba = va_lo + 33'(b);
                if (ba >= {1'b0, frame_base_i} && ba < frame_end[c]) begin
                  bo = ba - {1'b0, frame_base_i};
                  if (bo < 33'(FRAME_BYTES_MAX)) begin
                    if (!v_w0_v || (bo[14:5] == v_w0)) begin
                      v_w0_v = 1'b1;
                      v_w0   = bo[14:5];
                      if (vpc_ok) v_set0[bo[4:0]] = 1'b1;
                      else        v_clr0[bo[4:0]] = 1'b1;
                    end else begin
                      v_w1_v = 1'b1;
                      v_w1   = bo[14:5];
                      if (vpc_ok) v_set1[bo[4:0]] = 1'b1;
                      else        v_clr1[bo[4:0]] = 1'b1;
                    end
                    if (vpc_ok) loc_pc[c][bo[14:0]] <= vpc_rel[11:2];
                  end
                end
              end
            end
            for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
              if (ext_mv[c][m].valid && (ext_mv[c][m].active_mask == 32'd0) &&
                  |(v_vis_mask_i[c] & lanes_in(v_vis_addr_i[c], {1'b0, ext_mv[c][m].base}, ext_mv[c][m].end_addr))) begin
                ext_mv[c][m].valid <= 1'b0;
              end
            end
          end

          // 4e. EVERY accepted inbound MOVE (preload OR non-preload!) clobbers local
          //     provenance & overlapping unclaimed ext_mv slots (BLOCKER-5b).
          if (any_in_accept_i && (ctx_i == 1'(c)) && move_range_ok) begin
            do_move_clr = 1'b1;
            mlo = offer_start - {1'b0, frame_base_i};
            mhi = offer_end   - {1'b0, frame_base_i};
            for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
              if (ext_mv[c][m].valid && (ext_mv[c][m].active_mask == 32'd0) &&
                  offer_start < ext_mv[c][m].end_addr && {1'b0, ext_mv[c][m].base} < offer_end) begin
                ext_mv[c][m].valid <= 1'b0;
              end
            end
          end

          // 4f. Allocate pool slot for newly accepted preload-eligible inbound MOVE.
          if (move_allocate && (ctx_i == 1'(c))) begin
            logic [31:0] next_ver;
            next_ver = ext_ver_cnt[c] + 32'd1;
            ext_ver_cnt[c] <= next_ver;
            ext_mv[c][ext_free_slot] <= '{
              valid:         1'b1,
              waited:        1'b0,
              action_idx:    move_action_i,
              event_id:      event_i,
              key_seq:       move_key_i.seq,
              key_ev_gen:    move_key_i.event_generation,
              base:          base_i,
              end_addr:      offer_end,
              txn:           move_txn_i,
              gen:           generation_i[c],
              version:       next_ver,
              eligible_mask: offer_eligible,
              claimed_mask:  32'd0,
              active_mask:   32'd0,
              done_mask:     32'd0
            };
          end

          // 4g. Activate lock on first accepted preload read request (or update min read seq).
          if (req_preload_fire && (req_ctx_i == 1'(c))) begin
            logic [4:0] rsl;
            logic [4:0] res;
            rsl = req_latched.lock_id;
            res = req_latched.ext_slot;
            lock_ran_in_phase[c][rsl] <= 1'b1;
            if (!lock_st[c][rsl].active) begin
              lock_st[c][rsl] <= '{
                active:         1'b1,
                deps_latched:   1'b1,
                ext_slot:       res,
                ext_ver:        req_latched.ext_ver,
                ext_txn:        req_latched.ext_txn,
                rem_rows:       locks_i[c][rsl].expected_reads,
                first_read_seq: req_seq_i
              };
              if (!req_latched.lock_kind) begin
                ext_mv[c][res].active_mask[rsl] <= 1'b1;
                ext_mv[c][res].claimed_mask <= ext_mv[c][res].claimed_mask |
                    (32'd1 << rsl) | locks_i[c][rsl].temporal_excl_mask;
              end
            end else if (op_older(req_seq_i, lock_st[c][rsl].first_read_seq)) begin
              lock_st[c][rsl].first_read_seq <= req_seq_i;
            end
          end

          // 4h. Split 2-beat first-half buffering.
          if (rsp_buffers_half && (rsp_c == 1'(c))) begin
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
              lock_id:     rsp_sl,
              lock_kind:   inflight.lock_kind,
              ext_slot:    rsp_es,
              ext_ver:     inflight.ext_ver,
              ext_txn:     inflight.ext_txn,
              slice_index: inflight.slice_index,
              row_index:   inflight.row_index,
              seq:         inflight.seq,
              pc:          inflight.pc,
              data:        beat_packed
            };
          end

          // 4i. Completed row accepted by W3 -> advance consumer window & decrement lock rem_rows.
          if (fill_fire && (rsp_c == 1'(c))) begin
            cons[c][rsp_ch_safe][rsp_s] <= '{
              active:      1'b1,
              gen:         inflight.gen,
              phase:       inflight.phase,
              incarnation: inflight.incarnation,
              base_slice:  next_base_slice,
              rows_bm0:    next_bm0,
              rows_bm1:    next_bm1
            };
            if (inflight.is_split) partial[c] <= '0;
            if (half_release) begin
              logic [3:0] fc_rel;
              fc_rel = (rsp_lk.first_chain < 4'(MAX_CHAINS)) ? rsp_lk.first_chain : 4'd0;
              lock_st[c][rsp_sl] <= '0;
              lock_done_valid[c][rsp_sl] <= 1'b1;
              lock_done_phase[c][rsp_sl] <= phase_ordinal_i[c];
              lock_done_inc[c][rsp_sl]   <= incarnation_i[c][fc_rel];
              if (!inflight.lock_kind) begin
                logic [31:0] new_act, new_done, rem_elig;
                new_act  = ext_mv[c][rsp_es].active_mask & ~(32'd1 << rsp_sl);
                new_done = ext_mv[c][rsp_es].done_mask | (32'd1 << rsp_sl);
                rem_elig = ext_mv[c][rsp_es].eligible_mask &
                           ~(ext_mv[c][rsp_es].claimed_mask | sl_done_now[c] | (32'd1 << rsp_sl));
                ext_mv[c][rsp_es].active_mask <= new_act;
                ext_mv[c][rsp_es].done_mask   <= new_done;
                // Reclaim pool slot immediately when all non-temporal eligible locks finished.
                if (new_act == 32'd0 && rem_elig == 32'd0) ext_mv[c][rsp_es].valid <= 1'b0;
              end else begin
                do_rel_clr = 1'b1;
                rlo = {1'b0, rsp_lk.frame_offset};
                rhi = rlo + {1'b0, rsp_lk.byte_length};
              end
            end else begin
              lock_st[c][rsp_sl].rem_rows <= lock_st[c][rsp_sl].rem_rows - 37'd1;
            end
          end else if ((rsp_preload_fault && rsp_identity && (rsp_c == 1'(c)) && partial[c].valid &&
                        partial[c].seq == inflight.seq) ||
                       (req_fault && (req_ctx_i == 1'(c)) && partial[c].valid &&
                        (partial[c].seq == req_seq_i || req_in_preload_pc))) begin
            partial[c] <= '0;
          end

          // 4j. Phase release: close phase monotonically, clear ran local locks, reclaim closed ext_mv.
          if (phase_rel_i[c]) begin
            logic [9:0] next_closed;
            do_phase_clr = 1'b1;
            next_closed = phase_closed_mask[c];
            if (phase_ordinal_i[c] < 6'd10) next_closed[phase_ordinal_i[c][3:0]] = 1'b1;
            next_closed_clr = next_closed;
            phase_closed_mask[c] <= next_closed;
            lock_done_valid[c] <= '0;
            lock_ran_in_phase[c] <= '0;
            // Reclaim ext_mv slots whose eligible locks are all in closed phases & active_mask == 0.
            for (int m = 0; m < MAX_EXT_SLOTS; m++) begin
              if (ext_mv[c][m].valid && (ext_mv[c][m].active_mask == 32'd0)) begin
                logic has_future_elig;
                has_future_elig = 1'b0;
                for (int sl = 0; sl < MAX_LOCKS; sl++) begin
                  if (ext_mv[c][m].eligible_mask[sl] && !ext_mv[c][m].claimed_mask[sl] &&
                      |(locks_i[c][sl].phase_mask & ~next_closed)) begin
                    has_future_elig = 1'b1;
                  end
                end
                if (!has_future_elig) ext_mv[c][m].valid <= 1'b0;
              end
            end
          end

          // Single unified loc_valid update (exact 4c -> 4d -> 4e -> 4i -> 4j priority, no AST unroll).
          if (do_move_clr || do_rel_clr || do_phase_clr) begin
            // verilator unroll_disable
            for (int w = 0; w < FRAME_WORDS; w++) begin
              logic [31:0] w_val;
              logic [32:0] wlo, whi;
              w_val = loc_valid[c][w];
              wlo = {18'd0, w[9:0], 5'd0};
              whi = wlo + 33'd32;
              if (s_w0_v && (w[9:0] == s_w0)) w_val = (w_val | s_set0) & ~s_clr0;
              if (s_w1_v && (w[9:0] == s_w1)) w_val = (w_val | s_set1) & ~s_clr1;
              if (v_w0_v && (w[9:0] == v_w0)) w_val = (w_val | v_set0) & ~v_clr0;
              if (v_w1_v && (w[9:0] == v_w1)) w_val = (w_val | v_set1) & ~v_clr1;
              if (do_move_clr && (wlo < mhi && whi > mlo)) begin
                logic [31:0] cmask;
                cmask = (wlo >= mlo ? 32'hffff_ffff : (32'hffff_ffff << 5'(mlo - wlo))) &
                        (whi <= mhi ? 32'hffff_ffff : (32'hffff_ffff >> 5'(whi - mhi)));
                w_val = w_val & ~cmask;
              end
              if (do_rel_clr && (wlo < rhi && whi > rlo)) begin
                logic [31:0] clr_m, keep_m;
                clr_m = (wlo >= rlo ? 32'hffff_ffff : (32'hffff_ffff << 5'(rlo - wlo))) &
                        (whi <= rhi ? 32'hffff_ffff : (32'hffff_ffff >> 5'(whi - rhi)));
                keep_m = 32'd0;
                // verilator unroll_disable
                for (int sl2 = 0; sl2 < MAX_LOCKS; sl2++) begin
                  if (sl2 != int'(rsp_sl) && locks_i[c][sl2].valid &&
                      locks_i[c][sl2].producer_kind && !rsp_lk.temporal_excl_mask[sl2] &&
                      !sl_done_now[c][sl2] &&
                      (|(locks_i[c][sl2].phase_mask & ~phase_closed_mask[c]))) begin
                    logic [32:0] p2_lo, p2_hi;
                    p2_lo = {1'b0, locks_i[c][sl2].frame_offset};
                    p2_hi = p2_lo + {1'b0, locks_i[c][sl2].byte_length};
                    if (wlo < p2_hi && whi > p2_lo) begin
                      keep_m = keep_m |
                          ((wlo >= p2_lo ? 32'hffff_ffff : (32'hffff_ffff << 5'(p2_lo - wlo))) &
                           (whi <= p2_hi ? 32'hffff_ffff : (32'hffff_ffff >> 5'(whi - p2_hi))));
                    end
                  end
                end
                w_val = w_val & ~(clr_m & ~keep_m);
              end
              if (do_phase_clr) begin
                // verilator unroll_disable
                for (int sl = 0; sl < MAX_LOCKS; sl++) begin
                  if (lock_ran_in_phase[c][sl] && locks_i[c][sl].valid && locks_i[c][sl].producer_kind &&
                      ((locks_i[c][sl].phase_mask & ~next_closed_clr) == 10'd0) &&
                      !lock_active_vec[c][sl]) begin
                    logic [32:0] llo, lhi;
                    llo = {1'b0, locks_i[c][sl].frame_offset};
                    lhi = llo + {1'b0, locks_i[c][sl].byte_length};
                    if (wlo < lhi && whi > llo) begin
                      logic [31:0] pclr_m, pkeep_m;
                      pclr_m = (wlo >= llo ? 32'hffff_ffff : (32'hffff_ffff << 5'(llo - wlo))) &
                               (whi <= lhi ? 32'hffff_ffff : (32'hffff_ffff >> 5'(whi - lhi)));
                      pkeep_m = 32'd0;
                      // verilator unroll_disable
                      for (int sl2 = 0; sl2 < MAX_LOCKS; sl2++) begin
                        if (sl2 != sl && locks_i[c][sl2].valid && locks_i[c][sl2].producer_kind &&
                            !locks_i[c][sl].temporal_excl_mask[sl2] &&
                            (|(locks_i[c][sl2].phase_mask & ~next_closed_clr))) begin
                          logic [32:0] q2_lo, q2_hi;
                          q2_lo = {1'b0, locks_i[c][sl2].frame_offset};
                          q2_hi = q2_lo + {1'b0, locks_i[c][sl2].byte_length};
                          if (wlo < q2_hi && whi > q2_lo) begin
                            pkeep_m = pkeep_m |
                                ((wlo >= q2_lo ? 32'hffff_ffff : (32'hffff_ffff << 5'(q2_lo - wlo))) &
                                 (whi <= q2_hi ? 32'hffff_ffff : (32'hffff_ffff >> 5'(whi - q2_hi))));
                          end
                        end
                      end
                      w_val = w_val & ~(pclr_m & ~pkeep_m);
                    end
                  end
                end
              end
              loc_valid[c][w] <= w_val;
            end
          end else begin
            // Fast path (no bulk clear): update only the 1..4 words touched by 4c/4d, merging collisions.
            if (s_w0_v) begin
              logic [31:0] wv;
              wv = (loc_valid[c][s_w0] | s_set0) & ~s_clr0;
              if (v_w0_v && (v_w0 == s_w0)) wv = (wv | v_set0) & ~v_clr0;
              if (v_w1_v && (v_w1 == s_w0)) wv = (wv | v_set1) & ~v_clr1;
              loc_valid[c][s_w0] <= wv;
            end
            if (s_w1_v) begin
              logic [31:0] wv;
              wv = (loc_valid[c][s_w1] | s_set1) & ~s_clr1;
              if (v_w0_v && (v_w0 == s_w1)) wv = (wv | v_set0) & ~v_clr0;
              if (v_w1_v && (v_w1 == s_w1)) wv = (wv | v_set1) & ~v_clr1;
              loc_valid[c][s_w1] <= wv;
            end
            if (v_w0_v && !(s_w0_v && (s_w0 == v_w0)) && !(s_w1_v && (s_w1 == v_w0))) begin
              loc_valid[c][v_w0] <= (loc_valid[c][v_w0] | v_set0) & ~v_clr0;
            end
            if (v_w1_v && !(s_w0_v && (s_w0 == v_w1)) && !(s_w1_v && (s_w1 == v_w1))) begin
              loc_valid[c][v_w1] <= (loc_valid[c][v_w1] | v_set1) & ~v_clr1;
            end
          end
        end
      end

      // Global in-flight read slot update (matches R5 drain & foreign-echo isolation).
      if (rsp_valid_i && !stall_o && (inflight.kind != KIND_PRELOAD || rsp_identity)) begin
        if (inflight.kind != KIND_NONE &&
            !(inflight.kind == KIND_FAULT && rsp_ctx_i != inflight.ctx))
          inflight <= '0;
      end else if (draining[rsp_c]) begin
        inflight.draining <= 1'b1;
      end

      if (req_fire_i && (inflight.kind == KIND_NONE)) inflight <= req_latched;
    end
  end
endmodule
`endif
