// T004: Tile-private descriptor tags (not MFE segment wire tags). One accept per descriptor.
// The owner of W6 allocation must provide an irrevocable completion reservation before accept.
// Cold reset is legal only with a quiescent MFE/link; never use it for a Task cancellation.
`timescale 1ns/1ps
module cu_move_ledger import c033_event_pkg::*; #(
  parameter int CONTEXTS=2, parameter int EVENTS=32, parameter int INSTANCES=1
)(
  // Non-MFE actions reserve the same reliable terminal resource at their physical grant/open.
  input logic submit_move_i, input logic [31:0] dependencies_i,
  input logic [CONTEXTS-1:0] cancel_context_i, release_context_i,
  input logic [CONTEXTS-1:0] local_settled_i,
  input owner_t [CONTEXTS-1:0] live_owner_i,
  input event_key_t [CONTEXTS-1:0] context_release_key_i,
  output logic reserve_request_o,
  input logic clk, rst_n,
  input logic submit_valid_i, mfe_ready_i, reserve_ready_i, order_ok_i,
  input owner_t submit_owner_i, input word_t program_epoch_i, frame_gen_i, binding_gen_i,
  input logic [4:0] submit_event_i, input logic inbound_i,
  input word_t backing_i, input logic [31:0] range_start_i, range_bytes_i,
  output logic submit_fault_o, desc_valid_o, accept_o, output logic [31:0] txn_o,
  output event_key_t alloc_key_o,
  input logic terminal_i, terminal_move_i, input logic [31:0] terminal_txn_i, input logic terminal_ok_i,
  output logic stale_terminal_o,
  output logic publish_valid_o, input logic publish_ready_i, output event_key_t publish_key_o,
  output owner_t publish_owner_o, output word_t publish_program_epoch_o,publish_frame_gen_o,publish_binding_gen_o,
  output logic publish_ok_o,
  input logic wait_valid_i, w6_wait_accept_i, input owner_t wait_owner_i, input logic [4:0] wait_event_i,
  output logic wait_fault_o, wait_can_issue_o, output event_key_t wait_key_o,
  output logic cancel_valid_o, input logic cancel_ready_i, output logic [31:0] cancel_txn_o,
  output logic [CONTEXTS-1:0] occupied_o,
  output logic [CONTEXTS*EVENTS-1:0] range_live_o, range_write_o,
  output word_t range_backing_o[CONTEXTS*EVENTS],
  output logic [31:0] range_start_o[CONTEXTS*EVENTS], range_bytes_o[CONTEXTS*EVENTS]
);
  localparam int ROWS=CONTEXTS*EVENTS;
  typedef enum logic [1:0] {EMPTY, FLIGHT, COMPLETING, STORED} state_t;
  state_t state[ROWS]; owner_t owner[ROWS]; event_key_t key[ROWS];
  word_t epoch[ROWS], fg[ROWS], bg[ROWS], incarnation[ROWS];
  logic [31:0] tag[ROWS], next_tag; logic exhausted;
  logic inbound[ROWS], cancelled[ROWS], cancel_sent[ROWS], success[ROWS],wait_ref[ROWS];
  logic [(ROWS<=1?1:$clog2(ROWS))-1:0] pub_hold_slot,can_hold_slot;
  logic pub_hold,can_hold;
  int sr,wr,tr,pr,cr; logic dir_busy;
  logic is_move[ROWS]; logic [31:0] deps[ROWS];
  word_t ordinal[ROWS], delivered[ROWS];
  owner_t delivered_owner[ROWS];
  function automatic logic dep_ready(input int idx);
    logic ok;
    ok=1;
    // A canceled END or phase may have reached COMPLETING before the
    // abort fence closed. It must not pin the publication port while
    // its owner drains. An MFE result already has its own terminal.
    if(cancelled[idx] && !is_move[idx] && !local_settled_i[idx/EVENTS]) return 0;
    for(int j=0;j<EVENTS;j++) if(deps[idx][j] &&
      (delivered_owner[(idx/EVENTS)*EVENTS+j]!=owner[idx] ||
       delivered[(idx/EVENTS)*EVENTS+j]<ordinal[idx])) ok=0;
    return ok || !success[idx] || cancelled[idx];
  endfunction
  wire [ROWS-1:0] owner_match,release_match,terminal_match;
  function automatic logic cancel_hit(input int i);
    return cancel_context_i[i/EVENTS] && owner_match[i];
  endfunction
  function automatic logic release_hit(input int i);
    return release_context_i[i/EVENTS] && release_match[i];
  endfunction
  logic reserve_request;
  for(genvar j=0;j<ROWS;j++) begin : g_range
    // The source bit comes from the physical mux, never from the reply payload.
    cu_terminal_match u_match(
      .owner_i(owner[j]),.actor_i(live_owner_i[j/EVENTS]),
      .key_i(key[j]),.release_i(context_release_key_i[j/EVENTS]),
      .binding_i({is_move[j],tag[j]}),.return_i({terminal_move_i,terminal_txn_i}),
      .owner_match_o(owner_match[j]),.release_match_o(release_match[j]),
      .terminal_match_o(terminal_match[j]));
    assign range_live_o[j]=state[j]==FLIGHT && is_move[j];
    assign range_write_o[j]=inbound[j];
  end
  // Count committed rows only. STORED still holds a credit, even on its
  // release edge. The separate Task terminal per Context is never lent.
  localparam logic [6:0] ACTION_LIMIT=7'(2*INSTANCES+3*CONTEXTS);
  logic [6:0] claims;
  wire credit_available;
  always_comb begin
    claims='0;
    occupied_o='0;
    for(int i=0;i<ROWS;i++) if(state[i]!=EMPTY) begin
      claims++;
      occupied_o[i/EVENTS]=1;
    end
  end
  cu_terminal_credit u_credit(.claims_i(claims),.limit_i(ACTION_LIMIT),.available_o(credit_available));
  // W6 computes ready/reject from our offer and key. Neither of those
  // depends on the response, only the irreversible descriptor acceptance.
  assign desc_valid_o=reserve_request && reserve_ready_i;
  assign accept_o=desc_valid_o && mfe_ready_i;
  always_comb begin
    sr=0;wr=0;tr=-1;pr=-1;cr=-1;dir_busy=0;
    if(submit_owner_i.ctx.ctx_slot<64'(CONTEXTS) && 32'(submit_event_i)<EVENTS)
      sr=int'(submit_owner_i.ctx.ctx_slot)*EVENTS+int'(submit_event_i);
    if(wait_owner_i.ctx.ctx_slot<64'(CONTEXTS) && 32'(wait_event_i)<EVENTS)
      wr=int'(wait_owner_i.ctx.ctx_slot)*EVENTS+int'(wait_event_i);
    for(int i=0;i<ROWS;i++) begin
`ifdef CN_CU_R5_EXEC
      // Never mix grants across a W1 handoff, even on another event or
      // the opposite MOVE direction. Cancellation still owes a physical
      // terminal, then W6 storage and any outstanding consumer release.
      if(state[i]!=EMPTY && i/EVENTS==sr/EVENTS &&
         (cancelled[i] || !owner_match[i] ||
          epoch[i]!=program_epoch_i || fg[i]!=frame_gen_i)) dir_busy=1;
