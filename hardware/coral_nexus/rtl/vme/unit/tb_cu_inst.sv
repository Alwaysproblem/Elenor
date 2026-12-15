// Directed stage-boundary exercise. The instruction and response buses are
// independently driven. No testbench arithmetic is substituted for the DUT.
`timescale 1ns/1ps
// The quad schedule extends the terminal bench, never the N=3 single-Task body.
`ifdef CN_CU_QUAD
`ifndef CN_CU_TERMINALS
`define CN_CU_TERMINALS
`endif
`endif
`ifdef CN_CU_QUAD
module tb_cu_quad;
`elsif CN_CU_TERMINALS
module tb_cu_terminals;
`else
module tb_cu_inst;
`endif
  import c033_event_pkg::*;
  import c038_scalar_pkg::*;
  import vme_policy_pkg::*;
  `include "cu_exec_carriers.svh"
  localparam int N=`CN_CU_INSTANCES, FLAG_LANES=4*N;
  localparam logic [1:0][1:0] PAIRS={N==4 ? 2'd2 : 2'd1,2'd2};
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
  bit [N-1:0] commit;
  bit [N-1:0][63:0] returned;
  wire [1:0] armed,idle;
  wire [1:0][3:0] route;
  wire [3:0] reject;
  wire ready,fault,select_fire,protocol_error;
  bit publish_ready=1;
  wire release_valid,can_wait,alloc;
  wire [31:0] release_txn;
  wire [1:0] selected_bank;
  wire [1:0][31:0] selected_txn;
  wire [1:0][5:0] selected_block;
  bit [1:0] operands_closed=2'b11;
  wire event_key_t wait_key,alloc_key;
  wire alloc_can,alloc_reject,comp_valid,stored,wait_ready,wait_reject,wait_park,dok,dfail;
  wire [1:0] alloc_kind,transport,w6_armed,wake_ok,wake_fail;
  wire c033_event_pkg::completion_t terminal;
  c033_event_pkg::completion_t [1:0] offered_terminal;
  bit bad_incarnation;
  bit [1:0] entry,stale_cancel,tracker_reset;
  bit [3:0] extra_e2;
  bit [15:0] issue_gen_xor;
  bit [3:0] corruption;
  bit rival_valid,replay_valid;
  c033_event_pkg::completion_t rival,replay;
  event_key_t query_key;
  wire event_view_t queried;
  wire counts_t [1:0] counts;
  wire [1:0] w6_live,mfe_inflight,overflow;
  wire [1:0][4:0] late_delta;
  wire alloc_ready,refused,collision;
  wire word_t live_count;
  wire mfe_valid,mfe_ready,term_valid,term_ready,cancel_valid;
  wire [31:0] cancel_txn;
  wire c032_mfe_pkg::mfe_desc_t desc;
  wire c032_mfe_pkg::mfe_terminal_t term;
  context_key_t [1:0] cancel_owner;
  bit [1:0][4:0][31:0] transactions;
  bit [1:0][4:0] banks;
  bit [1:0][15:0] isolate_gen;
  wire [1:0] isolated;
  wire [1:0][63:0] isolated_tag;
  wire [1:0][4:0] outstanding;
  wire [1:0][2:0] settled;
  wire [1:0] stale;
  wire settle_fault;
  bit [1:0] rv_done;
  bit [1:0][31:0] rv_seq;
  wire [1:0][N-1:0] accepted_route;
  wire [N-1:0][15:0] complete_gen;
  wire [N-1:0] complete_ctx;
  wire [3:0] accepted_ctx,move;
  wire [3:0][15:0] accepted_gen;
  word_t [1:0] epoch;
  int checks;
  localparam logic [15:0] GEN=16'h815b;
  bit [1:0][15:0] rv_gen={2{GEN}};
  wire [15:0] issue_gen=owners[ctx].ctx.ctx_generation[15:0] ^ issue_gen_xor;
  for(genvar i=0;i<4;i++) begin
    assign move[i]=step[i]==VME_OP_TILE_DRAIN_MV;
    assign accepted_ctx[i]=tag[i][0];
    assign accepted_gen[i]=tag[i][60:45];
  end
  for(genvar i=0;i<N;i++) begin
    assign complete_ctx[i]=returned[i][0];
    assign complete_gen[i]=returned[i][60:45];
  end
  for(genvar c=0;c<2;c++) assign accepted_route[c]=route[c][N-1:0];
  wire [1:0] engine_closed=idle & {outstanding[1]==0,outstanding[0]==0};
  bit [1:0] end_drain=2'b11;
  c040_endpoint_pkg::launch_desc_t [63:0] views;
  task automatic clear_views;
    for(int i=0;i<$size(views);i++) views[i]='0;
  endtask
  bit [1:0][5:0] desc_count;
  bit [2:0][63:0] binding;
  word_t [1:0] frame_size,frame_gen;
  cu_tile_issue #(.INSTANCES(N)) dut(
    .clk,.rst_n,.exec_i(1'b1),.valid_i(valid),.ctx_i(ctx),.inst_i(inst),.rs_i('0),.frame_cpu_i('0),
    .current_i(2'b11),.entry_i(entry),.cancel_i(cancel),.engine_closed_i(engine_closed),.task_pairs_i(PAIRS),
    .end_drain_i(end_drain),
    .select_i(selecting),.operation_valid_i(1'b1),.select_pc_i(32'd16),.issue_seq_i(seqno),
`ifdef CN_CU_R5_EXEC
    .operation_i(operation[7:0]),.chain_valid_i(1'b1),
    .phase_ordinal_i(6'd0),.direct_drained_i('0),.open_o(),.active_chains_o(),.parent_chain_o(),
    .granted_phase_o(),.parent_route_o(),.parent_txn_o(),.incarnation_o(),
    .chain_i({{11{64'd0}},64'hffff,64'hffff,64'd32,64'd16,64'd16,64'd0,64'd0,64'd0}),
    .move_view_ok_i(1'b1),.move_offset_o(),.move_len_o(),
`else
    .operation_i(operation),
`endif
    .text_base_i('0),.redirect_i(redirect),.busy_i(busy),.accept_i(accept),.accept_ctx_i(accepted_ctx),
    .accept_tag_i(tag),.accept_step_i(step),.accept_pc_i(pc),.settle_i(settle),.settle_fire_i(fire),
    .settle_ctx_i(accepted_ctx),.settle_tag_i(tag),.settle_mt_i(mt),.settle_mtype_i(mtype),.settle_vtype_i(vtype),
    .settle_drain_i(drain),.route_o(route),.pending_o(armed),.idle_o(idle),.selected_row_o(),.selected_group_o(),
    .selected_bank_o(selected_bank),.selected_txn_o(selected_txn),.release_valid_o(release_valid),
    .selected_block_o(selected_block),.phase_id_o(),.mapping_o(),.consumed_o(),.input_offer_o(),
    .input_allow_i(1'b1),.operands_closed_i(operands_closed),
    .release_txn_o(release_txn),
    .reject_o(reject),.select_fire_o(select_fire),.owner_i(owners),.issue_gen_i(issue_gen),.program_epoch_i(epoch),
    .frame_gen_i(frame_gen),.frame_size_i(frame_size),.action_valid_i(1'b1),.a(action),.bind_cap_i(binding),.chain_ordinal_i(ordinal),
    .input_mask_i('0),.output_mask_i('0),.descs_i(views),.desc_count_i(desc_count),.early_live_i('0),.early_known_i('0),
    .early_start_i('0),.early_len_i('0),.bridge_live_i('0),.bridge_write_i('0),.bridge_ctx_i('0),.bridge_addr_i('0),
    .bridge_len_i('0),.legacy_fire_i(1'b0),.legacy_pass_o(),.ready_o(ready),.fault_o(fault),.rsp_o(),
    .mfe_valid_o(mfe_valid),.mfe_ready_i(mfe_ready),.mfe_o(desc),.mfe_inflight_o(mfe_inflight),
    .term_valid_i(term_valid),.term_i(term),.term_ready_o(term_ready),.cancel_valid_o(cancel_valid),
    .cancel_txn_o(cancel_txn),.alloc_valid_o(alloc),.alloc_can_i(alloc_can),.alloc_reject_i(alloc_reject),
    .alloc_key_o(alloc_key),.alloc_kind_o(alloc_kind),.comp_valid_o(comp_valid),.comp_ready_i(stored),.comp_o(terminal),
    .wait_valid_o(can_wait),.wait_key_o(wait_key),.wait_ready_i(wait_ready),.wait_reject_i(wait_reject),
    .wait_park_i(wait_park),.wait_dok_i(dok),.wait_dfail_i(dfail),.armed_i(w6_armed),.wake_ok_i(wake_ok),
    .wake_fail_i(wake_fail),.outstanding_o(),.chain_active_o(),.any_protocol_error_o(protocol_error));

  // Corrupt only the delivered payload. The producer still holds its exact
  // key, and cannot treat a bus grant that updated diagnostics as storage.
  always_comb begin
    cancel_owner={owners[1].ctx,owners[0].ctx};
    for(int c=0;c<2;c++) if(stale_cancel[c]) cancel_owner[c].ctx_generation=64'(GEN);
    offered_terminal[0]=replay_valid ? replay : terminal;
    offered_terminal[1]=rival;
    case(corruption)
      1: offered_terminal[0].key.ctx.ctx_generation[63]=!terminal.key.ctx.ctx_generation[63];
      2: offered_terminal[0].key.ctx.tile_id[63]=!terminal.key.ctx.tile_id[63];
      3: offered_terminal[0].key.ctx.ctx_slot[63]=!terminal.key.ctx.ctx_slot[63];
      4: offered_terminal[0].key.local_event_id[63]=!terminal.key.local_event_id[63];
      5: offered_terminal[0].key.event_generation[63]=!terminal.key.event_generation[63];
      6: offered_terminal[0].key.scope=EV_SCOPE_TILE_SHARED;
      7: offered_terminal[0].producer_id[63]=!terminal.producer_id[63];
      8: offered_terminal[0].status=EV_PENDING;
      default: ;
    endcase
    if(bad_incarnation) offered_terminal[0].key.seq[63]=!terminal.key.seq[63];
  end
  event_table #(.CONTEXT_COUNT(2),.FRONTIER(6),.OPERANDS(1),.SOURCES(2),.COUNTER_BITS(16)) events(
    .clk_i(clk),.rst_ni(rst_n),.cu_alloc_can_o(alloc_can),.cu_cancel_i(cancel | stale_cancel),
    .cu_cancel_ctx_i(cancel_owner),.cu_comp_stored_o(stored),.cu_live_events_o(w6_live),
    .cu_comp_refused_o(refused),.cu_comp_collision_o(collision),
    .alloc_valid_i(alloc),.alloc_key_i(alloc_key),.alloc_kind_i(alloc_kind),.alloc_future_i(64'd1),
    .alloc_producer_i(64'h1_0000_0007),.alloc_ready_o(alloc_ready),.alloc_reject_o(alloc_reject),
    .comp_valid_i({rival_valid,replay_valid || (comp_valid && publish_ready)}),.comp_i(offered_terminal),.comp_ready_o(transport),
    .wait_valid_i(can_wait),.wait_all_i(1'b0),.wait_count_i(64'd1),.wait_ctx_i(owners[ctx].ctx),
    .wait_keys_i(wait_key),.wait_ready_o(wait_ready),.wait_reject_o(wait_reject),
    .direct_ok_o(dok),.direct_fail_o(dfail),.park_o(wait_park),.armed_o(w6_armed),
    .wake_ok_o(wake_ok),.wake_fail_o(wake_fail),.fault_valid_i(1'b0),.fault_ctx_i('0),
    .query_key_i(query_key),.query_o(queried),.counts_o(counts),.counts_seen_o(),.mark_events_i(1'b0),.mark_count_o(),
    .abandon_events_i(1'b0),.abandon_ready_o(),.live_events_o(live_count));

  vme_settle_tracker #(.COMPLETE_LANES(N),.RV_RETIRE_LANES(2)) tracker(
    .clk_i(clk),.rst_ni(rst_n),.e2_accept_valid_i(accept | extra_e2),.e2_accept_is_tile_i(accept | extra_e2),
    .e2_accept_ctx_i(accepted_ctx),.e2_accept_gen_i(accepted_gen),.e2_accept_tag_i(tag),
    .route_i(accepted_route),.drain_i(move),.completion_valid_i(commit),.completion_ctx_i(complete_ctx),
    .isolate_i(cancel & idle & end_drain),.isolate_gen_i(isolate_gen),
    .isolated_o(isolated),.isolated_tag_o(isolated_tag),
    .completion_gen_i(complete_gen),.completion_tag_i(returned),.rvv_valid_i(rv_done),.rvv_ctx_i(2'b10),
    .rvv_gen_i(rv_gen),.rvv_op_seq_i(rv_seq),.rvv_is_vtmv_i(rv_done),.reject_valid_i(reject),
    .reject_ctx_i(accepted_ctx),.reject_gen_i(accepted_gen),.reject_tag_i(tag),.ctx_reset_i(entry | tracker_reset),
    .settle_valid_o(),.settle_count_o(settled),.outstanding_o(outstanding),.stale_completion_o(stale),
    .overflow_o(overflow),.late_delta_o(late_delta),.fault_o(settle_fault));

`ifndef CN_CU_TERMINALS
  assign mfe_ready=1;
  assign term_valid=0;
  assign term='0;
`endif

  // Arbitration under pressure at the actual W3 return endpoint.
  bit [N-1:0] heads;
  bit [N-1:0][63:0] payload;
  bit sink_ready,flush;
  wire [N-1:0] pop;
  wire offered;
  wire [63:0] response;
  cn_cu_return_mux #(.T(logic [63:0]),.LANES(N)) mux(
    .clk,.rst_n,.clear(flush),.valid_i(heads),.data_i(payload),.pop_o(pop),
    .valid_o(offered),.data_o(response),.ready_i(sink_ready));
  bit [1:0] window_start,window_end;
  bit [FLAG_LANES-1:0] flags_valid,flags_ctx;
  bit [FLAG_LANES-1:0][15:0] flags_gen;
  bit [FLAG_LANES-1:0][4:0] flags_bits;
  wire [1:0] window_ok,window_open,window_valid;
  wire [1:0][15:0] window_gen;
  wire [1:0][4:0] observed_flags;
  wire flags_fault;
  vme_flags_window #(.VME_LANES(FLAG_LANES)) flags(
    .clk_i(clk),.rst_ni(rst_n),.rvv_delta_valid_i('0),.rvv_delta_ctx_i('0),
    .rvv_delta_gen_i('0),.rvv_delta_fflags_i('0),.rvv_delta_vxsat_i('0),
    .vme_delta_valid_i(flags_valid),.vme_delta_ctx_i(flags_ctx),.vme_delta_gen_i(flags_gen),
    .vme_delta_fflags_i(flags_bits),.task_begin_valid_i(window_start),.task_begin_ctx_gen_i(isolate_gen),
    .task_begin_program_id_i('0),.task_begin_program_version_i('0),.task_begin_program_epoch_i('0),
    .task_begin_slot_addr_i('0),.task_end_valid_i(window_end),.task_end_ok_i('1),
    .ctx_cancel_i(cancel),.ctx_reset_i(entry),.snap_valid_o(window_valid),.snap_ok_o(window_ok),.snap_vme_valid_o(),
    .snap_ctx_gen_o(window_gen),.snap_program_id_o(),.snap_program_version_o(),.snap_program_epoch_o(),
    .snap_slot_addr_o(),.snap_rvv_fflags_o(),.snap_rvv_vxsat_o(),.snap_vme_fflags_o(observed_flags),
    .window_open_o(window_open),.fault_o(flags_fault));

  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic ck(input logic ok,input string msg);
`ifdef CN_CU_QUAD
    if(ok !== 1'b1) $fatal(1,"T014_ASSERT %s seq=%0d",msg,seqno);
`elsif CN_CU_TERMINALS
    if(ok !== 1'b1) $fatal(1,"T010_ASSERT %s seq=%0d",msg,seqno);
`else
    if(ok !== 1'b1) $fatal(1,"T007_ASSERT %s seq=%0d",msg,seqno);
`endif
    checks++;
  endtask
  function automatic logic [31:0] imm(input logic [11:0] csr,input logic [4:0] idx);
    return {csr,idx,3'b101,5'd0,7'h73};
  endfunction
  task automatic begin_action(input bit c,phase,input int chain,input bit bank=0,input bit denied=0);
    ctx=c;valid=1;action='0;action[phase?2:3]=1;action[9]=phase ? 64'(PAIRS[c]) : 0;
    action[10]=phase ? 0 : 64'(chain%2);action[11]=64'(bank);
    action[12]=phase ? 0 : 64'(chain+1);ordinal=6'(chain);
    inst=imm(CU_CSR_ACTION_SUBMIT,action[12][4:0]);#1;
    if(denied) ck(ready && fault && !alloc,"occupied AM accepted C2");
    else begin
      ck(ready && !fault && alloc,"group admission");
      if(!phase) begin transactions[c][chain]=dut.tag;banks[c][chain]=bank;end
    end
    tick();
    valid=0;tick();tick();
  endtask
  task automatic arm(input bit c, input int slot,input logic [3:0] cls);
    ctx=c;valid=1;selecting=1;inst=imm(12'(`CN_SELECT_ADDRESS),5'(slot));
    operation='0;operation[0]=64'(slot);operation[1][0]=cls==VME_OP_TILE_SEED;
    operation[2][0]=cls==VME_OP_TILE_MAC;operation[3][0]=cls==VME_OP_TILE_DRAIN_MV;
    operation[4]=20;operation[5]=24;operation[6]=64'(cls==VME_OP_TILE_MAC ? CU_BF16_TK2_MTYPE : CU_FP32_MTYPE);
    operation[7]=64'(cls==VME_OP_TILE_MAC ? CU_BF16_TK2_VTYPE : CU_FP32_VTYPE);
    operation[8]=cls==VME_OP_TILE_MAC ? 64'(slot%2) : 0;seqno+=2;#1;
    ck(ready && !fault && select_fire,"select");tick();
    valid=0;selecting=0;#1;
  endtask
  task automatic parent(input bit c,input int slot,input logic [3:0] cls,input int row,input int p,
                        input bit hold_retirement=0);
    arm(c,slot,cls);
    repeat(3) begin
      ck(armed[c],"stall retained");ck(route[c]==(4'd1<<p),"mapped destination");
      ck(selected_bank[c]==banks[c][slot] && selected_txn[c]==transactions[c][slot],"AM transaction");
      ck(selected_block[c]==6'(slot),"operand block");
      tick();
    end
    step[1]=cls;tag[1]={3'd0,issue_gen,seqno+1'b1,8'd1,seqno[4:1],c};pc[1]=20;
    mtype[1]=operation[6][31:0];vtype[1]=operation[7][31:0];mt[1]=4;drain[1]=(4<<27)|row;
    accept=2;tick();accept=0;settle=2;fire=2;#1;
    ck(!armed[c] && route[c]==0,"one shot");ck(!protocol_error && reject==0,"matched settlement");
    tick();settle=0;fire=0;
    if(cls==VME_OP_TILE_DRAIN_MV && !hold_retirement) begin
      rv_seq[c]=seqno+1'b1;rv_done[c]=1;tick();rv_done=0;ck(!settle_fault,"row return");
    end else returned[p]=tag[1];
  endtask
  task automatic wait_stored(input int event_id,input bit c=0);
    ctx=c;valid=1;inst=imm(12'(CN_CSR_NEXUS_EVENT_WAIT),5'(event_id));#1;
    ck(can_wait && !fault && ready && wait_key.local_event_id==64'(event_id),"matching terminal");
    tick();valid=0;
  endtask
  task automatic end_slot(input int slot,input bit last,input bit hold=0);
    publish_ready=!hold;
    valid=1;ctx=0;inst=imm(CU_CSR_CHAIN_END,5'(slot));end_drain[0]=0;
    #1;ck(!ready && !fault,"older store");tick();end_drain[0]=1;
    #1;ck(ready && !fault,"end");tick();valid=0;
    // Unrelated postprocessing starts immediately and keeps the core busy
    // through W6. It cannot retroactively turn an accepted END into a stall.
    end_drain[0]=0;tick();
    if(hold) begin
      ck(!release_valid && !dut.phase_release[0],"END bypassed W6");
      begin_action(0,0,4,0,1);
      ck(!release_valid && !dut.phase_release[0],"lost blocked terminal");
      bad_incarnation=1;publish_ready=1;#1;
      ck(transport[0] && !release_valid && !stored,"transport without storage");tick();
      bad_incarnation=0;#1;
    end
    ck(release_valid && release_txn==transactions[0][slot],"W6 released wrong AM");
    if(!operands_closed[0]) ck(!dut.phase_release[0],"occupied group released");
    else ck(dut.phase_release[0]==last,"postprocessing held grant");
    tick();end_drain[0]=1;tick();
  endtask
`ifdef CN_CU_TERMINALS
  `include "tb_cu_terminals.svh"
`else
  // Exercise the actual issue -> ledger -> W6 path. A faulting helper
  // terminates its test program; no instruction after it rescues the owner.
  task automatic progress_start;
    rst_n=0;cancel=0;valid=0;publish_ready=1;tick();rst_n=1;
    begin_action(0,1,0);wait_stored(0);
    ck(dut.owned[0]==3 && !dut.active[1],"two-wide phase missing");
  endtask

  task automatic reject_wait(input bit before_end,input bit foreign=0);
    progress_start();
    if(before_end) begin_action(0,0,0);
    if(foreign) begin
      // A peer's pending event with the same local index is not a producer.
      begin_action(1,1,0);wait_stored(0,1);begin_action(1,0,0);
      ck(dut.owned[1]==4 && w6_live==2,"missing private peer event");
    end
    ctx=0;inst=imm(12'(CN_CSR_NEXUS_EVENT_WAIT),1);valid=1;#1;
    if(before_end)
      ck(ready && fault && !can_wait && !wait_park,"AT02A WAIT before END");
    else
      ck(ready && fault && !can_wait && !wait_park,"AT02A WAIT before submit");
    ck(!alloc && !mfe_valid && !stored && !release_valid,"illegal WAIT side effect");
    tick();valid=0;
    ck(w6_armed==0 && dut.pending_park==0 && !dut.u_ledger.wait_ref[1] && dut.owned[0]==3,
       "illegal WAIT blocked the owner");
    cancel=3;
    for(int j=0;j<12 && dut.outstanding_o!=0;j++) tick();
    ck(dut.active==0 && dut.outstanding_o==0 && w6_armed==0 && w6_live==0 && !protocol_error,
       "WAIT fault blocked cancellation");
    $display("AT02A_REJECT before_end=%b foreign=%b active=%b waiters=%b",before_end,foreign,dut.active,w6_armed);
  endtask

  task automatic parked_end(input bit abort_wait);
    event_key_t key;
    progress_start();
    for(int i=0;i<2;i++) begin
      begin_action(0,0,i);
      parent(0,i,VME_OP_TILE_SEED,0,i);commit=3'(1<<i);tick();commit=0;
      parent(0,i,VME_OP_TILE_MAC,0,i);commit=3'(1<<i);tick();commit=0;
      for(int r=0;r<16;r++) parent(0,i,VME_OP_TILE_DRAIN_MV,r,i);
    end
    end_slot(0,0);wait_stored(1);
    // The last END was accepted; W6 is the only remaining dependency.
    publish_ready=0;ctx=0;inst=imm(CU_CSR_CHAIN_END,1);valid=1;#1;
    ck(ready && !fault && dut.chain_end[0][1],"AT02A END not accepted");
    tick();valid=0;tick();
    key=terminal.key;query_key=key;
    valid=1;inst=imm(12'(CN_CSR_NEXUS_EVENT_WAIT),2);#1;
    ck(comp_valid && key.local_event_id==2 && ready && !fault && can_wait && wait_park && wait_key==key,
       "AT02A legal WAIT did not park");
    tick();valid=0;
    repeat(8) begin
      ck(comp_valid && terminal.key==key && !stored && !release_valid && dut.phase_release==0 &&
         w6_armed==1 && dut.pending_park==1 && queried.consumer_refs==1 && queried.status==EV_PENDING &&
         wake_ok==0 && wake_fail==0 && dut.owned[0]==3,"AT02A held WAIT");
      tick();
    end
    if(abort_wait) begin
      cancel=1;tick();
      ck(w6_armed==0 && dut.pending_park==0 && queried.consumer_refs==0 && wake_ok==0 && wake_fail==0 &&
         !dut.u_ledger.wait_ref[2] && dut.owned[0]==3,"AT02A parked cancel");
    end
    publish_ready=1;#1;
    ck(stored && release_valid && terminal.key==key && release_txn==transactions[0][1] &&
       terminal.status==(abort_wait ? EV_ERROR : EV_DONE) && dut.phase_release==1 &&
       wake_ok==(abort_wait ? 2'b00 : 2'b01) && wake_fail==0,"AT02A keyed WAIT release");
    tick();tick();
    ck(!comp_valid && !release_valid && w6_armed==0 && w6_live==0 && dut.pending_park==0 &&
       dut.outstanding_o==0 && dut.active==0 && wake_ok==0 && wake_fail==0 && !protocol_error,
       "AT02A WAIT not closed");
    $display("AT02A_PARK cancel=%b event=%0d seq=%0d live=%0d",abort_wait,key.local_event_id,key.seq,live_count);
  endtask

  initial begin
    owners='0;epoch='0;seqno=32'h8000_0100;
    clear_views();frame_gen='0;frame_size='0;isolate_gen={2{GEN}};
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
    busy=4;#1;ck(idle==1,"unrelated busy");end_slot(1,0);ck(dut.active==3,"partial release");
    end_slot(0,1);ck(dut.active==2 && dut.owned[1]==4,"owner release");
    // No architectural success will be returned for these two accepted
    // parents. A stale fence or an undrained response must not erase them.
    parent(1,0,VME_OP_TILE_MAC,0,2);
    parent(1,0,VME_OP_TILE_DRAIN_MV,0,2,1);
    isolate_gen={2{GEN}};cancel=2;repeat(4) tick();
    ck(dut.active==2 && outstanding[1]==2 && isolated==0,"busy cancel");
    busy=0;isolate_gen[1]^=16'h8000;tick();
    ck(outstanding[1]==2 && isolated==0,"foreign isolation");
    isolate_gen[1]=GEN;tick();
    ck(isolated==2 && isolated_tag[1][44:13]==seqno-1 && outstanding[1]==1,"MAC isolation");
    tick();
    ck(isolated==2 && isolated_tag[1]==tag[1] && outstanding[1]==0,"drain isolation");
    repeat(6) tick();
    ck(dut.active==0,"cancel drained");

    // Two grants, both banks on each. Rotate only slot 0 while slot 1 is
    // still computing. Reusing architectural mt4 must not alias a live bank.
    rst_n=0;cancel=0;tick();rst_n=1;
    begin_action(0,1,0);wait_stored(0);
    for(int j=0;j<4;j++) begin_action(0,0,j,j>=2);
    begin_action(0,0,4,0,1);
    for(int j=0;j<5;j++) begin
      if(j==4) begin
        begin_action(0,0,j);
        ck(transactions[0][0]!=transactions[0][4],"recycled AM transaction");
      end
      parent(0,j,VME_OP_TILE_SEED,0,j%2);commit=3'(1<<(j%2));tick();commit=0;
      parent(0,j,VME_OP_TILE_MAC,0,j%2);commit=3'(1<<(j%2));tick();commit=0;
      ck(!settle_fault && outstanding==0,"bank settlement");
      if(j==3) begin
        for(int row=0;row<16;row++) parent(0,0,VME_OP_TILE_DRAIN_MV,row,0);
        end_slot(0,0,1);
        begin_action(0,0,4,0,1);
        wait_stored(1);
      end
    end
    for(int j=1;j<5;j++) begin
      for(int row=0;row<16;row++) parent(0,j,VME_OP_TILE_DRAIN_MV,row,j%2);
      if(j==4) operands_closed[0]=0;
      end_slot(j,j==4);wait_stored(j+1);
    end
    ck(dut.active==1 && !release_valid,"terminal replayed with outstanding operands");
    operands_closed[0]=1;#1;ck(dut.phase_release==1,"phase did not release after last consumer");
    tick();
    ck(!protocol_error && !release_valid && dut.active==0 && dut.outstanding_o==0,"bank closure");
    reject_wait(0);reject_wait(0,1);reject_wait(1);
    parked_end(0);parked_end(1);
    $display("T007_PASS tb_cu_inst checks=%0d",checks);$finish;
  end
`endif
endmodule
