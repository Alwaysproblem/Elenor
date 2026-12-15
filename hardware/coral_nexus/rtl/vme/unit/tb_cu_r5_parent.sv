// Check both authorization paths against the same accepted and settled native lanes.
`timescale 1ns/1ps
module tb_cu_r5_parent;
  import vme_policy_pkg::*;
  `include "cu_r5_modes.svh"
  bit clk,rst_n,entry,open;
  bit [9:0] active;
  bit [5:0] parent;
  bit [4:0] selected;
  bit [18:0][63:0] shape;
  logic [7:0][63:0] ops[32];
  bit [3:0] accept,valid,fire,is_tn,previous;
  bit [3:0][3:0] kind;
  bit [3:0][31:0] mt,vt,pc,tss;
  bit [3:0][7:0] vl;
  bit [3:0][63:0] tag;
  wire [1:0][3:0] bad;
  wire [1:0] done;
  wire [1:0][3:0][31:0] slice_index;
  wire [1:0][3:0][4:0] first_row;
  wire [1:0][3:0][5:0] rows;
  wire [1:0][3:0] paired;
  integer checks;
  // These values come from w5_c048_mode_tables_v1.json, not the DUT decoder.
  localparam logic [31:0] FP=12321, BF=12322, FVT=210, BVT=457;
  for(genvar m=0;m<2;m++) begin : g
    cu_r5_parent_check #(.MULTI(m!=0)) dut(
      .clk,.rst_n,.live_i(1'b1),.entry_i(entry),.generation_i(16'd7),.text_base_i(64'd4096),
      .count_i(6'd3),.operations_i(ops),.active_i(active),.open_i(open),.open_chain_i(6'd0),
      .parent_i(parent),.shape_i(shape),.selected_i(selected),.accept_i(accept),.valid_i(valid),
      .fire_i(fire),.tn_i(is_tn),.prev_vl_i(previous),.accept_tag_i(tag),.tag_i(tag),
      .accept_pc_i(pc),.pc_i(pc),.mtype_i(mt),.vtype_i(vt),.drain_i(tss),.accept_step_i(kind),
      .step_i(kind),.tile_i('0),.vl_i(vl),.reject_o(bad[m]),
      .slice_o(slice_index[m]),.first_row_o(first_row[m]),.rows_o(rows[m]),.paired_o(paired[m]),
      .drained_o(done[m]));
  end
  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic check(input bit ok,input string message);
    checks++;
    if(!ok) $fatal(1,"CU_R5_PARENT_ASSERT %s checks=%0d bad=%b done=%b",message,checks,bad,done);
  endtask
  task automatic cfg(input logic [3:0] op,input int m,input int v,input bit denied=0);
    valid=1;kind[0]=op;mt[0]=m;vt[0]=v;is_tn[0]=op==VME_OP_MSET_DIM;#1;
    check(bad[0][0]==denied && bad[1][0]==denied,"mode transition");
    fire=4'(!denied);tick();valid=0;fire=0;
  endtask
  task automatic start_parent(input int row,input int lanes,input int id);
    selected=5'(row);tag[2]=(64'd7<<45) | (64'(checks)<<13);
    case(row)
      0:kind[2]=VME_OP_TILE_SEED;
      1:kind[2]=VME_OP_TILE_MAC;
      default:kind[2]=VME_OP_TILE_DRAIN_MV;
    endcase
    pc[2]=4096+32*row;mt[2]=row==1 ? BF : FP;vt[2]=row==1 ? BVT : FVT;
    vl[2]=8'(lanes);tss[2]=id;accept=4;tick();accept=0;valid=4;#1;
  endtask
  task automatic resolve(input logic [1:0] denied,input string message,input bit commit=1);
    #1;check({bad[1][2],bad[0][2]}==denied,message);
    fire=(commit && denied==0) ? 4'd4 : 4'd0;tick();fire=0;valid=0;
  endtask
  initial begin
    for(int i=0;i<32;i++) ops[i]='0;
    for(int i=0;i<3;i++) begin
      ops[i][i+1]=1;ops[i][4]=64'(i)*32;ops[i][5]=64'(i)*32+4;
      ops[i][6]=64'(i==1 ? BF : FP);ops[i][7]=64'(i==1 ? BVT : FVT);
    end
    shape[2]=1;shape[3]=12;shape[4]=11;shape[5]=5;shape[6]=4095;shape[7]=2047;
    tick();rst_n=1;entry=1;tick();entry=0;open=1;tick();open=0;active=1;
    cfg(VME_OP_MSET,BF,BVT,1); // NONE cannot go directly to MAC
    cfg(VME_OP_MSET,16417,FVT,1); // reference mode cannot seed TM12
    cfg(VME_OP_MSET,FP,FVT);
    cfg(VME_OP_MSET_DIM,FP,FVT);
    previous=1;cfg(VME_OP_MSET_DIM,FP,FVT,1);previous=0;
    start_parent(0,16,0);selected=1;resolve(2'b10,"selector not an N1 requirement");
    start_parent(0,16,0);tag[2]^=64'd1<<45;resolve(3,"stale E2 identity");
    start_parent(0,16,0);pc[2]+=4;resolve(3,"different settle PC");
    start_parent(0,16,0);resolve(0,"seed");
    start_parent(0,16,0);resolve(3,"duplicate seed");
    cfg(VME_OP_VSET,0,0);cfg(VME_OP_MSET,16418,BVT,1);
    cfg(VME_OP_MSET,BF,BVT);cfg(VME_OP_MSET_DIM,BF,BVT);
    start_parent(1,10,0);resolve(3,"short TN");
    start_parent(1,11,0);resolve(0,"uncommitted MAC",0);
    repeat(4) begin start_parent(1,11,0);resolve(0,"TK1");end
    cfg(VME_OP_MSET,FP,FVT);cfg(VME_OP_MSET_DIM,FP,FVT);
    start_parent(2,16,0);resolve(3,"early drain");
    cfg(VME_OP_MSET,BF,BVT);cfg(VME_OP_MSET_DIM,BF,BVT);
    start_parent(1,11,0);resolve(0,"last K");
    start_parent(1,11,0);resolve(3,"extra K");
    cfg(VME_OP_MSET,FP,FVT);cfg(VME_OP_MSET_DIM,FP,FVT);
    start_parent(2,16,12);resolve(3,"inactive row");
    for(int i=11;i>=0;i--) begin
      check(done==0,"missing row");start_parent(2,16,i);resolve(0,"active row");
      start_parent(2,16,i);resolve(3,"duplicate row");
    end
    check(done==3,"all active rows");
    entry=1;tick();check(done==0,"new owner retains no drain");
    // Reuse this logical ordinal for 2+2+1. Neither a stalled settlement
    // nor a held selector consumes the first row of the next group.
    entry=0;shape[1]=1;shape[8]=2;open=1;tick();open=0;
    cfg(VME_OP_MSET,FP,FVT);cfg(VME_OP_MSET_DIM,FP,FVT);
    start_parent(0,16,0);resolve(0,"preload seed");
    cfg(VME_OP_MSET,BF,BVT);cfg(VME_OP_MSET_DIM,BF,BVT);
    for(int k=0;k<5;k++) begin
      if(k==2) begin start_parent(1,11,0);resolve(0,"held next group",0);end
      start_parent(1,11,0);
      for(int m=0;m<2;m++) begin
        check(!paired[m][2] && slice_index[m][2]==k/2 && first_row[m][2]==5'(k%2) &&
              rows[m][2]==(k==4 ? 6'd1 : 6'd2),"wrong accepted slice");
      end
      resolve(0,"accepted preload");
    end
    // Export the decoded set, including all disallowed transitions, for comparison to both JSONs.
    for(int i=0;i<7;i++) for(int j=0;j<7;j++)
      $display("TRANSITION %0d %0d %0d",i,j,cu_r5_transition(3'(i),3'(j)));
    $display("T027_PASS tb_cu_r5_parent checks=%0d",checks);$finish;
  end
endmodule
