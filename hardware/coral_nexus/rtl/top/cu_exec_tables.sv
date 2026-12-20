// Execution tables. The trusted native projection is copied in order, once per counted physical
// A/B slot. No partial stream is visible. PROGRAM CAM indices need not equal linked slot indices.
`timescale 1ns/1ps
`ifdef CN_CU_R5_EXEC
`include "cu_r5_slice.svh"
`ifdef CN_CU_V4_EXEC
`include "cu_v4_slice.svh"
`endif
`endif
module cu_exec_tables
`ifdef CN_CU_R5_EXEC
  import cu_r5_slice_pkg::*;
`ifdef CN_CU_V4_EXEC
  import cu_v4_slice_pkg::*;
`endif
`endif
#(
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
  output logic [7:0][63:0] operations[SLOTS][32],
  output logic [5:0] phase_ordinal_o,
  input logic [4:0] query_view_i,
  output logic [5:0][63:0] view_o, output logic view_valid_o,
  input logic [3:0] query_chain_i,
`ifdef CN_CU_V4_EXEC
  output logic [23:0][63:0] chain_o, output logic chain_valid_o,
  output logic [SLOTS-1:0] last_use_enable_o,
  output logic [SLOTS-1:0][5:0] last_use_phase_o, source_lock_counts_o,
  output logic [SLOTS-1:0][31:0] last_use_wait_mask_o,
  output logic [SLOTS-1:0] table_complete_o, table_struct_ok_o, table_unwired_o,
  output cu_v4_slice_pkg::v4_source_lock_t source_locks_o[SLOTS][32],
  output cu_v4_slice_pkg::v4_chain_bind_t chain_binds_o[SLOTS][10],
`else
  output logic [18:0][63:0] chain_o, output logic chain_valid_o,
`endif
  output logic [SLOTS-1:0] supported_o,
  input logic move_inbound_i,
  input logic [31:0] move_offset_i, move_len_i, move_pc_i,
  output logic move_view_ok_o,
  output cu_r5_slice_pkg::source_t sources_o[SLOTS][10],
  output logic [SLOTS-1:0] stream_o,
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
`ifdef CN_CU_V4_EXEC
  `include "cu_exec_carriers.svh"
  `include "cu_r5_modes.svh"
  localparam int HEADER=13, MAX_CHAINS=10, MAX_LOCKS=32, MIN_WORDS=36, MAX_WORDS=1501;
  logic [5:0][63:0] views[SLOTS][ROWS];
  logic [23:0][63:0] chains[SLOTS][MAX_CHAINS];
  logic [7:0][63:0] source_locks[SLOTS][MAX_LOCKS];
`else
`ifdef CN_CU_R5_EXEC
  `include "cu_exec_carriers.svh"
  `include "cu_r5_modes.svh"
  localparam int HEADER=9, MAX_CHAINS=10, MIN_WORDS=32, MAX_WORDS=1191;
  logic [5:0][63:0] views[SLOTS][ROWS];
  logic [18:0][63:0] chains[SLOTS][MAX_CHAINS];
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
`endif
  logic [SLOTS-1:0] counted,complete,seen_live,revoked;
  logic [63:0] expected_pid[SLOTS],expected_ver[SLOTS],expected_epoch[SLOTS];
  logic [255:0] expected_hash[SLOTS];
  logic [IDX_W-1:0] cursor[SLOTS],total[SLOTS];
  logic [13:0][63:0] actions[SLOTS][ROWS]; logic [2:0][63:0] bindings[SLOTS][ROWS];
  logic [SLOTS-1:0] live_physical;
  logic [31:0] input_mask[SLOTS],output_mask[SLOTS];
`ifdef CN_CU_V4_EXEC
  always_comb begin
    live_physical='0;
    for(int cam=0;cam<SLOTS;cam++) for(int s=0;s<SLOTS;s++) begin
      if(counted[s] && ident_valid_i[cam] && resident_i[cam] && ready_i[cam] &&
         addr_i[64*cam+:64]==64'(s*SLOT_BYTES) && pid_i[64*cam+:64]==expected_pid[s] &&
         ver_i[64*cam+:64]==expected_ver[s] && epoch_i[64*cam+:64]==expected_epoch[s] &&
         hash_i[256*cam+:256]==expected_hash[s]) begin
        live_physical[s]=1;
      end
    end
  end
`else
  always_comb begin
    active_o='0; live_physical='0;
    for(int cam=0;cam<SLOTS;cam++) for(int s=0;s<SLOTS;s++) begin
      if(counted[s] && ident_valid_i[cam] && resident_i[cam] && ready_i[cam] &&
         addr_i[64*cam+:64]==64'(s*SLOT_BYTES) && pid_i[64*cam+:64]==expected_pid[s] &&
         ver_i[64*cam+:64]==expected_ver[s] && epoch_i[64*cam+:64]==expected_epoch[s] &&
         hash_i[256*cam+:256]==expected_hash[s]) begin
        live_physical[s]=1; active_o[cam]=exec_i && complete[s] && !revoked[s] && !fault_o;
      end
    end
  end
`endif
`ifdef CN_CU_R5_EXEC
  assign ready_o=rst_n && exec_i && counted[slot_i] && !complete[slot_i] && !revoked[slot_i] &&
                 !(seen_live[slot_i] && !live_physical[slot_i]) && !fault_o;
`else
  assign ready_o=rst_n && exec_i && counted[slot_i] && !complete[slot_i] && !revoked[slot_i] && !fault_o;
`endif
  always_ff @(posedge clk) begin
    if(!rst_n) begin
      counted<='0;complete<='0;seen_live<='0;revoked<='0;fault_o<=0;
`ifdef CN_CU_MULTI
`ifndef CN_CU_R5_EXEC
      lengths<='0;
      chain_count<='0;chain_deps<='0;shared_deps<='0;static_inputs<='0;mac_groups<='0;
`endif
`endif
      for(int s=0;s<SLOTS;s++) begin cursor[s]<=0;total[s]<=0;frame_o[s]<=0;stack_top_o[s]<=0;
        bindings_o[s]<=0;actions_o[s]<=0;pairs_o[s]<=0;input_mask[s]<=0;output_mask[s]<=0;
`ifdef CN_CU_R5_EXEC
        stack_low_o[s]<=0;operations_o[s]<=0;views_o[s]<=0;chains_o[s]<=0;
`ifdef CN_CU_V4_EXEC
        last_use_enable_o[s]<=0;last_use_phase_o[s]<=0;
        last_use_wait_mask_o[s]<=0;source_lock_counts_o[s]<=0;