`endif
      if(state[i]==FLIGHT) begin
        if(range_live_o[i] && submit_move_i && owner[i].ctx.ctx_slot==submit_owner_i.ctx.ctx_slot && inbound[i]==inbound_i) dir_busy=1;
        if(terminal_match[i]) tr=i;
        if(range_live_o[i] && cancelled[i] && !cancel_sent[i] && cr<0) cr=i;
      end
      if(state[i]==COMPLETING && dep_ready(i) && pr<0) pr=i;
    end
    if(pub_hold) pr=int'(pub_hold_slot);
    if(can_hold) cr=int'(can_hold_slot);
    submit_fault_o=rst_n && submit_valid_i && (submit_owner_i.ctx.ctx_slot>=64'(CONTEXTS) ||
          32'(submit_event_i)>=EVENTS || state[sr]!=EMPTY || exhausted);
    reserve_request=rst_n && submit_valid_i && !submit_fault_o && !dir_busy && order_ok_i;
    if(!credit_available ||
       (cancel_context_i[sr/EVENTS] && live_owner_i[sr/EVENTS]==submit_owner_i)) reserve_request=0;
`ifdef CN_CU_R5_EXEC
    if(rst_n && submit_valid_i && submit_owner_i!=live_owner_i[sr/EVENTS]) begin
      submit_fault_o=1;
      reserve_request=0;
    end
`endif
    reserve_request_o=reserve_request;
    txn_o=next_tag;
    alloc_key_o='{ctx:submit_owner_i.ctx,local_event_id:64'(submit_event_i),
                  event_generation:frame_gen_i,seq:incarnation[sr]+64'd1,scope:EV_SCOPE_TASK_PRIVATE};
    stale_terminal_o=rst_n && terminal_i && tr<0;
    publish_valid_o=rst_n && pr>=0;
    publish_key_o='0;publish_owner_o='0;publish_frame_gen_o='0;publish_binding_gen_o='0;publish_program_epoch_o='0;publish_ok_o=0;
    if(pr>=0) begin
      publish_key_o=key[pr];publish_owner_o=owner[pr];publish_frame_gen_o=fg[pr];publish_binding_gen_o=bg[pr];
      publish_program_epoch_o=epoch[pr];publish_ok_o=success[pr];
    end
    cancel_valid_o=rst_n && cr>=0 && state[cr]==FLIGHT;cancel_txn_o=0;
    if(cr>=0) cancel_txn_o=tag[cr];
    wait_fault_o=rst_n && wait_valid_i && (wait_owner_i.ctx.ctx_slot>=64'(CONTEXTS) ||
          32'(wait_event_i)>=EVENTS || state[wr]==EMPTY || owner[wr]!=wait_owner_i || cancelled[wr] ||
          cancel_hit(wr) || wait_ref[wr]);
`ifdef CN_CU_R5_EXEC
    // The sole issue head supplies the selected Context's W1 metadata
    // for WAIT as well as SUBMIT. Old-key cancel/release remains separate.
    if(rst_n && wait_valid_i && (wait_owner_i!=live_owner_i[wr/EVENTS] ||
        fg[wr]!=frame_gen_i || epoch[wr]!=program_epoch_i)) wait_fault_o=1;
