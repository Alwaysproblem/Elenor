// Included by tb_cu_inst under CN_CU_TERMINALS. The same issue, routing,
// settlement and WAIT drivers exercise the production W3/W6 interfaces.
// A cancelled wire read must never produce a local write. T014 also
// drives a successful read of the same binding after Context reuse.
  import c032_mfe_pkg::*;
  bit bind_valid,mem_rsp_valid,ack_ready,rel_valid;
  wire bind_ready,mem_req_valid,mem_rsp_ready,local_rsp_ready,ack_valid,lreq_valid,poisoned,mfe_error;
  wire [3:0] bind_live;
  wire [2:0] transfers;
  wire [63:0] sent,responses,acks,absorbed,stale_responses,local_sent,local_rsps,move_terminals;
  wire mfe_local_req_t local_req;
  mfe_local_rsp_t local_rsp;
  bit local_rsp_valid,write_due;
  wire mfe_mem_req_t mem_req;
  wire mfe_term_ack_t ack;
  mfe_binding_t bind_row;
  mfe_binding_owner_t rel_owner;
  mfe_mem_rsp_t mem_rsp;
  logic [31:0] move_txn;
  mfe_top mover(
    .clk,.rst_n,.desc_valid_i(mfe_valid),.desc_ready_o(mfe_ready),.desc_i(desc),
    .bind_valid_i(bind_valid),.bind_ready_o(bind_ready),.bind_i(bind_row),
    .rel_valid_i(rel_valid),.rel_i(rel_owner),.bind_live_o(bind_live),.bind_conflict_o(),
    .bind_released_o(),.bind_release_refused_o(),.cancel_valid_i(cancel_valid),.cancel_txn_i(cancel_txn),
    .isolation_failed_i(1'b0),.quiescent_reset_i(1'b0),.poisoned_o(poisoned),
    .term_valid_o(term_valid),.term_ready_i(term_ready),.term_o(term),
    .mem_req_valid_o(mem_req_valid),.mem_req_ready_i(1'b1),.mem_req_o(mem_req),
    .mem_rsp_valid_i(mem_rsp_valid),.mem_rsp_ready_o(mem_rsp_ready),.mem_rsp_i(mem_rsp),
    .term_ack_valid_o(ack_valid),.term_ack_ready_i(ack_ready),.term_ack_o(ack),
    .local_req_valid_o(lreq_valid),.local_req_ready_i(1'b1),.local_req_o(local_req),
    .local_rsp_valid_i(local_rsp_valid),.local_rsp_ready_o(local_rsp_ready),.local_rsp_i(local_rsp),.outstanding_o(transfers),
    .sent_o(sent),.rsps_o(responses),.acks_o(acks),.absorbed_o(absorbed),.stale_rsp_o(stale_responses),
    .local_sent_o(local_sent),.local_rsps_o(local_rsps),.local_stale_o(),.local_fault_o(),.local_retracted_o(),
    .tracker_terminals_o(move_terminals),.tracker_stale_cancel_o(),.tracker_refused_o(),
    .err_code_o(),.invariant_error_o(mfe_error));

  // The endpoint/launch companion drives the old Task completion. There is
  // no scalar STOP retirement, LSU/vector request or endpoint here.
  wire [1:0] late_closed,drained,finish_ok,reuse_ok;
  for(genvar c=0;c<2;c++) begin : g_gate
    cu_owner_gate gate(.mfe_busy_i(mfe_inflight[c]),.lsu_busy_i(1'b0),.vec_busy_i(1'b0),
      .engine_busy_i(!engine_closed[c]),.operand_busy_i(!operands_closed[c]),
      .ledger_busy_i(dut.outstanding_o[c]),.w6_busy_i(w6_live[c]),.endpoint_busy_i(1'b0),
      .backend_busy_i(!end_drain[c]),.cancel_i(cancel[c]),.stop_i(1'b0),.visible_i(1'b0),
      .late_closed_o(late_closed[c]),.drained_o(drained[c]),.finish_o(finish_ok[c]),.reuse_o(reuse_ok[c]));
  end

  // Drive the fault latch from the helper's actual rejected instruction.
  // Cancellation is the Group input, not a substitute for the rejection.
  c034_reset_pkg::fault_t decoded;
  wire c034_reset_pkg::fault_t first;
  bit report_ready;
  wire first_valid,report_valid;
  bit report_owed;
  c034_reset_pkg::fault_t saved_fault;
  always_comb begin
    decoded='0;
    decoded.owner=owners[ctx];decoded.op_seq=64'(seqno);decoded.event_id=action[12];
    decoded.code=c034_reset_pkg::FC_INVALID_DESCRIPTOR;
  end
  first_fault_latch #(.SOURCES(1),.COUNTER_BITS(16)) faults(
    .clk_i(clk),.rst_ni(rst_n),.reset_active_i(1'b0),.reset_done_i(1'b0),
    .fault_valid_i(valid && ready && fault),.fault_i(decoded),.record_valid_o(first_valid),
    .record_o(first),.report_valid_o(report_valid),.report_ready_i(report_ready),
    .ack_valid_i(report_ready),.ack_tile_i('0),.priv_clear_i(1'b0),.clear_ready_o(),
    .suppressed_o(),.suppressed_seen_o());

  // Record the exact reservation and its physical transaction at admission,
  // independently of the producer's terminal selector or published bits.
  event_key_t reservation[2][6];
  bit [1:0][5:0] pending,chain;
  int cycles,issued_count,stored_count,releases,failed_chains,late_drops;
  int holds,hold_cycles;
  string scenario;
  localparam string CARD=N==4 ? "T014" : "T010";
  always @(posedge clk) begin : observe
    int c,e;
    cycles++;
    if(!rst_n) begin
      pending='0;chain='0;issued_count=0;stored_count=0;releases=0;failed_chains=0;late_drops=0;
      report_owed=0;
    end else begin
      if(report_owed) ck(first_valid && report_valid && first==saved_fault,"lost first fault");
      if(valid && ready && fault) begin
        ck(!report_owed,"unexpected second helper fault");
        report_owed=1;saved_fault=decoded;
      end
      if(report_valid && report_ready) report_owed=0;
      ck(!protocol_error && !poisoned && !mfe_error && lreq_valid==write_due,"unexpected protocol or local write");
      ck(!(|((wake_ok | wake_fail) & cancel)),"cancel woke waiter");
      ck(!release_valid || stored,"release-on-state-free");
      ck(!stored || (events.comp_apply && transport[0]),"release-on-transport-ack");
      if(alloc_ready) begin
        c=int'(alloc_key.ctx.ctx_slot);e=int'(alloc_key.local_event_id);
        ck(valid && ready && !fault && alloc && c==int'(ctx) && e<6,"reservation not issued");
        ck(!pending[c][e] && alloc_key.ctx==owners[c].ctx,"double or foreign allocation");
        reservation[c][e]=alloc_key;pending[c][e]=1;chain[c][e]=action[3][0];issued_count++;
      end
      if(stored) begin
        c=int'(terminal.key.ctx.ctx_slot);e=int'(terminal.key.local_event_id);
        ck(comp_valid && e<6 && offered_terminal[0]==terminal,"applied wrong offer");
        ck(pending[c][e] && terminal.key==reservation[c][e],"unreserved terminal");
        ck(terminal.status==(cancel[c] ? EV_ERROR : EV_DONE),"terminal status");
        ck(release_valid==chain[c][e],"release not paired with chain apply");
        if(release_valid) begin
          ck(e>0 && release_txn==transactions[c][e-1],"wrong chain release");
          releases++;
          if(terminal.status==EV_ERROR) failed_chains++;
        end
        pending[c][e]=0;stored_count++;
        $display("%s_STORE %s edge=%0d ctx=%0d task=%h gen=%0d event=%0d seq=%0d status=%0d release=%b txn=%0d phase=%b",CARD,
                 scenario,cycles,c,owners[c].task_key.task_id,terminal.key.ctx.ctx_generation,e,terminal.key.seq,
                 terminal.status,release_valid,release_txn,dut.phase_release[c]);
      end
      for(int k=0;k<2;k++) begin
        if(|dut.abort_chain[k]) begin
          ck(engine_closed[k] && outstanding[k]==0,"failterm-with-unsettled");
          ck(end_drain[k] && operands_closed[k],"failterm before backend drain");
          ck(!mfe_inflight[k],"scoped-gate-leak");
        end
        if(dut.phase_release[k]) ck((pending[k] & chain[k])==0 && !dut.grant[k],"premature phase handoff");
        if(cancel[k] && comp_valid && terminal.key.ctx==owners[k].ctx) begin
          ck(terminal.status==EV_ERROR,"cancel success offered");
          if(chain[k][terminal.key.local_event_id[2:0]])
            ck(engine_closed[k] && end_drain[k] && operands_closed[k] && late_closed[k],"cancel before closure");
        end
        late_drops+=int'(late_delta[k]);
        if(isolated[k] || late_delta[k]!=0 || stale[k])
          $display("%s_SETTLE %s edge=%0d ctx=%0d gen=%0d isolate=%b tag=%h late=%0d stale=%b live=%0d",CARD,
                   scenario,cycles-1,k,isolate_gen[k],isolated[k],isolated_tag[k],late_delta[k],stale[k],outstanding[k]);
      end
      if(refused || collision || (comp_valid && !publish_ready))
        $display("%s_SERVICE %s edge=%0d grant=%b collision=%b refused=%b apply=%b release=%b event=%0d",CARD,
                 scenario,cycles,transport,collision,refused,events.comp_apply,release_valid,events.comp_g.key.local_event_id);
      if(transfer_active())
        $display("%s_FLIGHT %s edge=%0d ctx_mask=%b outstanding=%0d sent=%0d ack=%0d end=%b cancel=%b",CARD,
                 scenario,cycles,mfe_inflight,transfers,sent,acks,dut.chain_end,cancel);
    end
  end
  function automatic logic transfer_active();
    return mem_req_valid || mem_rsp_valid || ack_valid || term_valid || (valid && inst[31:20]==CU_CSR_CHAIN_END && |mfe_inflight);
  endfunction

  task automatic cold(input string name);
    scenario=name;holds=0;rst_n=0;valid=0;ctx=0;selecting=0;cancel=0;busy=0;publish_ready=1;
    owners='0;epoch='0;clear_views();seqno=32'h8000_0100;rv_gen={2{GEN}};isolate_gen={2{GEN}};
    binding={64'd64,64'd1,64'd1};desc_count={2{6'd2}};frame_size={2{64'd128}};
    for(int c=0;c<2;c++) begin
      owners[c].ctx.ctx_slot=64'(c);owners[c].ctx.ctx_generation=64'(GEN);
      owners[c].task_key.task_id=64'h1_0000_0033+64'(c);frame_gen[c]=64'(c)+64'd9;
      for(int d=0;d<2;d++) views[c*32+d]='{bytes:64'd64,frame_offset:64'(d)*64'd64,binding_bytes:64'd64,
        binding_offset:0,binding_generation:64'd71,binding_id:64'(d)+64'd4,writable:d==1,readable:d==0,dir_in:d==0};
    end
    tick();rst_n=1;tick();
  endtask

  task automatic close_window(input int writes=0,echoes=0);
    // Service stays enabled; expiry cannot erase an outstanding action.
    for(int n=0;n<32 && drained!=3;n++) tick();
    tick();
    ck(!comp_valid && !release_valid && pending==0 && issued_count==stored_count,"action conservation");
    ck(w6_live==0 && live_count==0 && w6_armed==0 && dut.pending_park==0 && dut.outstanding_o==0,"live reference");
    ck(outstanding==0 && dut.active==0 && mfe_inflight==0 && drained==3 && reuse_ok==3 && finish_ok==cancel,"unclosed owner");
    ck(transfers==0 && !term_valid && sent+64'(echoes)==responses && stale_responses==64'(echoes) &&
       sent==acks && sent==absorbed+64'(writes) && sent==move_terminals &&
       local_sent==64'(writes) && local_rsps==local_sent,"wire conservation");
    if(|bind_live) begin rel_valid=1;tick();rel_valid=0;ck(bind_live==0,"retire binding");end
    if(report_owed) begin
      ck(report_valid && first.owner==owners[0] && first.event_id==5,"lost first fault");
      report_ready=1;tick();report_ready=0;ck(!report_valid && !first_valid,"fault ack");
    end
  endtask

  task automatic until_offer;
    #1;for(int n=0;n<16 && !comp_valid;n++) tick();
    ck(comp_valid,"missing finite service offer");
  endtask
  task automatic rejected_move;
    ctx=0;action='0;action[0]=1;action[8]=32;action[12]=5;valid=1;inst=imm(CU_CSR_ACTION_SUBMIT,5);
    issue_gen_xor=1;#1;ck(ready && fault && !alloc && !mfe_valid,"stale MOVE issued");
    tick();valid=0;issue_gen_xor=0;
    ck(first_valid && report_valid && first.owner==owners[0] && first.event_id==5,"missing decoded fault");
  endtask
  task automatic start_read(input bit c);
    logic [31:0] generation;
    logic [63:0] sent0,rsps0,acks0;
    generation=owners[c].ctx.ctx_generation[31:0];sent0=sent;rsps0=responses;acks0=acks;
    ctx=c;bind_row='{id:4,generation:71,size:33'd64,ctx_slot:32'(c),ctx_generation:generation,
                     arena_generation:frame_gen[c][31:0],readable:1,writable:0};
    rel_owner='{ctx_slot:32'(c),ctx_generation:generation,arena_generation:frame_gen[c][31:0]};
    bind_valid=1;#1;ck(bind_ready,"binding install");tick();bind_valid=0;
    action='0;action[0]=1;action[8]=32;action[12]=5;valid=1;inst=imm(CU_CSR_ACTION_SUBMIT,5);#1;
    ck(ready && !fault && alloc_ready && mfe_valid && mfe_ready && desc.ctx_slot==32'(c),"MOVE not accepted");
    move_txn=desc.txn_id;tick();valid=0;
    for(int n=0;n<12 && !mem_req_valid;n++) tick();
    ck(mem_req_valid && mem_req.ctx_slot==32'(c) && mem_req.ctx_generation==generation &&
       mem_req.arena_generation==frame_gen[c][31:0] && mem_req.length==32 && !mem_req.write,"no wire read");
    mem_rsp='0;mem_rsp.txn_id=mem_req.txn_id;mem_rsp.binding_generation=mem_req.binding_generation;
    mem_rsp.data='1;tick();
    ck(sent==sent0+1 && responses==rsps0 && acks==acks0 && transfers==1 &&
       mfe_inflight==(2'd1<<c) && !late_closed[c],"no FLIGHT");
  endtask
  task automatic finish_read(input bit c);
    ck(cancel[c] && mfe_inflight[c] && !late_closed[c] && mem_rsp_ready,"cancel lost read");
    mem_rsp_valid=1;tick();mem_rsp_valid=0;
    repeat(2) begin
      ck(ack_valid && ack.txn_id==mem_rsp.txn_id && ack.final_state==MFE_ISOLATED && !term_valid &&
         mfe_inflight[c] && !finish_ok[c] && !reuse_ok[c],"terminal before wire ACK");tick();
    end
    ack_ready=1;tick();ack_ready=0;
    for(int n=0;n<12 && !term_valid;n++) tick();
    ck(term_valid && term_ready && term.txn_id==move_txn && term.final_state==MFE_ISOLATED && mfe_inflight[c],"MOVE isolation");
    tick();ck(!mfe_inflight[c] && late_closed[c] && w6_live[c] && !drained[c],"lost pending terminal");
  endtask
  task automatic issue_end(input bit c,input int s);
    ctx=c;valid=1;inst=imm(CU_CSR_CHAIN_END,5'(s));#1;
    if(!c && mfe_inflight==2) ck(ready && !fault,"global-mfe-gate");
    ck(ready && !fault && dut.chain_end[c][s],"END not accepted");tick();valid=0;until_offer();
    ck(terminal.key==reservation[c][s+1] && terminal.status==EV_DONE,"END identity");
  endtask

`ifdef CN_CU_QUAD
  `include "tb_cu_quad.svh"
`else
  task automatic seed_mac(input bit c,input int slot,p,input bit defer_mac=0);
    parent(c,slot,VME_OP_TILE_SEED,0,p);commit=3'd1<<p;tick();commit=0;
    ck(!settle_fault && settled[c]==1,"seed settlement");
    parent(c,slot,VME_OP_TILE_MAC,0,p);
    if(!defer_mac) begin
      commit=3'd1<<p;tick();commit=0;ck(!settle_fault && settled[c]==1,"MAC settlement");
    end
  endtask
  task automatic drain_pair;
    begin_action(0,1,0);wait_stored(0);
    for(int s=0;s<2;s++) begin
      begin_action(0,0,s);seed_mac(0,s,s);
      for(int r=0;r<16;r++) parent(0,s,VME_OP_TILE_DRAIN_MV,r,s);
    end
  endtask

  task automatic failstop;
    c033_event_pkg::completion_t held;
    begin_action(0,1,0);begin_action(0,0,0);begin_action(0,0,1);
    begin_action(1,1,0);begin_action(1,0,0);
    ck(dut.owned[0]==3 && dut.owned[1]==4 && dut.active==3,"missing 2+1 grant");
    start_read(1);
    seed_mac(0,0,0);seed_mac(0,1,1);parent(1,0,VME_OP_TILE_SEED,0,2);
    parent(0,1,VME_OP_TILE_DRAIN_MV,0,1,1);busy=7;
    ck(outstanding[0]==1 && outstanding[1]==1 && mfe_inflight==2 && sent==1 && acks==0,"missing concurrent parents");
    rejected_move();cancel=3;
    repeat(hold_cycles) begin
      tick();ck(!comp_valid && !release_valid && outstanding[0]==1 && outstanding[1]==1 &&
                dut.phase_failed==3 && dut.active==3 && finish_ok==0,"failterm-with-unsettled");
    end
    // The peer's accepted return and reliable failure remain serviceable.
    finish_read(1);
    commit=4;tick();commit=0;busy[2]=0;
    ck(settled[1]==1 && outstanding[0]==1 && !settle_fault,"peer return");
    until_offer();ck(stored && release_valid && terminal.key==reservation[1][1] && dut.phase_release==2,"peer blocked");
    tick();ck(dut.active==1 && failed_chains==1,"peer did not close");
    end_drain[0]=0;rv_seq[0]=tag[1][44:13];rv_done=1;tick();rv_done=0;busy=0;
    ck(settled[0]==1 && !isolated[0] && !settle_fault,"D completion");
    repeat(2) begin tick();ck(!comp_valid && !release_valid,"late backend");end
    operands_closed[0]=0;end_drain[0]=1;
    repeat(2) begin tick();ck(!comp_valid && !release_valid,"unfinished operand");end
    publish_ready=0;operands_closed[0]=1;until_offer();held=terminal;
    ck(held.status==EV_ERROR && held.key.ctx==owners[0].ctx,"wrong failure");query_key=held.key;
    repeat(hold_cycles) begin
      tick();holds++;
      ck(comp_valid && terminal==held && !stored && !release_valid && !dut.phase_release[0] &&
         queried.live && queried.status==EV_PENDING && dut.owned[0]==3,"release-on-state-free");
    end
    // The bus grants every malformed notification. Check the actual sticky
    // state and classification independently of the CU's release pin.
    publish_ready=1;
    for(int n=1;n<=9;n++) begin
      corruption=4'(n);bad_incarnation=n==9;#1;
      ck(transport==1 && !events.comp_apply && refused,"key-mismatch-applied");
      ck(!stored && !release_valid && !dut.phase_release[0],"release-on-transport-ack");
      tick();ck(queried.live && queried.status==EV_PENDING && terminal==held,"refusal changed slot");
      if(n==1) ck(counts[0].wrong_context==1,"wrong generation not counted");
    end
    ck(counts[0].wrong_sequence==1 && counts[0].wrong_scope==1 && counts[0].wrong_event_generation==1 &&
       counts[0].unknown_event_notify==1 && counts[0].protocol_error==1,"rejection counters");
    corruption=0;bad_incarnation=0;#1;
    ck(stored && release_valid && !dut.phase_release[0] && terminal==held,"lost first failure");tick();
    ck(dut.active==1 && dut.owned[0]==3,"partial phase handoff");
    until_offer();ck(stored && release_valid && dut.phase_release==1 && terminal.key!=held.key,"last failure");
    tick();close_window();ck(releases==3,"failed chain count");
  endtask

  task automatic scoped;
    drain_pair();start_read(1);
    // Source 1 first, then source 0 first: a conflicting same-key ERROR
    // cannot forge a CU receipt, even with the exact producer field copied.
    publish_ready=0;issue_end(0,0);query_key=terminal.key;rival=terminal;rival.status=EV_ERROR;
    rival.error_code=64'(ERR_PROTOCOL);rival_valid=1;publish_ready=1;#1;
    ck(collision && transport==2 && !events.comp_apply && !stored && !release_valid,"foreign CU source");tick();
    ck(queried.status==EV_PENDING && collision && transport==1 && stored && release_valid && !dut.phase_release[0],
       "same-key arbitration");tick();
    ck(transport==2 && !events.comp_apply && !stored && !release_valid && queried.status==EV_DONE,"contender retry");
    tick();rival_valid=0;replay=rival;replay_valid=1;#1;
    ck(transport==1 && !events.comp_apply && refused && !stored && !release_valid,"double-terminal");
    tick();replay_valid=0;ck(queried.live && queried.status==EV_DONE && counts[0].duplicate_signal!=0,"sticky overwritten");
    wait_stored(1);issue_end(0,1);
    ck(stored && release_valid && dut.phase_release==1 && mfe_inflight==2 && sent==1 && responses==0,"global-mfe-gate");
    tick();wait_stored(2);ck(drained==1 && reuse_ok==1 && late_closed==1,"unrelated owner blocked");
    // The *same* accepted wire request is now local to the tested END.
    begin_action(1,1,0);wait_stored(0,1);begin_action(1,0,0);seed_mac(1,0,0);
    for(int r=0;r<16;r++) parent(1,0,VME_OP_TILE_DRAIN_MV,r,0);
    ctx=1;valid=1;inst=imm(CU_CSR_CHAIN_END,0);
    repeat(hold_cycles) begin
      #1;ck(mfe_inflight==2 && transfers==1 && engine_closed==3 && !fault && !ready && !release_valid,"scoped-gate-leak");
      tick();holds++;
    end
    cancel=2;tick();valid=0;tick();ck(!release_valid && !comp_valid && dut.active==2,"scoped-gate-leak");
    finish_read(1);close_window();ck(releases==3,"scope chain count");
  endtask

  task automatic barrier;
    event_key_t held_key;
    drain_pair();end_slot(0,0);query_key=reservation[0][1];
    publish_ready=0;issue_end(0,1);held_key=terminal.key;
    ck(queried.live && queried.status==EV_DONE && releases==1,"missing prior success");
    // Queue a different owner's PHASE behind the unacknowledged END.
    begin_action(1,1,0);ck(terminal.key==held_key && !release_valid,"lost held success");
    rejected_move();end_drain[0]=0;cancel=1;publish_ready=1;#1;
    ck(!release_valid && (!comp_valid || terminal.key.ctx==owners[1].ctx),"late success on cancel");
    query_key=reservation[1][0];
    repeat(hold_cycles) begin
      tick();holds++;ck(!release_valid && dut.owned[0]==3 && !drained[0],"cancel bypassed backend");
    end
    ck(queried.live && queried.status==EV_DONE && releases==1,"blocked independent publisher");
    publish_ready=0;end_drain[0]=1;until_offer();
    ck(terminal.key==held_key && terminal.status==EV_ERROR,"held success not revoked");
    tick();ck(comp_valid && terminal.key==held_key && !release_valid,"failure not retained");
    publish_ready=1;tick();cancel=3;close_window();ck(releases==2,"replayed old success");
  endtask

  task automatic reuse_generation;
    logic [63:0] old_mac,old_d,new_mac;
    logic [31:0] first_seq;
    // A never-accepted current-generation completion is not a late echo.
    rv_done=2;rv_seq[1]=32'hdeaf_beef;tick();rv_done=0;
    ck(settle_fault && stale==2 && settled==0 && late_delta==0,"settle-without-accept-dropped");
    begin_action(1,1,0);wait_stored(0,1);begin_action(1,0,0);first_seq=seqno;
    seed_mac(1,0,0,1);old_mac=returned[0];parent(1,0,VME_OP_TILE_DRAIN_MV,0,0,1);old_d=tag[1];
    tracker_reset=2;tick();tracker_reset=0;
    ck(settle_fault && !stale[1] && outstanding[1]==2 && !isolated[1],"reset erased live tags");
    start_read(1);ctx=1;valid=1;inst=imm(12'(CN_CSR_NEXUS_EVENT_WAIT),5);#1;
    ck(ready && !fault && wait_park && can_wait,"WAIT must park");query_key=wait_key;tick();valid=0;
    ck(w6_armed==2 && queried.consumer_refs==1 && dut.pending_park[1],"park did not pin");
    busy=1;cancel=2;
    repeat(hold_cycles) begin
      tick();holds++;
      ck(w6_armed==0 && !dut.pending_park[1] && queried.consumer_refs==0 &&
         !dut.u_ledger.wait_ref[int'(query_key.ctx.ctx_slot)*dut.EVENTS+int'(query_key.local_event_id)] &&
         queried.live && outstanding[1]==2 && !finish_ok[1] && !reuse_ok[1],"cancelled WAIT reference");
    end
    busy=0;tick();ck(isolated==2 && isolated_tag[1]==old_mac && outstanding[1]==1,"MAC isolation");
    tick();ck(isolated==2 && isolated_tag[1]==old_d && outstanding[1]==0,"D isolation");
    rv_seq[1]=old_d[44:13];rv_done=2;tick();rv_done=0;
    ck(late_delta[1]==1 && !settle_fault && settled==0 && !reuse_ok[1],"isolated echo not absorbed");
    finish_read(1);close_window();ck(releases==1 && finish_ok[1] && reuse_ok[1],"old closure");

    // No cold reset. The fresh owner reuses the exact slot, route, PC and
    // op_seq; the generation must distinguish an authenticated old echo.
    cancel=0;entry=2;owners[1].ctx.ctx_generation++;owners[1].task_key.task_id+=64'd11;frame_gen[1]++;
    isolate_gen[1]=GEN+1'b1;rv_gen[1]=isolate_gen[1];tick();entry=0;seqno=first_seq;
    begin_action(1,1,0);begin_action(1,0,0);seed_mac(1,0,0,1);new_mac=returned[0];
    parent(1,0,VME_OP_TILE_DRAIN_MV,0,0,1);
    ck(tag[1][44:0]==old_d[44:0] && new_mac[44:0]==old_mac[44:0] && outstanding[1]==2,"missing same-seq overlap");
    returned[0]=old_mac;commit=1;rv_gen[1]=GEN;rv_done=2;tick();commit=0;rv_done=0;
    ck(late_delta[1]==2 && !settle_fault && !stale[1] && settled==0 && outstanding[1]==2,"late-oldgen-settle");
    returned[1]=old_mac;commit=2;tick();commit=0;
    ck(settle_fault && stale==2 && late_delta==0 && outstanding[1]==2,"wrong lane authenticated");
    rv_seq[1]^=32'h8000_0000;rv_done=2;tick();
    ck(settle_fault && stale==2 && late_delta==0 && outstanding[1]==2,"unknown old tag authenticated");
    rv_seq[1]=old_d[44:13];rv_gen[1]=GEN+16'd2;tick();
    ck(settle_fault && stale==2 && late_delta==0 && outstanding[1]==2,"future generation accepted");
    rv_gen[1]=isolate_gen[1];returned[0]=new_mac;commit=1;tick();commit=0;
    ck(!settle_fault && settled[1]==2 && outstanding[1]==0,"fresh returns lost");
    tick();rv_done=0;ck(settle_fault && stale==2 && late_delta==0 && settled==0,"duplicate misidentified as late");
    for(int r=1;r<16;r++) parent(1,0,VME_OP_TILE_DRAIN_MV,r,0);
    publish_ready=0;issue_end(1,0);query_key=terminal.key;
    valid=1;inst=imm(12'(CN_CSR_NEXUS_EVENT_WAIT),1);#1;ck(ready && !fault && wait_park,"new WAIT");tick();valid=0;
    stale_cancel=2;tick();stale_cancel=0;
    ck(queried.live && queried.consumer_refs==1 && w6_armed==2,"old cancel voided new waiter");
    publish_ready=1;#1;ck(wake_ok==2 && wake_fail==0 && stored && release_valid,"new terminal misrouted");
    tick();wait_stored(0,1);close_window();ck(releases==2,"new phase did not close");
  endtask

  task automatic capacity;
    cold("capacity");
    // Reach the exact physical W6 frontier with PHASE, four distinct banks
    // and one live MOVE. Another legal direction/range must not issue.
    begin_action(0,1,0);for(int s=0;s<4;s++) begin_action(0,0,s,s>=2);
    start_read(0);ck(live_count==6,"frontier not full");
    valid=1;action='0;action[1]=1;action[5]=1;action[7]=64;action[8]=32;action[12]=6;
    inst=imm(CU_CSR_ACTION_SUBMIT,6);#1;
    ck(alloc && !alloc_can && !alloc_reject && !ready && !fault && !mfe_valid,"full frontier accepted MOVE");
    tick();valid=0;cancel=1;tick();tick();ck(counts[0].capacity_reject==1 && sent==1,"full admission counted twice");
    finish_read(0);close_window();ck(failed_chains==4,"frontier lost terminal");
    // The tracker observes E2 accepts, not speculative ready. Present one
    // impossible extra E2 beat and prove all original identities survive.
    cancel=0;step[0]=VME_OP_TILE_DRAIN_MV;extra_e2=1;
    for(int i=0;i<=16;i++) begin
      tag[0]={3'd0,GEN,32'(i+1),13'd0};tick();
      if(i<16) ck(!settle_fault && !overflow[0] && outstanding[0]==5'(i+1),"short tracker capacity");
      else ck(settle_fault && overflow[0] && outstanding[0]==16,"missing tracker overflow");
    end
    extra_e2=0;rv_done=1;
    for(int i=16;i>0;i--) begin
      rv_seq[0]=32'(i);tick();ck(!settle_fault && settled[0]==1 && outstanding[0]==5'(i-1),"overflow evicted live tag");
    end
    rv_done=0;tick();ck(drained==3 && outstanding==0,"nonempty tracker");
    $display("T010_CAPACITY stalls=%0d overflow=%b released=%0d live=%0d",counts[0].capacity_reject,overflow[0],releases,live_count);
  endtask

  initial begin
    string path;
    int fd,expected_fail,expected_late;
    ck($value$plusargs("VECTORS=%s",path),"missing vectors");fd=$fopen(path,"r");ck(fd!=0,"open vectors");
    for(int i=0;i<4;i++) begin
      ck($fscanf(fd,"%h %h %h",hold_cycles,expected_fail,expected_late)==3,"invalid vector");
      ck(hold_cycles>0 && hold_cycles<=64,"invalid hold");
      case(i)
        0: begin cold("U4-a");failstop();end
        1: begin cold("U4-b");scoped();end
        2: begin cold("U4-c");barrier();end
        3: begin cold("U4-d");reuse_generation();end
        default: $fatal(1,"unexpected scenario index");
      endcase
      ck(holds==hold_cycles && failed_chains==expected_fail && late_drops==expected_late,"scenario counters");
      $display("T010_CASE %s hold=%0d failed_chains=%0d late_drops=%0d accepted=%0d stored=%0d releases=%0d live=%0d",
               scenario,holds,failed_chains,late_drops,issued_count,stored_count,releases,live_count);
    end
    $fclose(fd);capacity();$display("T010_PASS tb_cu_terminals checks=%0d",checks);$finish;
  end
`endif