`endif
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
`ifdef CN_CU_V4_EXEC
      if(exec_i && setup_fire_i &&
         (setup_addr_i >= 64'(SLOTS*SLOT_BYTES) || setup_addr_i % 64'(SLOT_BYTES) != 0))
        fault_o<=1;
      if(valid_i && ready_o) begin
        int idx,act_base,op_base,view_base,chain_base,lock_base,end_base,row,field;
        idx=int'(index_i);
        act_base=HEADER+3*int'(bindings_o[slot_i]);
        op_base=act_base+14*int'(actions_o[slot_i]);
        view_base=op_base+8*int'(operations_o[slot_i]);
        chain_base=view_base+6*int'(views_o[slot_i]);
        lock_base=chain_base+24*int'(chains_o[slot_i]);
        end_base=lock_base+8*int'(source_lock_counts_o[slot_i]);
        if(index_i!=cursor[slot_i] || int'(count_i)<MIN_WORDS || int'(count_i)>MAX_WORDS ||
           (index_i!=0 && total[slot_i]!=count_i)) fault_o<=1;
        else begin
          if(idx==0) begin
            total[slot_i]<=count_i;frame_o[slot_i]<=word_i[31:0];
            if(word_i==0 || word_i>64'd31744) fault_o<=1;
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
               (64'd3*word_i>64'(operations_o[slot_i]))) fault_o<=1;
          end else if(idx==9) begin
            last_use_enable_o[slot_i]<=word_i[0];
            if(word_i>64'd1 || (pairs_o[slot_i]=='0 && word_i!=64'd0)) fault_o<=1;
          end else if(idx==10) begin
            last_use_phase_o[slot_i]<=word_i[5:0];
            if((!last_use_enable_o[slot_i] && word_i!=64'd0) || word_i>=64'(ROWS)) fault_o<=1;
          end else if(idx==11) begin
            last_use_wait_mask_o[slot_i]<=word_i[31:0];
            if((!last_use_enable_o[slot_i] && word_i!=64'd0) || word_i[63:32]!=32'd0 ||
               (last_use_enable_o[slot_i] && word_i==64'd0)) fault_o<=1;
          end else if(idx==12) begin
            source_lock_counts_o[slot_i]<=word_i[5:0];
            if(word_i>64'(MAX_LOCKS) || (pairs_o[slot_i]=='0 && word_i!=64'd0) ||
               64'(count_i)!=64'(lock_base)+64'd8*word_i) fault_o<=1;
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
            if(row<ROWS) operations[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<chain_base) begin
            row=(idx-view_base)/6;field=(idx-view_base)%6;
            if(row<ROWS) views[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<lock_base) begin
            row=(idx-chain_base)/24;field=(idx-chain_base)%24;
            if(row<MAX_CHAINS) chains[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<end_base) begin
            row=(idx-lock_base)/8;field=(idx-lock_base)%8;
            if(row<MAX_LOCKS) source_locks[slot_i][row][field]<=word_i;else fault_o<=1;
          end else fault_o<=1;
          cursor[slot_i]<=index_i+IDX_W'(1);
          if(index_i+IDX_W'(1)==count_i) complete[slot_i]<=1;
        end
      end
`else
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
            if(row<ROWS) operations[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<chain_base) begin
            row=(idx-view_base)/6;field=(idx-view_base)%6;
            if(row<ROWS) views[slot_i][row][field]<=word_i;else fault_o<=1;
          end else if(idx<end_base) begin
            row=(idx-chain_base)/19;field=(idx-chain_base)%19;
            if(row<MAX_CHAINS) begin
              chains[slot_i][row][field]<=word_i;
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
`endif
    end
  end
`ifdef CN_CU_R5_EXEC
`ifdef CN_CU_V4_EXEC
  for(genvar s=0;s<SLOTS;s++) begin : g_r5_slot_ok
    source_t slot_sources[MAX_CHAINS];
    v4_source_lock_t slot_locks[MAX_LOCKS];
    v4_chain_bind_t slot_chain_binds[MAX_CHAINS];
    logic slot_stream;
    for(genvar c=0;c<MAX_CHAINS;c++) begin : g_r5_src_out
      assign sources_o[s][c]=slot_sources[c];
      assign chain_binds_o[s][c]=slot_chain_binds[c];
    end
    for(genvar sl=0;sl<MAX_LOCKS;sl++) begin : g_v4_lock_out
      assign source_locks_o[s][sl]=slot_locks[sl];
    end
    assign stream_o[s]=slot_stream;
    always_comb begin : check_v4_slot
      logic ok,unwired,has_bank1,has_n1_multi_chain,has_unwired_geom,has_first_group1;
      logic tail,preload,op_seed,op_mac,op_drain;
      logic [MAX_CHAINS-1:0] has_seed,has_mac,has_drain,has_tk1,has_tk2,has_preload;
      logic [ROWS-1:0] phase_owned,produced_ev,used_bindings,ready_ev;
      logic [31:0] ev_deps[ROWS];
      logic [31:0] phase_ev_masks[ROWS];
      logic [31:0] reach_from_phase[MAX_CHAINS];
      logic [31:0] chain_reach[MAX_CHAINS];
      logic [31:0] next_reach;
      logic [5:0] n_phases,n_chains_act;
      logic [4:0] phase_ev[ROWS];
      logic [4:0] chain_ev[MAX_CHAINS];
      logic [3:0] phase_chain_cnt[ROWS];
      logic [63:0] phase_inst[ROWS];
      logic [63:0] chain_slot_raw[MAX_CHAINS];
      logic [MAX_CHAINS-1:0] chain_slot_bit;
      logic [63:0] actual_cmask[MAX_LOCKS];
      logic [63:0] actual_reads[MAX_LOCKS];
      logic [19:0] actual_sides[MAX_LOCKS];
      logic [5:0] lock_min_ph[MAX_LOCKS];
      logic [5:0] lock_max_ph[MAX_LOCKS];
      logic [9:0] lock_pmask[MAX_LOCKS];
      logic [3:0] lock_first_ch[MAX_LOCKS];
      logic [MAX_CHAINS-1:0] valid_ch_mask,cm1,cm2;
      logic [MAX_CHAINS-1:0] reach_to[MAX_CHAINS];
      logic [MAX_CHAINS-1:0] after_all[MAX_LOCKS];
      logic [2:0][63:0] brow;
      logic [13:0][63:0] act,arow;
      logic [23:0][63:0] ch;
      logic [5:0][63:0] vrow,va,vb,wvrow;
      logic [7:0][63:0] op,op_prev,lk,lka,lkb,lk2;
      logic [3:0] op_ch,prev_ch;
      logic [2:0] op_mode;
      logic [63:0] a_row,b_row,a_span,b_span,a_base,b_base,v_end,tail_k;
      logic [63:0] foff,flen,a_ev_u,pref,v_idx,dm,cmask,ereads,a_sk,a_sl,b_sk,b_sl;
      logic slot_complete,slot_ok,dup_op,ov,ca_12,ca_21,same_dyn_or_loc,same_static_ext,all_dep_12,all_dep_21;
      ok=complete[s] && frame_o[s]>=32'd1 && frame_o[s]<=32'd31744 &&
         bindings_o[s]>=6'd1 && bindings_o[s]<=6'(ROWS) &&
         actions_o[s]>=bindings_o[s] && actions_o[s]<=6'(ROWS) &&
         views_o[s]>=6'd1 && views_o[s]<=6'(ROWS) &&
         chains_o[s]<=4'(MAX_CHAINS) && operations_o[s]<=6'(ROWS) &&
         source_lock_counts_o[s]<=6'(MAX_LOCKS);
      unwired=1'b0;has_bank1=1'b0;has_n1_multi_chain=1'b0;has_unwired_geom=1'b0;has_first_group1=1'b0;
      tail=1'b0;preload=1'b0;op_seed=1'b0;op_mac=1'b0;op_drain=1'b0;
      has_seed='0;has_mac='0;has_drain='0;has_tk1='0;has_tk2='0;has_preload='0;
      phase_owned='0;produced_ev='0;used_bindings='0;ready_ev='0;
      n_phases='0;n_chains_act='0;
      for(int r=0;r<ROWS;r++) begin
        ev_deps[r]='0;phase_ev_masks[r]='0;phase_ev[r]='0;phase_chain_cnt[r]='0;phase_inst[r]=64'd0;
      end
      for(int c=0;c<MAX_CHAINS;c++) begin
        reach_from_phase[c]='0;chain_reach[c]='0;chain_ev[c]='0;reach_to[c]='0;
        chain_slot_raw[c]=64'd0;chain_slot_bit[c]=1'b0;
        slot_sources[c]='0;slot_chain_binds[c]='0;
      end
      for(int sl=0;sl<MAX_LOCKS;sl++) begin
        actual_cmask[sl]=64'd0;actual_reads[sl]=64'd0;actual_sides[sl]='0;
        lock_min_ph[sl]=6'h3f;lock_max_ph[sl]=6'd0;lock_pmask[sl]='0;
        lock_first_ch[sl]=4'd0;after_all[sl]='0;
        slot_locks[sl]='0;
      end
      valid_ch_mask='0;cm1='0;cm2='0;
      next_reach='0;brow='0;act='0;arow='0;ch='0;vrow='0;va='0;vb='0;wvrow='0;
      op='0;op_prev='0;lk='0;lka='0;lkb='0;lk2='0;op_ch='0;prev_ch='0;op_mode=R5_NONE;
      a_row=64'd0;b_row=64'd0;a_span=64'd0;b_span=64'd0;a_base=64'd0;b_base=64'd0;
      v_end=64'd0;tail_k=64'd0;foff=64'd0;flen=64'd0;a_ev_u=64'd0;
      pref=64'd0;v_idx=64'd0;dm=64'd0;cmask=64'd0;ereads=64'd0;
      a_sk=64'd0;a_sl=64'd0;b_sk=64'd0;b_sl=64'd0;
      slot_complete=1'b0;slot_ok=1'b0;dup_op=1'b0;slot_stream=1'b0;
      ov=1'b0;ca_12=1'b0;ca_21=1'b0;same_dyn_or_loc=1'b0;same_static_ext=1'b0;all_dep_12=1'b0;all_dep_21=1'b0;
      if(ok) begin
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(bindings_o[s])) begin
            brow=bindings[s][r];
            if(brow[0]>64'd1 || brow[1]>64'd1 || (!brow[0][0] && !brow[1][0]) ||
               brow[2]==64'd0 || brow[2]>64'h1_0000_0000) ok=1'b0;
          end
        end
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(views_o[s])) begin
            vrow=views[s][r];
            if(vrow[4]>64'd1 || vrow[5]>64'd1 || (!vrow[4][0] && !vrow[5][0]) ||
               vrow[0]>64'(frame_o[s]) || vrow[1]==64'd0 || vrow[1]>64'(frame_o[s])-vrow[0] ||
               vrow[2]>=vrow[3] || vrow[3]>64'(SLOT_BYTES) ||
               vrow[2][1:0]!=2'b00 || vrow[3][1:0]!=2'b00) begin
              ok=1'b0;
            end else begin
              v_end=vrow[0]+vrow[1];
              if(stack_low_o[s]<stack_top_o[s] &&
                 vrow[0]<64'(stack_top_o[s]) && 64'(stack_low_o[s])<v_end)
                ok=1'b0;
            end
          end
        end
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(actions_o[s])) begin
            act=actions[s][r];
            if(act[0]>64'd1 || act[1]>64'd1 || act[2]>64'd1 || act[3]>64'd1 || act[4]>64'd1 ||
               !$onehot({act[3][0],act[2][0],act[1][0],act[0][0]}) ||
               act[12]>=64'(actions_o[s]) || produced_ev[act[12][4:0]] ||
               (act[13]>>actions_o[s])!=64'd0) begin
              ok=1'b0;
            end else begin
              produced_ev[act[12][4:0]]=1'b1;
              ev_deps[act[12][4:0]]=act[13][31:0];
              if(act[0][0] || act[1][0]) begin
                if(act[9]!=64'd0 || act[10]!=64'd0 || act[11]!=64'd0 ||
                   act[5]>=64'(bindings_o[s]) || act[6]>64'hffff_ffff || act[7]>64'hffff_ffff ||
                   act[8]==64'd0 || act[8]>64'hffff_ffff ||
                   act[6][0] || act[7][0] || act[8][0] ||
                   act[7]>64'(frame_o[s]) || act[8]>64'(frame_o[s])-act[7]) begin
                  ok=1'b0;
                end else begin
                  brow=bindings[s][act[5][4:0]];
                  if((act[0][0] ? !brow[0][0] : !brow[1][0]) ||
                     act[6]>brow[2] || act[8]>brow[2]-act[6]) ok=1'b0;
                  if(stack_low_o[s]<stack_top_o[s] &&
                     act[7]<64'(stack_top_o[s]) && 64'(stack_low_o[s])<act[7]+act[8])
                    ok=1'b0;
                  used_bindings[act[5][4:0]]=1'b1;
                end
              end else if(act[2][0]) begin
                if(pairs_o[s]=='0 || act[4]!=64'd0 || act[5]!=64'd0 || act[6]!=64'd0 ||
                   act[7]!=64'd0 || act[8]!=64'd0 || act[10]!=64'd0 || act[11]!=64'd0 ||
                   act[9]==64'd0 || act[9]>64'(pairs_o[s])) begin
                  ok=1'b0;
                end else begin
                  phase_inst[n_phases[4:0]]=act[9];
                  phase_ev[n_phases[4:0]]=act[12][4:0];
                  n_phases=n_phases+6'd1;
                end
              end else begin
                if(pairs_o[s]=='0 || act[4]!=64'd0 || act[5]!=64'd0 || act[6]!=64'd0 ||
                   act[7]!=64'd0 || act[8]!=64'd0 || act[9]!=64'd0 ||
                   act[10]>=64'(pairs_o[s]) || act[11]>=64'd2 ||
                   n_chains_act>=6'(MAX_CHAINS)) begin
                  ok=1'b0;
                end else begin
                  chain_slot_raw[n_chains_act[3:0]]=act[10];
                  chain_slot_bit[n_chains_act[3:0]]=act[10][0];
                  chain_ev[n_chains_act[3:0]]=act[12][4:0];
                  if(act[11][0]) has_bank1=1'b1;
                  n_chains_act=n_chains_act+6'd1;
                end
              end
            end
          end
        end
        if(n_chains_act!=6'(chains_o[s])) ok=1'b0;
        if((pairs_o[s]!='0) != (n_phases!=6'd0)) ok=1'b0;
        if(n_phases>6'(MAX_CHAINS)) ok=1'b0;
        if({32'd0,used_bindings}!=((64'd1<<bindings_o[s])-64'd1)) ok=1'b0;
        if({32'd0,produced_ev}!=((64'd1<<actions_o[s])-64'd1)) ok=1'b0;
        // O(ROWS^2) topological peeling for action event DAG acyclicity.
        for(int step=0;step<ROWS;step++) begin
          for(int e=0;e<ROWS;e++) begin
            if(e<int'(actions_o[s]) && !ready_ev[e] && ((ev_deps[e] & ~ready_ev)==32'd0))
              ready_ev[e]=1'b1;
          end
        end
        if(ready_ev!=produced_ev) ok=1'b0;
        // Forward causal reachability from each phase event to its dependent events.
        for(int ph=0;ph<MAX_CHAINS;ph++) begin
          if(ph<int'(n_phases)) begin
            reach_from_phase[ph]=32'd1<<phase_ev[ph];
            for(int step=0;step<ROWS;step++) begin
              next_reach=reach_from_phase[ph];
              for(int e=0;e<ROWS;e++) begin
                if(e<int'(actions_o[s]) && |(ev_deps[e] & reach_from_phase[ph]))
                  next_reach[e]=1'b1;
              end
              reach_from_phase[ph]=next_reach;
            end
          end
        end
        for(int sl=0;sl<MAX_LOCKS;sl++) begin
          if(sl<int'(source_lock_counts_o[s])) begin
            lk=source_locks[s][sl];
            pref=lk[1];v_idx=lk[2];foff=lk[3];flen=lk[4];dm=lk[5];cmask=lk[6];ereads=lk[7];
            if(lk[0]>64'd1 || v_idx>=64'(views_o[s]) ||
               (dm>>actions_o[s])!=64'd0 || (cmask>>chains_o[s])!=64'd0 ||
               cmask==64'd0 || ereads==64'd0 ||
               foff>64'hffff_ffff || flen==64'd0 || flen>64'hffff_ffff ||
               foff>64'(frame_o[s]) || flen>64'(frame_o[s])-foff) begin
              ok=1'b0;
            end else begin
              vrow=views[s][v_idx[4:0]];
              if(vrow[4]!=64'd1 || foff<vrow[0] || (foff-vrow[0])>vrow[1] ||
                 flen>vrow[1]-(foff-vrow[0])) ok=1'b0;
              if(stack_low_o[s]<stack_top_o[s] &&
                 foff<64'(stack_top_o[s]) && 64'(stack_low_o[s])<foff+flen)
                ok=1'b0;
              if(lk[0]==64'd0) begin
                if(pref>=64'(actions_o[s])) ok=1'b0;
                else begin
                  arow=actions[s][pref[4:0]];
                  a_ev_u=arow[12];
                  if(arow[0]!=64'd1 || a_ev_u>=64'(actions_o[s]) || !dm[{1'b0,a_ev_u[4:0]}] ||
                     foff<arow[7] || (foff-arow[7])>arow[8] || flen>arow[8]-(foff-arow[7]))
                    ok=1'b0;
                end
              end else begin
                if(pref>=64'(views_o[s])) ok=1'b0;
                else begin
                  wvrow=views[s][pref[4:0]];
                  if(wvrow[5]!=64'd1 || foff<wvrow[0] || (foff-wvrow[0])>wvrow[1] ||
                     flen>wvrow[1]-(foff-wvrow[0]))
                    ok=1'b0;
                end
              end
            end
          end
        end
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            ch=chains[s][c];
            if(ch[0]>=64'(n_phases) || ch[0]>=64'(MAX_CHAINS) || ch[1]>64'd1 || ch[2]>64'd1) begin
              ok=1'b0;
            end else begin
              if(chain_slot_raw[c]>=phase_inst[ch[0][4:0]]) ok=1'b0;
              if(!reach_from_phase[ch[0][3:0]][chain_ev[c]]) ok=1'b0;
              phase_owned[ch[0][4:0]]=1'b1;
              phase_ev_masks[ch[0][4:0]][chain_ev[c]]=1'b1;
              phase_chain_cnt[ch[0][4:0]]=phase_chain_cnt[ch[0][4:0]]+4'd1;
              if(phase_chain_cnt[ch[0][4:0]]>4'd1) has_n1_multi_chain=1'b1;
              preload=ch[1][0];
              tail=ch[2][0];
              if(tail) begin
                if(ch[3]<64'd1 || ch[3]>64'd12 || ch[4]<64'd1 || ch[4]>64'd16 ||
                   ch[6]!=((64'd1<<ch[3][4:0])-64'd1) || ch[7]!=((64'd1<<ch[4][4:0])-64'd1))
                  ok=1'b0;
                else if(ch[3]!=64'd12)
                  has_unwired_geom=1'b1;
              end else begin
                if(ch[3]<64'd1 || ch[3]>64'd16 || ch[4]<64'd1 || ch[4]>64'd16 ||
                   ch[6]!=((64'd1<<ch[3][4:0])-64'd1) || ch[7]!=((64'd1<<ch[4][4:0])-64'd1))
                  ok=1'b0;
                else if(ch[3]!=64'd16 || ch[4]!=64'd16)
                  has_unwired_geom=1'b1;
              end
              if(ch[5]<64'd1 || ch[5]>64'hffff_ffff) ok=1'b0;
              if(!preload) begin
                for(int w=8;w<24;w++) if(ch[w]!=64'd0) ok=1'b0;
              end else begin
                has_preload[c]=1'b1;
                if(ch[19]==64'd1) has_first_group1=1'b1;
                a_row=ch[3]<<1;
                b_row=ch[4]<<1;
                a_sk=ch[20];a_sl=ch[21];b_sk=ch[22];b_sl=ch[23];
                if(ch[19]>64'd1 || a_sk>64'd1 || b_sk>64'd1 ||
                   a_sl>=64'(source_lock_counts_o[s]) || b_sl>=64'(source_lock_counts_o[s]) ||
                   ch[8]<64'd1 || ch[8]>64'd32 || ch[8]>ch[5] ||
                   ch[8]*a_row>64'd1024 || ch[8]*b_row>64'd1024 ||
                   ch[8]*(a_row+b_row)>64'd2048 ||
                   ch[9]>=64'(views_o[s]) || ch[10]>=64'(views_o[s])) begin
                  ok=1'b0;
                end else begin
                  va=views[s][ch[9][4:0]];
                  vb=views[s][ch[10][4:0]];
                  if(va[4]!=64'd1 || vb[4]!=64'd1 ||
                     ch[11]>64'hffff_ffff || ch[12]>64'hffff_ffff ||
                     ch[13]>64'hffff_ffff || ch[14]>64'hffff_ffff ||
                     ch[13]<a_row || ch[14]<b_row ||
                     ch[11][0] || ch[12][0] || ch[13][0] || ch[14][0] ||
                     va[0][0] || vb[0][0]) begin
                    ok=1'b0;
                  end else if(ch[11]>va[1] || a_row>va[1]-ch[11] ||
                              (ch[5]>64'd1 && (ch[5]-64'd1)>(va[1]-ch[11]-a_row)/ch[13]) ||
                              ch[12]>vb[1] || b_row>vb[1]-ch[12] ||
                              (ch[5]>64'd1 && (ch[5]-64'd1)>(vb[1]-ch[12]-b_row)/ch[14])) begin
                    ok=1'b0;
                  end else if(ch[15]>=ch[16] || ch[17]>=ch[18] ||
                              ch[15][1:0]!=2'b00 || ch[16][1:0]!=2'b00 ||
                              ch[17][1:0]!=2'b00 || ch[18][1:0]!=2'b00 ||
                              ch[15]<va[2] || ch[16]>va[3] || ch[17]<vb[2] || ch[18]>vb[3] ||
                              (ch[15]<ch[18] && ch[17]<ch[16])) begin
                    ok=1'b0;
                  end else begin
                    a_base=va[0]+ch[11];
                    b_base=vb[0]+ch[12];
                    a_span=(ch[5]-64'd1)*ch[13]+a_row;
                    b_span=(ch[5]-64'd1)*ch[14]+b_row;
                    lka=source_locks[s][a_sl[4:0]];
                    lkb=source_locks[s][b_sl[4:0]];
                    if(lka[0]!=a_sk || lka[2]!=ch[9] || !lka[6][c] ||
                       a_base<lka[3] || (a_base-lka[3])>lka[4] || a_span>lka[4]-(a_base-lka[3]) ||
                       lkb[0]!=b_sk || lkb[2]!=ch[10] || !lkb[6][c] ||
                       b_base<lkb[3] || (b_base-lkb[3])>lkb[4] || b_span>lkb[4]-(b_base-lkb[3]))
                      ok=1'b0;
                    actual_cmask[a_sl[4:0]][c]=1'b1;
                    actual_sides[a_sl[4:0]][2*c]=1'b1;
                    actual_reads[a_sl[4:0]]=actual_reads[a_sl[4:0]]+ch[5];
                    actual_cmask[b_sl[4:0]][c]=1'b1;
                    actual_sides[b_sl[4:0]][2*c+1]=1'b1;
                    actual_reads[b_sl[4:0]]=actual_reads[b_sl[4:0]]+ch[5];
                  end
                end
              end
            end
          end
        end
        for(int sl=0;sl<MAX_LOCKS;sl++) begin
          if(sl<int'(source_lock_counts_o[s])) begin
            if(actual_cmask[sl]!=source_locks[s][sl][6] ||
               actual_reads[sl]!=source_locks[s][sl][7]) ok=1'b0;
          end
        end
        for(int p=0;p<ROWS;p++) begin
          if(p<int'(n_phases) && !phase_owned[p]) ok=1'b0;
        end
        if(last_use_enable_o[s]) begin
          if(n_phases==6'd0 || 6'(last_use_phase_o[s])!=n_phases-6'd1 ||
             last_use_wait_mask_o[s]==32'd0 ||
             last_use_wait_mask_o[s]!=phase_ev_masks[last_use_phase_o[s][4:0]])
            ok=1'b0;
        end
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(operations_o[s])) begin
            op=operations[s][r];
            if(op[0]>=64'(chains_o[s]) || op[0]>=64'(MAX_CHAINS) ||
               op[1]>64'd1 || op[2]>64'd1 || op[3]>64'd1) begin
              ok=1'b0;
            end else begin
              op_seed=op[1][0];
              op_mac=op[2][0];
              op_drain=op[3][0];
              op_ch=op[0][3:0];
              if(!$onehot({op_drain,op_mac,op_seed}) ||
                 (INSTANCES>1 && op[4]<64'd4) ||
                 op[4]>=op[5] || op[5]>64'(SLOT_BYTES) ||
                 op[4][1:0]!=2'b00 || op[5][1:0]!=2'b00 ||
                 op[6][63:32]!=32'd0 || op[7][63:32]!=32'd0) begin
                ok=1'b0;
              end else begin
                op_mode=cu_r5_mode(op[6][31:0],op[7][31:0]);
                if(chains[s][op_ch][2]>64'd1) begin
                  ok=1'b0;
                end else if(chains[s][op_ch][2][0]) begin
                  if(op_mac) begin
                    if(op_mode!=R5_TAIL_K) ok=1'b0;
                    else has_tk1[op_ch]=1'b1;
                  end else begin
                    if(op_mode!=R5_TAIL_FP) ok=1'b0;
                  end
                end else begin
                  if(op_mac) begin
                    if(op_mode==R5_TK1) has_tk1[op_ch]=1'b1;
                    else if(op_mode==R5_TK2) has_tk2[op_ch]=1'b1;
                    else ok=1'b0;
                  end else begin
                    if(op_mode!=R5_FP) ok=1'b0;
                  end
                end
                if(op_seed) has_seed[op_ch]=1'b1;
                if(op_mac) has_mac[op_ch]=1'b1;
                if(op_drain) has_drain[op_ch]=1'b1;
                for(int j=0;j<ROWS;j++) begin
                  if(j<r) begin
                    op_prev=operations[s][j];
                    dup_op=1'b1;
                    for(int w=0;w<8;w++) if(op_prev[w]!=op[w]) dup_op=1'b0;
                    if(dup_op) ok=1'b0;
                    if(INSTANCES==1 && op_prev[0]<64'(chains_o[s]) && op_prev[0]<64'(MAX_CHAINS)) begin
                      prev_ch=op_prev[0][3:0];
                      if(chains[s][prev_ch][0]==chains[s][op_ch][0] &&
                         op_prev[1]==op[1] && op_prev[2]==op[2] && op_prev[3]==op[3] &&
                         op_prev[4]<op[5] && op[4]<op_prev[5])
                        ok=1'b0;
                    end
                  end
                end
              end
            end
          end
        end
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            if(!has_seed[c] || !has_mac[c] || !has_drain[c]) ok=1'b0;
            if(!(has_tk1[c] || (has_tk2[c] && !chains[s][c][5][0]))) ok=1'b0;
            if(has_preload[c] && chains[s][c][8]>64'd0) begin
              tail_k=((chains[s][c][5]-64'd1)%chains[s][c][8])+64'd1;
              if((chains[s][c][8]<chains[s][c][5] &&
                  !(has_tk1[c] || (has_tk2[c] && !chains[s][c][8][0]))) ||
                 !(has_tk1[c] || (has_tk2[c] && !tail_k[0])))
                ok=1'b0;
            end
          end
        end
      end
      unwired=last_use_enable_o[s] || has_first_group1 ||
              has_unwired_geom || (INSTANCES==1 && (has_bank1 || has_n1_multi_chain));
      slot_complete=complete[s] && live_physical[s] && !revoked[s] && !fault_o;
      table_complete_o[s]=slot_complete;
      table_struct_ok_o[s]=ok;
      table_unwired_o[s]=unwired;
      slot_ok=exec_i && slot_complete && ok && !unwired;
      supported_o[s]=slot_ok;
      slot_stream=slot_ok && (|has_preload);
      if(slot_ok) begin
        // Forward transitive event reachability per chain for causal lock ordering.
        valid_ch_mask='0;
        for(int c=0;c<MAX_CHAINS;c++) begin
          valid_ch_mask[c]=(c<int'(chains_o[s]));
          chain_reach[c]=valid_ch_mask[c] ? (32'd1<<chain_ev[c]) : 32'd0;
          if(valid_ch_mask[c]) begin
            // verilator unroll_disable
            for(int step=0;step<ROWS;step++) begin
              next_reach=chain_reach[c];
              for(int e=0;e<ROWS;e++) begin
                next_reach[e]=next_reach[e] |
                    ((e<int'(actions_o[s])) && |(ev_deps[e] & chain_reach[c]));
              end
              chain_reach[c]=next_reach;
            end
          end
        end
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            ch=chains[s][c];
            slot_sources[c].valid=ch[1][0];
            slot_sources[c].slot=chain_slot_bit[c];
            slot_sources[c].phase=ch[0][5:0];
            slot_sources[c].k=ch[5][31:0];
            if(ch[1][0]) begin
              va=views[s][ch[9][4:0]];
              vb=views[s][ch[10][4:0]];
              a_base=va[0]+ch[11];
              b_base=vb[0]+ch[12];
              slot_sources[c].slice_k=ch[8][5:0];
              slot_sources[c].src[0]='{
                base:a_base[31:0],
                stride:ch[13][31:0],
                pc_begin:ch[15][31:0],
                pc_end:ch[16][31:0],
                bytes:{ch[3][4:0],1'b0},
                writable:va[5][0],
                view_begin:va[2][31:0],
                view_end:va[3][31:0]
              };
              slot_sources[c].src[1]='{
                base:b_base[31:0],
                stride:ch[14][31:0],
                pc_begin:ch[17][31:0],
                pc_end:ch[18][31:0],
                bytes:{ch[4][4:0],1'b0},
                writable:vb[5][0],
                view_begin:vb[2][31:0],
                view_end:vb[3][31:0]
              };
              slot_chain_binds[c]='{
                a_kind:ch[20][0],
                a_lock:ch[21][4:0],
                b_kind:ch[22][0],
                b_lock:ch[23][4:0],
                first_group:ch[19][0]
              };
            end
          end
        end
        for(int sl=0;sl<MAX_LOCKS;sl++) begin
          if(sl<int'(source_lock_counts_o[s])) begin
            lk=source_locks[s][sl];
            pref=lk[1];
            for(int c=MAX_CHAINS-1;c>=0;c--) begin
              if(c<int'(chains_o[s]) && lk[6][c]) begin
                lock_first_ch[sl]=c[3:0];
                lock_pmask[sl][chains[s][c][0][3:0]]=1'b1;
                if(chains[s][c][0][5:0]<lock_min_ph[sl]) lock_min_ph[sl]=chains[s][c][0][5:0];
                if(chains[s][c][0][5:0]>lock_max_ph[sl]) lock_max_ph[sl]=chains[s][c][0][5:0];
              end
            end
            slot_locks[sl].valid=1'b1;
            slot_locks[sl].producer_kind=lk[0][0];
            slot_locks[sl].producer_ref=pref[4:0];
            slot_locks[sl].view_idx=lk[2][4:0];
            slot_locks[sl].frame_offset=lk[3][31:0];
            slot_locks[sl].byte_length=lk[4][31:0];
            slot_locks[sl].depends_mask=lk[5][31:0];
            slot_locks[sl].consumer_mask=lk[6][9:0];
            slot_locks[sl].consumer_sides=actual_sides[sl];
            slot_locks[sl].expected_reads=lk[7][36:0];
            slot_locks[sl].phase_mask=lock_pmask[sl];
            slot_locks[sl].max_phase=lock_max_ph[sl];
            slot_locks[sl].first_chain=lock_first_ch[sl];
            if(!lk[0][0]) begin
              arow=actions[s][pref[4:0]];
              slot_locks[sl].move_event=arow[12][4:0];
              slot_locks[sl].is_dynamic=arow[4][0];
              slot_locks[sl].writer_base=arow[7][31:0];
              slot_locks[sl].writer_len=arow[8][31:0];
            end else begin
              wvrow=views[s][pref[4:0]];
              slot_locks[sl].writer_base=wvrow[0][31:0];
              slot_locks[sl].writer_len=wvrow[1][31:0];
              slot_locks[sl].writer_pc_begin=wvrow[2][31:0];
              slot_locks[sl].writer_pc_end=wvrow[3][31:0];
            end
          end
        end
        for(int c2=0;c2<MAX_CHAINS;c2++) begin
          reach_to[c2]='0;
          for(int c1=0;c1<MAX_CHAINS;c1++) begin
            reach_to[c2][c1]=valid_ch_mask[c1] && valid_ch_mask[c2] &&
                             (c1!=c2) && chain_reach[c1][chain_ev[c2]];
          end
        end
        // verilator unroll_disable
        for(int sl=0;sl<MAX_LOCKS;sl++) begin
          cm1=source_locks[s][sl][6][MAX_CHAINS-1:0] & valid_ch_mask;
          after_all[sl]='0;
          for(int c2=0;c2<MAX_CHAINS;c2++) begin
            after_all[sl][c2]=((cm1 & ~reach_to[c2])=='0);
          end
        end
        // verilator unroll_disable
        for(int sl=0;sl<MAX_LOCKS;sl++) begin
          if(sl<int'(source_lock_counts_o[s])) begin
            lk=source_locks[s][sl];
            cm1=lk[6][MAX_CHAINS-1:0] & valid_ch_mask;
            // verilator unroll_disable
            for(int sl2=0;sl2<MAX_LOCKS;sl2++) begin
              lk2=source_locks[s][sl2];
              cm2=lk2[6][MAX_CHAINS-1:0] & valid_ch_mask;
              ov=(lk[3] < lk2[3]+lk2[4]) && (lk2[3] < lk[3]+lk[4]);
              all_dep_12=((cm2 & ~after_all[sl])=='0);
              all_dep_21=((cm1 & ~after_all[sl2])=='0);
              ca_12=(lock_min_ph[sl2]>lock_max_ph[sl]) || all_dep_12;
              ca_21=(lock_min_ph[sl]>lock_max_ph[sl2]) || all_dep_21;
              same_dyn_or_loc=(lk[0]==lk2[0]) && (lk[1]==lk2[1]) && (lk[2]==lk2[2]) &&
                              (lk[3]==lk2[3]) && (lk[4]==lk2[4]) &&
                              (lk[0][0] || slot_locks[sl].is_dynamic);
              same_static_ext=!lk[0][0] && !lk2[0][0] && (lk[1]==lk2[1]) &&
                              !slot_locks[sl].is_dynamic;
              slot_locks[sl].temporal_excl_mask[sl2]=
                  (sl2<int'(source_lock_counts_o[s])) && (sl2!=sl) && !same_static_ext &&
                  ov && (ca_12 || ca_21 || same_dyn_or_loc);
            end
          end
        end
      end
    end
  end
  always_comb begin : g_v4_active_cam
    active_o='0;
    for(int cam=0;cam<SLOTS;cam++) for(int s=0;s<SLOTS;s++) begin
      if(counted[s] && ident_valid_i[cam] && resident_i[cam] && ready_i[cam] &&
         addr_i[64*cam+:64]==64'(s*SLOT_BYTES) && pid_i[64*cam+:64]==expected_pid[s] &&
         ver_i[64*cam+:64]==expected_ver[s] && epoch_i[64*cam+:64]==expected_epoch[s] &&
         hash_i[256*cam+:256]==expected_hash[s]) begin
        active_o[cam]=supported_o[s];
      end
    end
  end
`else
  for(genvar s=0;s<SLOTS;s++) begin : g_r5_slot_ok
    source_t slot_sources[MAX_CHAINS];
    logic slot_stream;
    for(genvar c=0;c<MAX_CHAINS;c++) begin : g_r5_src_out
      assign sources_o[s][c]=slot_sources[c];
    end
    assign stream_o[s]=slot_stream;
    always_comb begin : check_r5_slot
      logic ok,tail,preload,op_seed,op_mac,op_drain;
      logic [MAX_CHAINS-1:0] has_seed,has_mac,has_drain,has_tk1,has_tk2,has_preload;
      logic [ROWS-1:0] phase_owned;
      logic [5:0] n_phases,n_chains_act;
      logic [63:0] phase_inst[ROWS];
      logic [63:0] chain_slot_raw[MAX_CHAINS];
      logic [MAX_CHAINS-1:0] chain_slot_bit;
      logic [13:0][63:0] act;
      logic [18:0][63:0] ch;
      logic [5:0][63:0] va,vb;
      logic [7:0][63:0] op;
      logic [3:0] op_ch;
      logic [2:0] op_mode;
      logic [63:0] a_row,b_row,a_span,b_span,va_end,vb_end,a_base,b_base;
      logic slot_ok;
      ok=complete[s] && actions_o[s]<=6'(ROWS) && views_o[s]>=6'd1 && views_o[s]<=6'(ROWS) &&
         chains_o[s]<=4'(MAX_CHAINS) && operations_o[s]<=6'(ROWS);
      tail=1'b0;preload=1'b0;op_seed=1'b0;op_mac=1'b0;op_drain=1'b0;
      has_seed='0;has_mac='0;has_drain='0;has_tk1='0;has_tk2='0;has_preload='0;
      phase_owned='0;n_phases='0;n_chains_act='0;
      for(int r=0;r<ROWS;r++) phase_inst[r]=64'd0;
      for(int c=0;c<MAX_CHAINS;c++) begin
        chain_slot_raw[c]=64'd0;
        chain_slot_bit[c]=1'b0;
        slot_sources[c]='0;
      end
      act='0;ch='0;va='0;vb='0;op='0;op_ch='0;op_mode=R5_NONE;
      a_row=64'd0;b_row=64'd0;a_span=64'd0;b_span=64'd0;
      va_end=64'd0;vb_end=64'd0;a_base=64'd0;b_base=64'd0;
      slot_ok=1'b0;slot_stream=1'b0;
      if(ok) begin
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(actions_o[s])) begin
            act=actions[s][r];
            if(act[0]>64'd1 || act[1]>64'd1 || act[2]>64'd1 || act[3]>64'd1 ||
               !$onehot({act[3][0],act[2][0],act[1][0],act[0][0]})) begin
              ok=1'b0;
            end else if(act[2][0]) begin
              if(pairs_o[s]=='0 || act[9]==64'd0 || act[9]>64'(pairs_o[s])) begin
                ok=1'b0;
              end else begin
                phase_inst[n_phases[4:0]]=act[9];
                n_phases=n_phases+6'd1;
              end
            end else if(act[3][0]) begin
              if(pairs_o[s]=='0 || act[10]>=64'(pairs_o[s]) || act[11]>=64'd2 ||
                 n_chains_act>=6'(MAX_CHAINS)) begin
                ok=1'b0;
              end else begin
                chain_slot_raw[n_chains_act[3:0]]=act[10];
                chain_slot_bit[n_chains_act[3:0]]=act[10][0];
                n_chains_act=n_chains_act+6'd1;
              end
            end
          end
        end
        if(n_chains_act!=6'(chains_o[s])) ok=1'b0;
        if((pairs_o[s]!='0) != (n_phases!=6'd0)) ok=1'b0;
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            ch=chains[s][c];
            if(ch[0]>=64'(n_phases) || ch[1]>64'd1 || ch[2]>64'd1) begin
              ok=1'b0;
            end else begin
              if(chain_slot_raw[c]>=phase_inst[ch[0][4:0]]) ok=1'b0;
              phase_owned[ch[0][4:0]]=1'b1;
              preload=ch[1][0];
              tail=ch[2][0];
              if(tail) begin
                if(ch[3]!=64'd12 || ch[4]<64'd1 || ch[4]>64'd16 ||
                   ch[6]!=64'h0fff || ch[7]!=((64'd1<<ch[4][4:0])-64'd1))
                  ok=1'b0;
              end else begin
                if(ch[3]!=64'd16 || ch[4]!=64'd16 || ch[6]!=64'hffff || ch[7]!=64'hffff)
                  ok=1'b0;
              end
              if(ch[5]<64'd1 || ch[5]>64'hffff_ffff) ok=1'b0;
              if(!preload) begin
                for(int w=8;w<19;w++) if(ch[w]!=64'd0) ok=1'b0;
              end else begin
                has_preload[c]=1'b1;
                a_row=ch[3]<<1;
                b_row=ch[4]<<1;
                if(ch[8]<64'd1 || ch[8]>64'd32 || ch[8]>ch[5] ||
                   ch[8]*a_row>64'd1024 || ch[8]*b_row>64'd1024 ||
                   ch[9]>=64'(views_o[s]) || ch[10]>=64'(views_o[s])) begin
                  ok=1'b0;
                end else begin
                  va=views[s][ch[9][4:0]];
                  vb=views[s][ch[10][4:0]];
                  if(va[4]!=64'd1 || vb[4]!=64'd1 || va[5]>64'd1 || vb[5]>64'd1 ||
                     va[0]>64'(frame_o[s]) || va[1]==64'd0 || va[1]>64'(frame_o[s])-va[0] ||
                     vb[0]>64'(frame_o[s]) || vb[1]==64'd0 || vb[1]>64'(frame_o[s])-vb[0] ||
                     va[2]>=va[3] || va[3]>64'(SLOT_BYTES) || va[2][1:0]!=2'b00 || va[3][1:0]!=2'b00 ||
                     vb[2]>=vb[3] || vb[3]>64'(SLOT_BYTES) || vb[2][1:0]!=2'b00 || vb[3][1:0]!=2'b00) begin
                    ok=1'b0;
                  end else begin
                    va_end=va[0]+va[1];
                    vb_end=vb[0]+vb[1];
                    if(stack_low_o[s]<stack_top_o[s] &&
                       ((va[0]<64'(stack_top_o[s]) && 64'(stack_low_o[s])<va_end) ||
                        (vb[0]<64'(stack_top_o[s]) && 64'(stack_low_o[s])<vb_end)))
                      ok=1'b0;
                    if(ch[11]>64'hffff_ffff || ch[12]>64'hffff_ffff ||
                       ch[13]>64'hffff_ffff || ch[14]>64'hffff_ffff ||
                       ch[13]<a_row || ch[14]<b_row ||
                       ch[11][0] || ch[12][0] || ch[13][0] || ch[14][0] ||
                       va[0][0] || vb[0][0]) begin
                      ok=1'b0;
                    end else begin
                      a_span=(ch[5]-64'd1)*ch[13]+a_row;
                      b_span=(ch[5]-64'd1)*ch[14]+b_row;
                      if(ch[11]>va[1] || a_span>va[1]-ch[11] ||
                         ch[12]>vb[1] || b_span>vb[1]-ch[12])
                        ok=1'b0;
                    end
                    if(ch[15]>=ch[16] || ch[17]>=ch[18] ||
                       ch[15][1:0]!=2'b00 || ch[16][1:0]!=2'b00 ||
                       ch[17][1:0]!=2'b00 || ch[18][1:0]!=2'b00 ||
                       ch[15]<va[2] || ch[16]>va[3] || ch[17]<vb[2] || ch[18]>vb[3] ||
                       (ch[15]<ch[18] && ch[17]<ch[16]))
                      ok=1'b0;
                  end
                end
              end
            end
          end
        end
        for(int p=0;p<ROWS;p++) begin
          if(p<int'(n_phases) && !phase_owned[p]) ok=1'b0;
        end
        for(int r=0;r<ROWS;r++) begin
          if(r<int'(operations_o[s])) begin
            op=operations[s][r];
            if(op[0]>=64'(chains_o[s]) || op[0]>=64'(MAX_CHAINS) ||
               op[1]>64'd1 || op[2]>64'd1 || op[3]>64'd1) begin
              ok=1'b0;
            end else begin
              op_seed=op[1][0];
              op_mac=op[2][0];
              op_drain=op[3][0];
              op_ch=op[0][3:0];
              if(!$onehot({op_drain,op_mac,op_seed}) ||
                 (INSTANCES>1 && op[4]<64'd4) ||
                 op[4]>=op[5] || op[5]>64'(SLOT_BYTES) ||
                 op[4][1:0]!=2'b00 || op[5][1:0]!=2'b00 ||
                 op[6][63:32]!=32'd0 || op[7][63:32]!=32'd0) begin
                ok=1'b0;
              end else begin
                op_mode=cu_r5_mode(op[6][31:0],op[7][31:0]);
                if(chains[s][op_ch][2]>64'd1) begin
                  ok=1'b0;
                end else if(chains[s][op_ch][2][0]) begin
                  if(op_mac) begin
                    if(op_mode!=R5_TAIL_K) ok=1'b0;
                    else has_tk1[op_ch]=1'b1;
                  end else begin
                    if(op_mode!=R5_TAIL_FP) ok=1'b0;
                  end
                end else begin
                  if(op_mac) begin
                    if(op_mode==R5_TK1) has_tk1[op_ch]=1'b1;
                    else if(op_mode==R5_TK2) has_tk2[op_ch]=1'b1;
                    else ok=1'b0;
                  end else begin
                    if(op_mode!=R5_FP) ok=1'b0;
                  end
                end
                if(op_seed) has_seed[op_ch]=1'b1;
                if(op_mac) has_mac[op_ch]=1'b1;
                if(op_drain) has_drain[op_ch]=1'b1;
              end
            end
          end
        end
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            if(!has_seed[c] || !has_mac[c] || !has_drain[c]) ok=1'b0;
            if(!(has_tk1[c] || (has_tk2[c] && !chains[s][c][5][0]))) ok=1'b0;
            if(has_preload[c] && !has_tk1[c] && chains[s][c][8][0]) ok=1'b0;
          end
        end
      end
      slot_ok=exec_i && complete[s] && live_physical[s] && !revoked[s] && !fault_o && ok;
      supported_o[s]=slot_ok;
      slot_stream=slot_ok && (|has_preload);
      if(slot_ok) begin
        for(int c=0;c<MAX_CHAINS;c++) begin
          if(c<int'(chains_o[s])) begin
            ch=chains[s][c];
            slot_sources[c].valid=ch[1][0];
            slot_sources[c].slot=chain_slot_bit[c];
            slot_sources[c].phase=ch[0][5:0];
            slot_sources[c].k=ch[5][31:0];
            if(ch[1][0]) begin
              va=views[s][ch[9][4:0]];
              vb=views[s][ch[10][4:0]];
              a_base=va[0]+ch[11];
              b_base=vb[0]+ch[12];
              slot_sources[c].slice_k=ch[8][5:0];
              slot_sources[c].src[0]='{
                base:a_base[31:0],
                stride:ch[13][31:0],
                pc_begin:ch[15][31:0],
                pc_end:ch[16][31:0],
                bytes:{ch[3][4:0],1'b0},
                writable:va[5][0],
                view_begin:va[2][31:0],
                view_end:va[3][31:0]
              };
              slot_sources[c].src[1]='{
                base:b_base[31:0],
                stride:ch[14][31:0],
                pc_begin:ch[17][31:0],
                pc_end:ch[18][31:0],
                bytes:{ch[4][4:0],1'b0},
                writable:vb[5][0],
                view_begin:vb[2][31:0],
                view_end:vb[3][31:0]
              };
            end
          end
        end
      end
    end
  end
`endif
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
`ifdef CN_CU_R5_EXEC
    phase_ordinal_o=0;
    for(int i=0;i<ROWS;i++) if(i<int'(query_action_i) && actions[query_slot_i][i][2][0]) phase_ordinal_o++;
`endif
  end
`ifndef CN_CU_R5_EXEC
`ifdef CN_CU_MULTI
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
`endif
endmodule