`endif
    wait_can_issue_o=rst_n && wait_valid_i && !wait_fault_o;
    wait_key_o=key[wr];
  end
  wire wait_taken = wait_can_issue_o && w6_wait_accept_i;
  always_ff @(posedge clk) begin
    if(!rst_n) begin
      next_tag<=0;exhausted<=0;pub_hold<=0;can_hold<=0;pub_hold_slot<=0;can_hold_slot<=0;
      for(int i=0;i<ROWS;i++) begin state[i]<=EMPTY;incarnation[i]<=0;key[i]<='0;owner[i]<='0;
        inbound[i]<=0;cancelled[i]<=0;cancel_sent[i]<=0;success[i]<=0;wait_ref[i]<=0;tag[i]<=0;
        deps[i]<=0;is_move[i]<=0;ordinal[i]<=0;delivered[i]<=0;delivered_owner[i]<='0;
        epoch[i]<=0;fg[i]<=0;bg[i]<=0;end
    end else begin
      if(accept_o) begin
        state[sr]<=FLIGHT;tag[sr]<=next_tag;owner[sr]<=submit_owner_i;key[sr]<=alloc_key_o;
        range_backing_o[sr]<=backing_i;range_start_o[sr]<=range_start_i;range_bytes_o[sr]<=range_bytes_i;
        incarnation[sr]<=alloc_key_o.seq;epoch[sr]<=program_epoch_i;fg[sr]<=frame_gen_i;bg[sr]<=binding_gen_i;
        inbound[sr]<=inbound_i;cancelled[sr]<=0;cancel_sent[sr]<=0;wait_ref[sr]<=0;
        deps[sr]<=dependencies_i;is_move[sr]<=submit_move_i;
        ordinal[sr]<=(owner[sr]==submit_owner_i ? ordinal[sr] : 64'd0)+1'b1;
        if(&next_tag) exhausted<=1; else next_tag<=next_tag+1'b1;
      end
      if(wait_taken) wait_ref[wr]<=1;
      for(int i=0;i<ROWS;i++) begin
        if(state[i]!=EMPTY && cancel_hit(i)) begin
          cancelled[i]<=1;
          // W6 cancels this owner's waits independently; no successful new-owner wake is generated.
          if(state[i]==STORED && !wait_ref[i]) state[i]<=EMPTY;
        end
        if(release_hit(i) && (wait_ref[i] || (wait_taken && wr==i))) begin
          // Cancellation can remove a parked reference BEFORE the old MFE produces its terminal.
          if(state[i]==STORED) begin state[i]<=EMPTY; wait_ref[i]<=0; end
          else if(cancelled[i] || cancel_hit(i)) wait_ref[i]<=0;
        end
      end
      if(terminal_i && tr>=0) begin
        state[tr]<=COMPLETING;
        success[tr]<=terminal_ok_i && !cancelled[tr] && !cancel_hit(tr);
      end
      if(publish_valid_o && !publish_ready_i) begin
        pub_hold<=is_move[pr] || cancelled[pr] || !cancel_hit(pr) || local_settled_i[pr/EVENTS];
        pub_hold_slot<=$bits(pub_hold_slot)'(pr);
      end
      else if(publish_valid_o) begin
        pub_hold<=0;
        delivered[pr]<=ordinal[pr];delivered_owner[pr]<=owner[pr];
        if((cancelled[pr] || cancel_hit(pr)) && !wait_ref[pr]) state[pr]<=EMPTY;
        else if(release_hit(pr) &&
                (wait_ref[pr] || (wait_taken && wr==pr))) begin state[pr]<=EMPTY;wait_ref[pr]<=0;end
        else state[pr]<=STORED;
      end
      if(cancel_valid_o && !cancel_ready_i && !(terminal_i && tr==cr)) begin
        can_hold<=1;can_hold_slot<=$bits(can_hold_slot)'(cr);
      end else begin
        can_hold<=0;if(cancel_valid_o && cancel_ready_i) cancel_sent[cr]<=1;
      end
    end
  end
endmodule

module cu_terminal_match (
  input wire [511:0] owner_i,
  input wire [511:0] actor_i,
  input wire [385:0] key_i,
  input wire [385:0] release_i,
  input wire [32:0] binding_i,
  input wire [32:0] return_i,
  output wire owner_match_o,
  output wire release_match_o,
  output wire terminal_match_o
);
  assign owner_match_o = owner_i == actor_i;
  assign release_match_o = key_i == release_i;
  assign terminal_match_o = binding_i == return_i;
endmodule

module cu_terminal_credit (
  input wire [6:0] claims_i,
  input wire [6:0] limit_i,
  output wire available_o
);
  assign available_o = claims_i < limit_i;
endmodule
