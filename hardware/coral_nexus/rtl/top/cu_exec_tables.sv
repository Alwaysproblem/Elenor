// Execution tables. The trusted native projection is copied in order, once per counted physical
// A/B slot. No partial stream is visible. PROGRAM CAM indices need not equal linked slot indices.
`timescale 1ns/1ps
module cu_exec_tables #(
  parameter int SLOTS=2, SLOT_BYTES=4096, INSTANCES=1,
  localparam int PAIR_W=INSTANCES==1 ? 1 : 2,
`ifdef CN_CU_R5_EXEC
  localparam int IDX_W=11
`else
  localparam int IDX_W=10
`endif
)(
  input logic clk,rst_n,exec_i,
  input logic setup_fire_i, input logic [63:0] setup_pid_i,setup_ver_i,setup_epoch_i,setup_addr_i,
  input logic [255:0] setup_hash_i,
  input logic valid_i, output logic ready_o, input logic slot_i,
  input logic [IDX_W-1:0] index_i,count_i,input logic [63:0] word_i,
  input logic [SLOTS-1:0] resident_i, ready_i, ident_valid_i,
  input logic [SLOTS*64-1:0] pid_i,ver_i,epoch_i,addr_i,input logic [SLOTS*256-1:0] hash_i,
  output logic [SLOTS-1:0] active_o, output logic fault_o,
  input logic query_slot_i,input logic [4:0] query_action_i,
  output logic [13:0][63:0] action_o,output logic [2:0][63:0] binding_o,
  output logic action_valid_o,output logic [SLOTS-1:0][31:0] frame_o,stack_top_o,
  output logic [SLOTS-1:0][5:0] bindings_o,actions_o,output logic [SLOTS-1:0][PAIR_W-1:0] pairs_o,
`ifdef CN_CU_R5_EXEC
  output logic [SLOTS-1:0][31:0] stack_low_o,
  output logic [SLOTS-1:0][5:0] operations_o,views_o,
  output logic [SLOTS-1:0][3:0] chains_o,
  output logic [7:0][63:0] operation_o, output logic operation_valid_o,
  input logic [4:0] query_view_i,
  output logic [5:0][63:0] view_o, output logic view_valid_o,
  input logic [3:0] query_chain_i,
  output logic [18:0][63:0] chain_o, output logic chain_valid_o,
  output logic [SLOTS-1:0] supported_o,
  input logic move_inbound_i,
  input logic [31:0] move_offset_i, move_len_i, move_pc_i,
  output logic move_view_ok_o,
`ifdef CN_CU_MULTI
  output logic [SLOTS-1:0] stream_o,
  output logic input_match_o,input_slot_o,input_group_o,input_side_o,
  output logic [5:0] input_block_o,
`endif
`elsif CN_CU_MULTI
  output logic [8:0][63:0] operation_o, output logic operation_valid_o,
  output logic [SLOTS-1:0] stream_o,
  output logic input_match_o,input_slot_o,input_group_o,input_side_o,
  output logic [5:0] input_block_o,
`endif
  output logic [31:0] inbound_events_o,outbound_events_o,
  output logic [5:0] chain_ordinal_o
);
  localparam int ROWS=32;
`ifdef CN_CU_R5_EXEC
  `include "cu_exec_carriers.svh"
  localparam int HEADER=9, MAX_CHAINS=10, MIN_WORDS=32, MAX_WORDS=1191;
  logic [7:0][63:0] operations[SLOTS][ROWS];
  logic [5:0][63:0] views[SLOTS][ROWS];
  logic [18:0][63:0] chains[SLOTS][MAX_CHAINS];
  logic [SLOTS-1:0] unsupported;
`elsif CN_CU_MULTI
  localparam int HEADER=7, MAX_WORDS=HEADER+(3+14+9)*ROWS;
  logic [SLOTS-1:0][5:0] lengths;
  logic [8:0][63:0] operations[SLOTS][ROWS];
  // R3 action order defines block numbers; dependency bits name EVENTS,
  // not action indices. Project chain fanout once as each row arrives.
  typedef struct packed {
    logic [31:0] deps;
    logic [5:0] ordinal;
    logic slot;
  } consumer_t;
  consumer_t consumer[SLOTS][ROWS];
  logic [SLOTS-1:0][5:0] chain_count;
  logic [SLOTS-1:0][31:0] chain_deps,shared_deps,static_inputs;
  logic [4:0] input_binding[SLOTS][ROWS];
  logic [SLOTS-1:0][ROWS-1:0][1:0] mac_groups;
`else
  localparam int HEADER=6, MAX_WORDS=HEADER+(3+14)*ROWS;
`endif
  logic [SLOTS-1:0] counted,complete,seen_live,revoked;
  logic [63:0] expected_pid[SLOTS],expected_ver[SLOTS],expected_epoch[SLOTS];
  logic [255:0] expected_hash[SLOTS];
  logic [IDX_W-1:0] cursor[SLOTS],total[SLOTS];
  logic [13:0][63:0] actions[SLOTS][ROWS]; logic [2:0][63:0] bindings[SLOTS][ROWS];
  logic [SLOTS-1:0] live_physical;
  logic [31:0] input_mask[SLOTS],output_mask[SLOTS];
  always_comb begin
    active_o='0;live_physical='0;
    for(int cam=0;cam<SLOTS;cam++) for(int s=0;s<SLOTS;s++) begin
      if(counted[s] && ident_valid_i[cam] && resident_i[cam] && ready_i[cam] &&
         addr_i[64*cam+:64]==64'(s*SLOT_BYTES) && pid_i[64*cam+:64]==expected_pid[s] &&
         ver_i[64*cam+:64]==expected_ver[s] && epoch_i[64*cam+:64]==expected_epoch[s] &&
         hash_i[256*cam+:256]==expected_hash[s]) begin
        live_physical[s]=1; active_o[cam]=exec_i && complete[s] && !revoked[s] && !fault_o;
      end
    end
  end
`ifdef CN_CU_R5_EXEC
  assign ready_o=rst_n && exec_i && counted[slot_i] && !complete[slot_i] && !revoked[slot_i] &&
                 !(seen_live[slot_i] && !live_physical[slot_i]) && !fault_o;
`else
  assign ready_o=rst_n && exec_i && counted[slot_i] && !complete[slot_i] && !revoked[slot_i] && !fault_o;
`endif
  always_ff @(posedge clk) begin
    if(!rst_n) begin
      counted<='0;complete<='0;seen_live<='0;revoked<='0;fault_o<=0;
`ifdef CN_CU_R5_EXEC
      unsupported<='0;
`elsif CN_CU_MULTI
      lengths<='0;
      chain_count<='0;chain_deps<='0;shared_deps<='0;static_inputs<='0;mac_groups<='0;
`endif
      for(int s=0;s<SLOTS;s++) begin cursor[s]<=0;total[s]<=0;frame_o[s]<=0;stack_top_o[s]<=0;
        bindings_o[s]<=0;actions_o[s]<=0;pairs_o[s]<=0;input_mask[s]<=0;output_mask[s]<=0;
`ifdef CN_CU_R5_EXEC
        stack_low_o[s]<=0;operations_o[s]<=0;views_o[s]<=0;chains_o[s]<=0;
`endif
      end
    end else begin
      for(int s=0;s<SLOTS;s++) begin
        if(live_physical[s]) seen_live[s]<=1;
        if(seen_live[s] && !live_physical[s]) revoked[s]<=1;
        if(exec_i && setup_fire_i && setup_addr_i==64'(s*SLOT_BYTES)) begin
          if(counted[s] || setup_pid_i!=64'(s+1)) fault_o<=1;
          else begin counted[s]<=1;expected_pid[s]<=setup_pid_i;expected_ver[s]<=setup_ver_i;
            expected_hash[s]<=setup_hash_i;expected_epoch[s]<=setup_epoch_i;end
        end
      end
`ifdef CN_CU_R5_EXEC
      if(exec_i && setup_fire_i &&
         (setup_addr_i >= 64'(SLOTS*SLOT_BYTES) || setup_addr_i % 64'(SLOT_BYTES) != 0))
        fault_o<=1;
      if(valid_i && ready_o) begin
        int idx,act_base,op_base,view_base,chain_base,end_base,row,field;
        idx=int'(index_i);
        act_base=HEADER+3*int'(bindings_o[slot_i]);
        op_base=act_base+14*int'(actions_o[slot_i]);
        view_base=op_base+8*int'(operations_o[slot_i]);
        chain_base=view_base+6*int'(views_o[slot_i]);
        end_base=chain_base+19*int'(chains_o[slot_i]);
        if(index_i!=cursor[slot_i] || int'(count_i)<MIN_WORDS || int'(count_i)>MAX_WORDS ||
           (index_i!=0 && total[slot_i]!=count_i)) fault_o<=1;
        else begin
          if(idx==0) begin
            total[slot_i]<=count_i;frame_o[slot_i]<=word_i[31:0];
            if(word_i==0 || word_i>64'hffff_ffff) fault_o<=1;
          end else if(idx==1) begin
            stack_low_o[slot_i]<=word_i[31:0];
            if(word_i>64'(frame_o[slot_i])) fault_o<=1;
          end else if(idx==2) begin
            stack_top_o[slot_i]<=word_i[31:0];
            if(word_i>64'(frame_o[slot_i]) || word_i<64'(stack_low_o[slot_i]) ||
               word_i[3:0]!=4'd0 || (word_i==64'(stack_low_o[slot_i]) && word_i!=64'd0)) fault_o<=1;
          end else if(idx==3) begin
            if(word_i>(INSTANCES<=2 ? 64'd1 : 64'd2)) fault_o<=1;
            pairs_o[slot_i]<=word_i[PAIR_W-1:0];
          end else if(idx==4) begin
            bindings_o[slot_i]<=word_i[5:0];
            if(word_i==0 || word_i>64'(ROWS)) fault_o<=1;
          end else if(idx==5) begin
            actions_o[slot_i]<=word_i[5:0];
            if(word_i==0 || word_i<64'(bindings_o[slot_i]) || word_i>64'(ROWS)) fault_o<=1;
          end else if(idx==6) begin
            operations_o[slot_i]<=word_i[5:0];
            if(word_i>64'(ROWS) || ((word_i!=64'd0) != (pairs_o[slot_i]!='0))) fault_o<=1;
          end else if(idx==7) begin
            views_o[slot_i]<=word_i[5:0];
            if(word_i==0 || word_i>64'(ROWS)) fault_o<=1;
          end else if(idx==8) begin
            chains_o[slot_i]<=word_i[3:0];
            if(word_i>64'(MAX_CHAINS) || ((word_i!=64'd0) != (pairs_o[slot_i]!='0)) ||
               (64'd3*word_i>64'(operations_o[slot_i])) ||
               64'(count_i)!=64'(chain_base)+64'd19*word_i) fault_o<=1;
          end else if(idx<act_base) begin
            row=(idx-HEADER)/3;field=(idx-HEADER)%3;
            if(row<ROWS) bindings[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<op_base) begin
            row=(idx-act_base)/14;field=(idx-act_base)%14;
            if(row<ROWS) begin
              actions[slot_i][row][field]<=word_i;
              if(field==12 && word_i<64'(ROWS)) begin
                if(actions[slot_i][row][0][0]) input_mask[slot_i][word_i[4:0]]<=1;
                if(actions[slot_i][row][1][0]) output_mask[slot_i][word_i[4:0]]<=1;
              end
            end else fault_o<=1;
          end else if(idx<view_base) begin
            row=(idx-op_base)/8;field=(idx-op_base)%8;
            if(row<ROWS) begin
              operations[slot_i][row][field]<=word_i;
              if(field==7) begin
                logic op_seed,op_mac,op_drain;
                op_seed=(operations[slot_i][row][1]==64'd1);
                op_mac=(operations[slot_i][row][2]==64'd1);
                op_drain=(operations[slot_i][row][3]==64'd1);
                if(operations[slot_i][row][0]>=64'(chains_o[slot_i]) ||
                   operations[slot_i][row][1]>64'd1 || operations[slot_i][row][2]>64'd1 ||
                   operations[slot_i][row][3]>64'd1 || !$onehot({op_drain,op_mac,op_seed}))
                  unsupported[slot_i]<=1;
                else if(op_mac && !(operations[slot_i][row][6]==64'(CU_BF16_TK2_MTYPE) &&
                                     word_i==64'(CU_BF16_TK2_VTYPE)))
                  unsupported[slot_i]<=1;
                else if((op_seed || op_drain) && !(operations[slot_i][row][6]==64'(CU_FP32_MTYPE) &&
                                                    word_i==64'(CU_FP32_VTYPE)))
                  unsupported[slot_i]<=1;
              end
            end else fault_o<=1;
          end else if(idx<chain_base) begin
            row=(idx-view_base)/6;field=(idx-view_base)%6;
            if(row<ROWS) views[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<end_base) begin
            row=(idx-chain_base)/19;field=(idx-chain_base)%19;
            if(row<MAX_CHAINS) begin
              chains[slot_i][row][field]<=word_i;
              if(field==1 && word_i!=64'd0) unsupported[slot_i]<=1;
              if(field==2 && word_i!=64'd0) unsupported[slot_i]<=1;
              if(field==3 && word_i!=64'd16) unsupported[slot_i]<=1;
              if(field==4 && word_i!=64'd16) unsupported[slot_i]<=1;
              if(field==5 && (word_i<64'd2 || word_i[0])) unsupported[slot_i]<=1;
              if(field==6 && word_i!=64'hffff) unsupported[slot_i]<=1;
              if(field==7 && word_i!=64'hffff) unsupported[slot_i]<=1;
              if(field>=8 && word_i!=64'd0) unsupported[slot_i]<=1;
            end else fault_o<=1;
          end else fault_o<=1;
          cursor[slot_i]<=index_i+IDX_W'(1);
          if(index_i+IDX_W'(1)==count_i) complete[slot_i]<=1;
        end
      end
`else
      if(valid_i && ready_o) begin
        int idx,base,ai,bi,field,opbase;
        idx=int'(index_i);base=HEADER+3*int'(bindings_o[slot_i]);
        opbase=base+14*int'(actions_o[slot_i]);
        if(index_i!=cursor[slot_i] || count_i<23 || int'(count_i)>MAX_WORDS ||
           (index_i!=0 && total[slot_i]!=count_i)) fault_o<=1;
        else begin
          if(idx==0) begin total[slot_i]<=count_i; frame_o[slot_i]<=word_i[31:0];
            if(word_i==0 || word_i>64'hffff_ffff) fault_o<=1;end
          if(idx==2) stack_top_o[slot_i]<=word_i[31:0];
          if(idx==3) begin
            if(word_i>(INSTANCES<=2 ? 64'd1 : 64'd2)) fault_o<=1;
            pairs_o[slot_i]<=word_i[PAIR_W-1:0];
          end
          if(idx==4) begin bindings_o[slot_i]<=word_i[5:0];if(word_i==0 || word_i>64'(ROWS)) fault_o<=1;end
          if(idx==5) begin actions_o[slot_i]<=word_i[5:0];
            if(word_i==0 || word_i>64'(ROWS)) fault_o<=1;
            if(HEADER==6 && int'(count_i)!=base+14*int'(word_i)) fault_o<=1;
          end
`ifdef CN_CU_MULTI
          if(idx==6) begin
            lengths[slot_i]<=word_i[5:0];
            if(word_i==0 || word_i>64'(ROWS) || int'(count_i)!=opbase+9*int'(word_i)) fault_o<=1;
          end
          if(idx>=opbase && idx>=HEADER) begin
            ai=(idx-opbase)/9;field=(idx-opbase)%9;
            if(ai<ROWS) begin
              operations[slot_i][ai][field]<=word_i;
              // Only MAC permissions select the operand group. Multiple
              // permissions for the same block must agree on that group.
              if(field==8 && operations[slot_i][ai][2][0] && operations[slot_i][ai][0]<64'(ROWS)) begin
                if(word_i<2) mac_groups[slot_i][operations[slot_i][ai][0][4:0]][word_i[0]]<=1;
                else fault_o<=1;
              end
            end else fault_o<=1;
          end
`endif
          if(idx>=HEADER && idx<base) begin bi=(idx-HEADER)/3;field=(idx-HEADER)%3;
            if(bi<ROWS) bindings[slot_i][bi][field]<=word_i;else fault_o<=1;end
          if(idx>=base && idx<opbase) begin ai=(idx-base)/14;field=(idx-base)%14;
            if(ai<ROWS) begin actions[slot_i][ai][field]<=word_i;
              if(field==12 && word_i<64'(ROWS)) begin
                if(actions[slot_i][ai][0][0]) input_mask[slot_i][word_i[4:0]]<=1;
                if(actions[slot_i][ai][1][0]) output_mask[slot_i][word_i[4:0]]<=1;
              end
`ifdef CN_CU_MULTI
              if(field==12 && word_i<64'(ROWS) && actions[slot_i][ai][0][0]) begin
                logic [13:0][63:0] move;
                logic [2:0][63:0] cap;
                move=actions[slot_i][ai];
                cap=bindings[slot_i][move[5][4:0]];
                input_binding[slot_i][word_i[4:0]]<=move[5][4:0];
                static_inputs[slot_i][word_i[4:0]]<=move[4]==0 && move[8]==1024 &&
                    move[5]<64'(bindings_o[slot_i]) && cap[0][0] &&
                    move[6]<=64'hffff_fc00 && move[6]+1024<=cap[2] &&
                    move[7][4:0]==0 && move[7]<=64'hffff_fc00 && move[7]+1024<=64'(frame_o[slot_i]);
              end
              if(field==13 && actions[slot_i][ai][3][0]) begin
                chain_deps[slot_i]<=chain_deps[slot_i] | word_i[31:0];
                shared_deps[slot_i]<=shared_deps[slot_i] | (chain_deps[slot_i] & word_i[31:0]);
                for(int e=0;e<ROWS;e++) if(word_i[e])
                  consumer[slot_i][e]<='{deps:word_i[31:0],ordinal:chain_count[slot_i],
                                         slot:actions[slot_i][ai][10][0]};
                chain_count[slot_i]<=chain_count[slot_i]+1'b1;
              end
`endif
            end else fault_o<=1;end
          cursor[slot_i]<=index_i+1'b1;
          if(index_i+1'b1==count_i) complete[slot_i]<=1;
        end
      end
`endif
    end
  end
`ifdef CN_CU_R5_EXEC
  for(genvar s=0;s<SLOTS;s++)
    assign supported_o[s]=exec_i && complete[s] && live_physical[s] && !revoked[s] && !fault_o && !unsupported[s];
  wire slot_live=supported_o[query_slot_i];
  assign chain_valid_o=slot_live && query_chain_i<chains_o[query_slot_i] && query_chain_i<4'(MAX_CHAINS);
  assign chain_o=(query_chain_i<4'(MAX_CHAINS)) ? chains[query_slot_i][query_chain_i] : '0;

  // The selected MOVE supplies its actual dynamic span. Keep authorization
  // independent of action lookup: the latter is an input to span selection.
  wire [32:0] move_end={1'b0,move_offset_i}+{1'b0,move_len_i};
  wire hits_stack=stack_low_o[query_slot_i]<stack_top_o[query_slot_i] &&
      move_offset_i<stack_top_o[query_slot_i] && {1'b0,stack_low_o[query_slot_i]}<move_end;
  logic [ROWS-1:0] view_matches;
  for(genvar vi=0;vi<ROWS;vi++) begin : g_move_authority
    wire [5:0][63:0] v=views[query_slot_i][vi];
    wire inside_frame=v[0]<=64'(frame_o[query_slot_i]) && v[1]<=64'(frame_o[query_slot_i])-v[0];
    assign view_matches[vi]=vi<int'(views_o[query_slot_i]) && inside_frame &&
        (move_inbound_i ? v[5]==64'd1 : v[4]==64'd1) &&
        64'(move_offset_i)>=v[0] && 64'(move_end)<=v[0]+v[1] &&
        v[2][1:0]==0 && v[3][1:0]==0 && v[3]<=64'(SLOT_BYTES) &&
        64'(move_pc_i)>=v[2] && 64'(move_pc_i)<v[3];
  end
  assign move_view_ok_o=slot_live && move_pc_i[1:0]==0 && move_len_i!=0 &&
                        !hits_stack && |view_matches;
`else
  wire slot_live=exec_i && complete[query_slot_i] && live_physical[query_slot_i] &&
                 !revoked[query_slot_i] && !fault_o;
`endif
  always_comb begin
    action_valid_o=slot_live && {1'b0,query_action_i}<actions_o[query_slot_i];
`ifdef CN_CU_R5_EXEC
    operation_valid_o=slot_live && {1'b0,query_action_i}<operations_o[query_slot_i];
    operation_o=operations[query_slot_i][query_action_i];
    view_valid_o=slot_live && {1'b0,query_view_i}<views_o[query_slot_i];
    view_o=views[query_slot_i][query_view_i];
`elsif CN_CU_MULTI
    operation_valid_o=slot_live && {1'b0,query_action_i}<lengths[query_slot_i];
    operation_o=operations[query_slot_i][query_action_i];
`endif
    action_o=actions[query_slot_i][query_action_i];
    binding_o=bindings[query_slot_i][action_o[5][4:0]];
    inbound_events_o=input_mask[query_slot_i];outbound_events_o=output_mask[query_slot_i];
    // END selects the ordinal among chain actions (not the submit's selector or token).
    chain_ordinal_o=0;
    for(int i=0;i<ROWS;i++) if(i<int'(query_action_i) && actions[query_slot_i][i][3][0]) chain_ordinal_o++;
  end
`ifdef CN_CU_R5_EXEC
`ifdef CN_CU_MULTI
  // v3 VRF never infers preload from events.after; preload remains closed until T029.
  assign stream_o='0;
  assign input_match_o=1'b0;
  assign input_slot_o=1'b0;
  assign input_group_o=1'b0;
  assign input_side_o=1'b0;
  assign input_block_o='0;
`endif
`elsif CN_CU_MULTI
  // Physical slot indexes match query_slot_i, not the order of the CAM.
  // No direct chain -> inbound MOVE edge means the original VRF path.
  for(genvar s=0;s<SLOTS;s++) begin : g_stream
    assign stream_o[s]=exec_i && complete[s] && live_physical[s] && !revoked[s] &&
                       !fault_o && |(chain_deps[s] & input_mask[s]);
  end
  always_comb begin : project_input
    logic [4:0] event_id,peer_binding;
    logic [31:0] inputs,peer;
    logic [1:0] groups;
    consumer_t target;
    event_id=action_o[12][4:0];
    target=consumer[query_slot_i][event_id];
    inputs=target.deps & input_mask[query_slot_i];
    peer=inputs & ~(32'b1 << event_id);
    peer_binding='0;
    for(int e=0;e<ROWS;e++) if(peer[e]) peer_binding=input_binding[query_slot_i][e];
    groups=mac_groups[query_slot_i][target.ordinal[4:0]];
    // Both sides must be unique static inputs. Binding order identifies
    // A/B even when events and action rows are in different permutations.
    input_match_o=action_valid_o && stream_o[query_slot_i] && action_o[0][0] &&
                  action_o[12]<64'(ROWS) && chain_deps[query_slot_i][event_id] &&
                  inputs[event_id] && $onehot(peer) && $onehot(groups) &&
                  !(|(inputs & (shared_deps[query_slot_i] | ~static_inputs[query_slot_i]))) &&
                  action_o[5][4:0]!=peer_binding;
    input_slot_o=input_match_o && target.slot;
    input_group_o=input_match_o && groups[1];
    input_block_o=input_match_o ? target.ordinal : '0;
    input_side_o=input_match_o && action_o[5][4:0]>peer_binding;
  end
`endif
endmodule
