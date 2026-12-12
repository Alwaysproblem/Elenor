// Directed stage-boundary exercise. The instruction and response buses are
// independently driven. No testbench arithmetic is substituted for the DUT.
`timescale 1ns/1ps
module tb_cu_inst;
  import c033_event_pkg::*;
  import c038_scalar_pkg::*;
  import vme_policy_pkg::*;
  `include "cu_exec_carriers.svh"
  bit clk,rst_n,valid,ctx,selecting;
  bit [31:0] inst,seqno;
  bit [1:0] cancel,redirect;
  owner_t [1:0] owners;
  logic [13:0][63:0] action;
  logic [8:0][63:0] operation;
  bit [5:0] ordinal;
  bit [3:0] busy,accept,settle,fire;
  bit [3:0][3:0] step,mt;
  bit [3:0][31:0] pc,mtype,vtype,drain;
  bit [3:0][63:0] tag;
  bit [2:0] commit;
  bit [2:0][63:0] returned;
  wire [1:0] armed,idle;
  wire [1:0][3:0] route;
  wire [3:0] reject;
  wire ready,fault,select_fire,protocol_error;
  wire [1:0][4:0] outstanding;
  wire [1:0][2:0] settled;
  wire [1:0] stale;
  wire settle_fault;
  bit [1:0] rv_done;
  bit [1:0][31:0] rv_seq;
  logic [1:0][2:0] accepted_route;
  wire [2:0][15:0] complete_gen;
  wire [2:0] complete_ctx;
  wire [3:0] accepted_ctx,move;
  wire [3:0][15:0] accepted_gen;
  word_t [1:0] epoch;
  int checks;
  localparam logic [15:0] GEN=16'h815b;
  for(genvar i=0;i<4;i++) begin
    assign move[i]=step[i]==VME_OP_TILE_DRAIN_MV;
    assign accepted_ctx[i]=tag[i][0];
    assign accepted_gen[i]=tag[i][60:45];
  end
  for(genvar i=0;i<3;i++) begin
    assign complete_ctx[i]=returned[i][0];
    assign complete_gen[i]=returned[i][60:45];
  end
  for(genvar c=0;c<2;c++) assign accepted_route[c]=route[c][2:0];
  wire [1:0] engine_closed=idle & {outstanding[1]==0,outstanding[0]==0};
  bit [1:0] end_drain=2'b11;
  wire c040_endpoint_pkg::launch_desc_t [63:0] empty_views;
  for(genvar k=0;k<64;k++) assign empty_views[k]='0;
  cu_tile_issue #(.INSTANCES(3)) dut(
    .clk,.rst_n,.exec_i(1'b1),.valid_i(valid),.ctx_i(ctx),.inst_i(inst),.rs_i('0),.frame_cpu_i('0),
    .current_i(2'b11),.entry_i('0),.cancel_i(cancel),.engine_closed_i(engine_closed),.task_pairs_i({2'd1,2'd2}),
    .end_drain_i(end_drain),
    .select_i(selecting),.operation_valid_i(1'b1),.operation_i(operation),.select_pc_i(32'd16),.issue_seq_i(seqno),
    .text_base_i('0),.redirect_i(redirect),.busy_i(busy),.accept_i(accept),.accept_ctx_i(accepted_ctx),
    .accept_tag_i(tag),.accept_step_i(step),.accept_pc_i(pc),.settle_i(settle),.settle_fire_i(fire),
    .settle_ctx_i(accepted_ctx),.settle_tag_i(tag),.settle_mt_i(mt),.settle_mtype_i(mtype),.settle_vtype_i(vtype),
    .settle_drain_i(drain),.route_o(route),.pending_o(armed),.idle_o(idle),.selected_row_o(),.selected_group_o(),
    .reject_o(reject),.select_fire_o(select_fire),.owner_i(owners),.issue_gen_i(GEN),.program_epoch_i(epoch),
    .frame_gen_i('0),.frame_size_i('0),.action_valid_i(1'b1),.a(action),.bind_cap_i('0),.chain_ordinal_i(ordinal),
    .input_mask_i('0),.output_mask_i('0),.descs_i(empty_views),.desc_count_i('0),.early_live_i('0),.early_known_i('0),
    .early_start_i('0),.early_len_i('0),.bridge_live_i('0),.bridge_write_i('0),.bridge_ctx_i('0),.bridge_addr_i('0),
    .bridge_len_i('0),.legacy_fire_i(1'b0),.legacy_pass_o(),.ready_o(ready),.fault_o(fault),.rsp_o(),
    .mfe_valid_o(),.mfe_ready_i(1'b1),.mfe_o(),.term_valid_i(1'b0),.term_i('0),.term_ready_o(),.cancel_valid_o(),
    .cancel_txn_o(),.alloc_valid_o(),.alloc_can_i(1'b1),.alloc_reject_i(1'b0),.alloc_key_o(),.alloc_kind_o(),
    .comp_valid_o(),.comp_ready_i(1'b1),.comp_o(),.wait_valid_o(),.wait_key_o(),.wait_ready_i(1'b0),
    .wait_reject_i(1'b0),.wait_park_i(1'b0),.wait_dok_i(1'b0),.wait_dfail_i(1'b0),.armed_i('0),.wake_ok_i('0),
    .wake_fail_i('0),.outstanding_o(),.chain_active_o(),.any_protocol_error_o(protocol_error));

  vme_settle_tracker #(.COMPLETE_LANES(3),.RV_RETIRE_LANES(2)) tracker(
    .clk_i(clk),.rst_ni(rst_n),.e2_accept_valid_i(accept),.e2_accept_is_tile_i(accept),
    .e2_accept_ctx_i(accepted_ctx),.e2_accept_gen_i(accepted_gen),.e2_accept_tag_i(tag),
    .route_i(accepted_route),.drain_i(move),.completion_valid_i(commit),.completion_ctx_i(complete_ctx),
    .completion_gen_i(complete_gen),.completion_tag_i(returned),.rvv_valid_i(rv_done),.rvv_ctx_i(2'b10),
    .rvv_gen_i({2{GEN}}),.rvv_op_seq_i(rv_seq),.rvv_is_vtmv_i(rv_done),.reject_valid_i(reject),
    .reject_ctx_i(accepted_ctx),.reject_gen_i(accepted_gen),.reject_tag_i(tag),.ctx_reset_i('0),
    .settle_valid_o(),.settle_count_o(settled),.outstanding_o(outstanding),.stale_completion_o(stale),
    .overflow_o(),.fault_o(settle_fault));

  // Arbitration under pressure at the actual W3 return endpoint.
  bit [2:0] heads;
  bit [2:0][63:0] payload;
  bit sink_ready,flush;
  wire [2:0] pop;
  wire offered;
  wire [63:0] response;
  cn_cu_return_mux #(.T(logic [63:0]),.LANES(3)) mux(
    .clk,.rst_n,.clear(flush),.valid_i(heads),.data_i(payload),.pop_o(pop),
    .valid_o(offered),.data_o(response),.ready_i(sink_ready));
  bit [1:0] window_start,window_end;
  bit [11:0] flags_valid,flags_ctx;
  bit [11:0][15:0] flags_gen;
  bit [11:0][4:0] flags_bits;
  wire [1:0] window_ok;
  wire [1:0][4:0] observed_flags;
  wire flags_fault;
  vme_flags_window #(.VME_LANES(12)) flags(
    .clk_i(clk),.rst_ni(rst_n),.rvv_delta_valid_i('0),.rvv_delta_ctx_i('0),
    .rvv_delta_gen_i('0),.rvv_delta_fflags_i('0),.rvv_delta_vxsat_i('0),
    .vme_delta_valid_i(flags_valid),.vme_delta_ctx_i(flags_ctx),.vme_delta_gen_i(flags_gen),
    .vme_delta_fflags_i(flags_bits),.task_begin_valid_i(window_start),.task_begin_ctx_gen_i({2{GEN}}),
    .task_begin_program_id_i('0),.task_begin_program_version_i('0),.task_begin_program_epoch_i('0),
    .task_begin_slot_addr_i('0),.task_end_valid_i(window_end),.task_end_ok_i('1),
    .ctx_cancel_i(cancel),.ctx_reset_i('0),.snap_valid_o(),.snap_ok_o(window_ok),.snap_vme_valid_o(),
    .snap_ctx_gen_o(),.snap_program_id_o(),.snap_program_version_o(),.snap_program_epoch_o(),
    .snap_slot_addr_o(),.snap_rvv_fflags_o(),.snap_rvv_vxsat_o(),.snap_vme_fflags_o(observed_flags),
    .window_open_o(),.fault_o(flags_fault));

  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic ck(input logic ok,input string msg);
    if(ok !== 1'b1) $fatal(1,"T007_ASSERT %s seq=%0d",msg,seqno);
    checks++;
  endtask
  function automatic logic [31:0] imm(input logic [11:0] csr,input logic [4:0] idx);
    return {csr,idx,3'b101,5'd0,7'h73};
  endfunction
  task automatic begin_action(input bit c,phase,input int slot);
    ctx=c;valid=1;action='0;action[phase?2:3]=1;action[9]=phase ? (c ? 1 : 2) : 0;
    action[10]=phase?0:64'(slot);action[12]=phase?0:64'(slot+1);ordinal=6'(slot);
    inst=imm(CU_CSR_ACTION_SUBMIT,action[12][4:0]);#1;ck(ready && !fault,"group admission");tick();
    valid=0;tick();tick();
  endtask
  task automatic arm(input bit c, input int slot,input logic [3:0] cls);
    ctx=c;valid=1;selecting=1;inst=imm(12'(`CN_SELECT_ADDRESS),5'(slot));
    operation='0;operation[0]=64'(slot);operation[1][0]=cls==VME_OP_TILE_SEED;
    operation[2][0]=cls==VME_OP_TILE_MAC;operation[3][0]=cls==VME_OP_TILE_DRAIN_MV;
    operation[4]=20;operation[5]=24;operation[6]=64'(cls==VME_OP_TILE_MAC ? CU_BF16_TK2_MTYPE : CU_FP32_MTYPE);
    operation[7]=64'(cls==VME_OP_TILE_MAC ? CU_BF16_TK2_VTYPE : CU_FP32_VTYPE);
    operation[8]=cls==VME_OP_TILE_MAC ? 64'(slot) : 0;seqno+=2;#1;
    ck(ready && !fault && select_fire,"select");tick();
    valid=0;selecting=0;#1;
  endtask
  task automatic parent(input bit c,input int slot,input logic [3:0] cls,input int row,input int p);
    arm(c,slot,cls);
    repeat(3) begin
      ck(armed[c],"stall retained");ck(route[c]==(4'd1<<p),"mapped destination");tick();
    end
    step[1]=cls;tag[1]={3'd0,GEN,seqno+1'b1,8'd1,seqno[4:1],c};pc[1]=20;
    mtype[1]=operation[6][31:0];vtype[1]=operation[7][31:0];mt[1]=4;drain[1]=(4<<27)|row;
    accept=2;tick();accept=0;settle=2;fire=2;#1;
    ck(!armed[c] && route[c]==0,"one shot");ck(!protocol_error && reject==0,"matched settlement");
    tick();settle=0;fire=0;
    if(cls==VME_OP_TILE_DRAIN_MV) begin
      rv_seq[c]=seqno+1'b1;rv_done[c]=1;tick();rv_done=0;ck(!settle_fault,"row return");
    end else returned[p]=tag[1];
  endtask
  task automatic end_slot(input int slot);
    valid=1;ctx=0;inst=imm(CU_CSR_CHAIN_END,5'(slot));end_drain[0]=0;
    #1;ck(!ready && !fault,"older store");tick();end_drain[0]=1;
    #1;ck(ready && !fault,"end");tick();valid=0;
    // Unrelated postprocessing starts immediately and keeps the core busy
    // through W6. It cannot retroactively turn an accepted END into a stall.
    end_drain[0]=0;tick();
    if(slot==0) ck(dut.terminal_ack[0][0] && dut.phase_release[0],"postprocessing held grant");
    tick();end_drain[0]=1;tick();
  endtask
  initial begin
    owners='0;epoch='0;seqno=32'h8000_0100;
    for(int c=0;c<2;c++) begin
      owners[c].ctx.ctx_slot=64'(c);owners[c].ctx.ctx_generation=64'(GEN);
      owners[c].task_key.task_id=64'h1_0000_0033+64'(c);
    end
    tick();rst_n=1;
    window_start=3;tick();window_start=0;
    payload={64'h8000_0002,64'h8000_0001,64'h8000_0000};
    heads=4;tick();heads=7;
    repeat(4) begin #1;ck(offered && response==payload[2] && pop==0,"held return");tick();end
    sink_ready=1;
    for(int j=2;j<11;j++) begin
      #1;ck(offered && response==payload[j%3] && pop==(3'd1<<(j%3)),"round robin");
      tick();payload[j%3]+=64'd4;
    end
    flush=1;#1;ck(!offered && pop==0,"return flush");tick();heads=0;flush=0;
    begin_action(0,1,0);begin_action(0,0,1);begin_action(0,0,0);
    begin_action(1,1,0);begin_action(1,0,0);
    ck(dut.active==3 && dut.routes[0][1]==2 && dut.routes[1][0]==4,"independent owners");
    arm(0,0,VME_OP_TILE_SEED);epoch[0][32]=1;#1;ck(route[0]==0,"epoch changed");
    epoch[0]='0;redirect[0]=1;tick();redirect=0;ck(!armed[0],"redirect");
    parent(0,1,VME_OP_TILE_SEED,0,1);parent(1,0,VME_OP_TILE_SEED,0,2);parent(0,0,VME_OP_TILE_SEED,0,0);
    ck(outstanding[0]==2 && outstanding[1]==1,"outstanding");
    // An in-date parent arriving from the wrong physical return lane is still stale.
    {returned[0],returned[1]}={returned[1],returned[0]};
    commit=3;tick();ck(settle_fault && stale[0] && outstanding[0]==2,"foreign instance");
    {returned[0],returned[1]}={returned[1],returned[0]};
    returned[2][45]=~returned[2][45];commit=4;tick();ck(settle_fault && stale[1] && outstanding[1]==1,"stale generation");
    flags_gen={12{GEN}};flags_gen[10][15]=~flags_gen[10][15];flags_ctx[11:8]='1;
    flags_valid=12'b1100_0001_0001;flags_bits[0]=5'd16;flags_bits[4]=5'd4;
    flags_bits[10]=5'd16;flags_bits[11]=5'd5;window_end=3;
    returned[2][45]=~returned[2][45];commit=7;tick();commit=0;
    ck(!settle_fault && outstanding==0 && settled[0]==2 && settled[1]==1,"simultaneous return");
    ck(!flags_fault && window_ok==3 && observed_flags=={5'd4,5'd20},"flag fold");
    flags_valid=0;window_end=0;
    commit=1;tick();commit=0;ck(settle_fault && settled[0]==0,"duplicate completion");
    parent(0,0,VME_OP_TILE_MAC,0,0);parent(0,1,VME_OP_TILE_MAC,0,1);commit=3;tick();commit=0;
    ck(!settle_fault && settled[0]==2,"mac return");
    for(int i=0;i<16;i++) for(int s=0;s<2;s++) parent(0,s,VME_OP_TILE_DRAIN_MV,i,s);
    busy=4;#1;ck(idle==1,"unrelated busy");end_slot(1);ck(dut.active==3,"partial release");
    end_slot(0);ck(dut.active==2 && dut.owned[1]==4,"owner release");
    cancel=2;repeat(4) tick();ck(dut.active==2,"busy cancel");busy=0;repeat(6) tick();
    ck(dut.active==0,"cancel drained");
    $display("T007_PASS tb_cu_inst checks=%0d",checks);$finish;
  end
endmodule
