// Two generations, no cold reset between them. The physical interfaces
// under test are E2/VMERT/VTMV, AM binding/release, MFE and W6 storage.
// The native runs, not this boundary test, check MT arithmetic and final Y.
  int lane[2][2];
  bit [3:0][63:0] mac;
  bit [1:0][63:0] row0;

  task automatic quad_open;
    window_start=3;tick();window_start=0;
    for(int c=1;c>=0;c--) begin
      begin_action(1'(c),1,0);wait_stored(0,1'(c));
      for(int s=0;s<2;s++) begin
        begin_action(1'(c),0,s);
        ck($onehot(dut.routes[c][s]) && dut.routes[c][s]==dut.mapping[c][s],"unbound slot");
        lane[c][s]=$clog2(dut.routes[c][s]);
      end
    end
    ck(dut.active==3 && (dut.owned[0] | dut.owned[1])==4'hf &&
       !(|(dut.owned[0] & dut.owned[1])) && window_open==3,"not two complete pairs");
    $display("T014_GRANTS edge=%0d gen=%0d ctx0=%b ctx1=%b",cycles,isolate_gen[0],dut.owned[0],dut.owned[1]);
    for(int c=0;c<2;c++) for(int s=0;s<2;s++) parent(1'(c),s,VME_OP_TILE_SEED,0,lane[c][s]);
    ck(outstanding=={2{5'd2}},"missing accepted seed");
    commit='1;tick();commit=0;
    ck(!settle_fault && settled=={2{3'd2}} && outstanding==0,"four-way-return");
    for(int c=0;c<2;c++) for(int s=0;s<2;s++) parent(1'(c),s,VME_OP_TILE_MAC,0,lane[c][s]);
    mac=returned;
    for(int c=0;c<2;c++) begin
      parent(1'(c),1,VME_OP_TILE_DRAIN_MV,0,lane[c][1],1);row0[c]=tag[1];
    end
    start_read(mac[3][0]);
    ck(outstanding=={2{5'd3}} && w6_live==3 && live_count==5,"incomplete interruption prefix");
  endtask

  task automatic quad_interrupt;
    busy='1;cancel=3;
    repeat(5) begin
      tick();ck(!comp_valid && !release_valid && !isolated[0] && !isolated[1] &&
                outstanding=={2{5'd3}} && reuse_ok==0 && dut.active==3,"interrupt lost accepted parent");
    end
    finish_read(mac[3][0]);until_offer();
    ck(stored && !release_valid && terminal.key==reservation[mac[3][0]][5],"missing isolated MOVE");tick();
    publish_ready=0;busy=0;
    for(int i=0;i<3;i++) begin
      tick();ck(!settle_fault && isolated==3 && settled=={2{3'd1}} && outstanding=={2{5'(2-i)}},"isolation debt");
      for(int c=0;c<2;c++) begin
        if(i==2) ck(isolated_tag[c]==row0[c],"wrong isolated drain");
        else ck(isolated_tag[c]==mac[lane[c][i]],"wrong isolated MAC");
      end
    end
    until_offer();replay=terminal;
    repeat(5) begin
      ck(comp_valid && terminal==replay && !stored && !release_valid && dut.phase_release==0 &&
         dut.active==3 && reuse_ok==0 && w6_live==3,"handoff before failure storage");tick();
    end
    publish_ready=1;close_window();
    ck(releases==4 && failed_chains==4 && stored_count==7 && !flags_fault &&
       window_open==0 && window_valid==0,"old generation did not close");
  endtask

  // Replay all six isolated parents at once. Each block's flags use its
  // source tag. The old MEM_RSP has the same binding as a live new read;
  // only its wire txn differs. The old terminal targets a reused event id.
  task automatic quad_echo(input logic [3:0][63:0] old_mac,input logic [1:0][63:0] old_row,
                           input mfe_mem_rsp_t old_rsp);
    mfe_mem_rsp_t fresh_rsp;
    fresh_rsp=mem_rsp;
    ck(old_rsp.txn_id!=fresh_rsp.txn_id && old_rsp.binding_generation==fresh_rsp.binding_generation,
       "wire identity not reused");
    for(int p=0;p<4;p++) begin
      ck(mac[p][44:0]==old_mac[p][44:0] && mac[p][60:45]==GEN+16'd1,"different MAC identity");
      $display("T014_REPLAY lane=%0d old=%h fresh=%h",p,old_mac[p],mac[p]);
    end
    // A real old tag on the wrong physical lane is still a protocol error.
    returned[0]=old_mac[3];commit=1;tick();commit=0;
    ck(settle_fault && stale==(2'd1<<old_mac[3][0]) && late_delta==0 && settled==0 &&
       outstanding=={2{5'd3}},"wrong lane accepted old tag");
    for(int c=0;c<2;c++) begin
      ck(row0[c][44:0]==old_row[c][44:0] && row0[c][60:45]==GEN+16'd1,"different drain identity");
      rv_gen[c]=old_row[c][60:45];rv_seq[c]=old_row[c][44:13];
    end
    for(int b=0;b<FLAG_LANES;b++) begin
      flags_gen[b]=old_mac[b/4][60:45];flags_ctx[b]=old_mac[b/4][0];flags_bits[b]=5'd20;
    end
    query_key=reservation[replay.key.ctx.ctx_slot[0]][replay.key.local_event_id[2:0]];
    returned=old_mac;commit='1;rv_done=3;flags_valid='1;
    mem_rsp=old_rsp;mem_rsp_valid=1;replay_valid=1;stale_cancel=3;#1;
    ck(mem_rsp_ready && transport==1 && refused && !stored && !release_valid && !events.comp_apply &&
       queried.live && queried.status==EV_PENDING,"stale terminal applied");tick();
    commit=0;rv_done=0;flags_valid=0;mem_rsp_valid=0;replay_valid=0;stale_cancel=0;
    ck(!settle_fault && stale==0 && late_delta=={2{5'd3}} && settled==0 && outstanding=={2{5'd3}},"old-tag-alias");
    ck(!flags_fault && window_open==3 && flags.vme_acc_q[0]==0 && flags.vme_acc_q[1]==0,"old-flag-alias");
    ck(stale_responses==1 && !lreq_valid && local_sent==0 && !ack_valid && acks==1 && transfers==1,"old-write-alias");
    ck(queried.live && queried.status==EV_PENDING && live_count==5 && w6_live==3 && releases==4 &&
       dut.active==3 && !release_valid && reuse_ok==0 && !comp_valid,"old credit leaked");
    for(int c=0;c<2;c++) for(int s=0;s<2;s++) begin
      ck(dut.started[c][s] && !dut.chain_closing[c][s] && !dut.chain_published[c][s] &&
         dut.chain_keys[c][s]==reservation[c][s+1] && dut.chain_tags[c][s]==transactions[c][s] &&
         dut.chain_banks[c][s]==banks[c][s] && dut.routes[c][s]==(4'd1<<lane[c][s]),"old AM alias");
    end
    mem_rsp=fresh_rsp;rv_gen=isolate_gen;
  endtask

  task automatic quad_returns;
    // The high block of instance 3 is the only fresh NV contributor.
    returned=mac;commit='1;flags_valid='1;
    for(int b=0;b<FLAG_LANES;b++) begin
      flags_gen[b]=mac[b/4][60:45];flags_ctx[b]=mac[b/4][0];
      flags_bits[b]=b==15 ? 5'd16 : 5'd4;
    end
    tick();commit=0;flags_valid=0;
    ck(!settle_fault && settled=={2{3'd2}} && outstanding=={2{5'd1}} && late_drops==6,"fresh MAC loss");
    // VMERT admission is not the shared writeback pop. Stall the fourth
    // FIFO head first, then contend with all three peers before resuming.
    payload=mac;busy='1;heads=4'b1000;tick();heads='1;
    repeat(5) begin #1;ck(offered && response==mac[3] && pop==0,"held high return");tick();end
    sink_ready=1;
    for(int j=3;j<7;j++) begin
      #1;ck(offered && response==mac[j%4] && pop==(4'd1<<(j%4)),"lost or aliased writeback");
      tick();heads[j%4]=0;busy[j%4]=0;
    end
    rv_done=3;tick();rv_done=0;
    ck(!offered && !settle_fault && settled=={2{3'd1}} && outstanding==0,"fresh drain loss");
  endtask

  task automatic finish_fresh_read(input bit c);
    ck(!cancel[c] && mfe_inflight[c] && !late_closed[c] && mem_rsp_ready,"survivor lost read");
    mem_rsp.data='0;mem_rsp.data[31:0]=32'h3141_5926;mem_rsp_valid=1;tick();mem_rsp_valid=0;
    ck(lreq_valid && local_req.write && local_req.txn_id==mem_rsp.txn_id && local_req.data==mem_rsp.data &&
       local_req.ctx_slot==32'(c) && local_req.ctx_generation==owners[c].ctx.ctx_generation[31:0] &&
       local_req.arena_generation==frame_gen[c][31:0] && local_req.local_offset==0 && local_req.length==32,
       "fresh Frame write");
    ck(local_rsp_ready,"local response refused");local_rsp='0;local_rsp.txn_id=local_req.txn_id;
    write_due=1;tick();write_due=0;
    local_rsp_valid=1;tick();local_rsp_valid=0;
    ck(ack_valid && ack.txn_id==mem_rsp.txn_id && ack.final_state==MFE_COMPLETED,"fresh wire ACK");
    ack_ready=1;tick();ack_ready=0;
    for(int n=0;n<12 && !term_valid;n++) tick();
    ck(term_valid && term_ready && term.txn_id==move_txn && term.final_state==MFE_COMPLETED,"fresh MOVE");
    tick();until_offer();ck(stored && !release_valid && terminal.key==reservation[c][5],"fresh MOVE storage");
    tick();wait_stored(5,c);
  endtask

  // Both Tasks advance without a cold reset; slot, route, PC and op_seq repeat.
  task automatic quad_reuse(input logic [31:0] first_seq);
    for(int c=0;c<2;c++) begin
      owners[c].ctx.ctx_generation++;owners[c].task_key.task_id+=64'd11;frame_gen[c]++;
      isolate_gen[c]=owners[c].ctx.ctx_generation[15:0];
    end
    entry=3;tick();entry=0;seqno=first_seq;rv_gen=isolate_gen;
  endtask

  // One owner is canceled between its first MAC row and its drain. The other
  // keeps all three parents outstanding while the victim isolates, then
  // returns, finishes and publishes flags. high=1 cancels the owner of
  // instance 3 and of the read in flight; high=0 leaves both with the survivor.
  task automatic quad_single(input bit high,input logic [31:0] first_seq,input int writes,echoes);
    bit v,p,hi;bit [3:0] vm,pm;int rel,bad,kept,sent0;
    quad_reuse(first_seq);rel=releases;bad=failed_chains;kept=stored_count;sent0=issued_count;quad_open();
    hi=mac[3][0];v=high==hi;p=!v;
    vm=(4'd1<<lane[v][0])|(4'd1<<lane[v][1]);pm=vm^4'hf;
    busy=vm;cancel=2'(1<<v);
    repeat(5) begin
      tick();
      ck(!comp_valid && !release_valid && !isolated[v] && outstanding[v]==3 && !reuse_ok[v] && !finish_ok[v] &&
         dut.owned[v]==vm,"victim cancel lost accepted parent");
      ck(!isolated[p] && !stale[p] && late_delta[p]==0 && outstanding[p]==3 && dut.owned[p]==pm,"cancel reached peer");
    end
    if(high) begin
      finish_read(v);until_offer();
      ck(stored && !release_valid && terminal.key==reservation[v][5],"missing isolated MOVE");tick();
    end else finish_fresh_read(p);
    publish_ready=0;busy=0;
    for(int i=0;i<3;i++) begin
      tick();ck(!isolated[p] && !stale[p] && late_delta[p]==0 && settled[p]==0 && outstanding[p]==3,"cancel isolated peer");
      ck(!settle_fault && isolated==2'(1<<v) && settled[v]==3'd1 && outstanding[v]==5'(2-i),"isolation debt");
      if(i==2) ck(isolated_tag[v]==row0[v],"wrong isolated drain");
      else ck(isolated_tag[v]==mac[lane[v][i]],"wrong isolated MAC");
    end
    until_offer();replay=terminal;
    repeat(5) begin
      ck(comp_valid && terminal==replay && !stored && !release_valid && !reuse_ok[v] && dut.active==3 && w6_live==3,
         "handoff before failure storage");tick();
    end
    publish_ready=1;
    for(int n=0;n<64 && !(reuse_ok[v] && !dut.active[v]);n++) tick();
    ck(reuse_ok[v] && finish_ok[v] && dut.active==2'(1<<p) && outstanding[p]==3 && !isolated[p] && !stale[p] &&
       late_delta[p]==0 && !settle_fault,"victim did not close alone");
    // The survivor's two MACs return with their own block flags. Lane 15 is
    // the only NV contributor, so it matters which owner holds instance 3.
    returned=mac;commit=pm;flags_valid={{4{pm[3]}},{4{pm[2]}},{4{pm[1]}},{4{pm[0]}}};
    for(int b=0;b<FLAG_LANES;b++) begin
      flags_gen[b]=mac[b/4][60:45];flags_ctx[b]=mac[b/4][0];flags_bits[b]=b==15 ? 5'd16 : 5'd4;
    end
    tick();commit=0;flags_valid='0;
    ck(!settle_fault && settled[p]==2 && outstanding[p]==1 && !stale[p] && late_delta[p]==0 && !isolated[p],
       "peer MAC return");
    ck(!flags_fault && flags.vme_acc_q[p]==5'(hi==p ? 20 : 4) && flags.vme_acc_q[v]==0,"peer flags folded");
    rv_seq[p]=row0[p][44:13];rv_done=2'(1<<p);tick();rv_done=0;
    ck(!settle_fault && settled[p]==1 && outstanding[p]==0 && !stale[p] && !isolated[p],"peer drain return");
    for(int s=0;s<2;s++) begin
      for(int r=s;r<16;r++) parent(1'(p),s,VME_OP_TILE_DRAIN_MV,r,lane[p][s]);
      publish_ready=0;issue_end(1'(p),s);tick();
      ck(comp_valid && !release_valid && !dut.phase_release[p] && !reuse_ok[p],"peer early AM release");
      publish_ready=1;#1;
      ck(stored && release_valid && release_txn==transactions[p][s] && dut.phase_release[p]==1'(s),"peer fresh release");
      tick();wait_stored(s+1,1'(p));
    end
    close_window(writes,echoes);
    ck(releases==rel+4 && failed_chains==bad+2 && stored_count==kept+7 && issued_count==sent0+7,"single-sided closure");
    cancel=0;window_end=3;tick();window_end=0;
    ck(!flags_fault && window_valid==2'(1<<p) && window_ok==2'(1<<p) && window_gen[p]==isolate_gen[p] &&
       observed_flags[p]==5'(hi==p ? 20 : 4) && flags.vme_acc_q[v]==0 && reuse_ok==3,"single-sided snapshot");
    if(high) $display("T014_SINGLE high=%0d victim=%0d peer=%0d peer_flags=%0d read=isolated",
                      high,v,p,observed_flags[p]);
    else $display("T014_SINGLE high=%0d victim=%0d peer=%0d peer_flags=%0d read=completed",
                  high,v,p,observed_flags[p]);
  endtask

  initial begin
    logic [3:0][63:0] old_mac;
    logic [1:0][63:0] old_row;
    logic [1:0][4:0][31:0] old_txn;
    logic [31:0] first_seq;
    mfe_mem_rsp_t old_rsp;
    cold("quad");first_seq=seqno;
    quad_open();old_mac=mac;old_row=row0;old_rsp=mem_rsp;old_txn=transactions;
    quad_interrupt();
    cancel=0;window_end=3;tick();window_end=0;
    ck(!flags_fault && window_valid==0 && reuse_ok==3,"cancel published snapshot");
    quad_reuse(first_seq);
    quad_open();
    for(int c=0;c<2;c++) for(int s=0;s<2;s++)
      ck(transactions[c][s]!=old_txn[c][s],"reused AM transaction");
    quad_echo(old_mac,old_row,old_rsp);quad_returns();finish_fresh_read(mac[3][0]);
    for(int c=0;c<2;c++) for(int s=0;s<2;s++) begin
      for(int r=s;r<16;r++) parent(1'(c),s,VME_OP_TILE_DRAIN_MV,r,lane[c][s]);
      publish_ready=0;issue_end(1'(c),s);tick();
      ck(comp_valid && !release_valid && !dut.phase_release[c] && !reuse_ok[c],"early AM release");
      publish_ready=1;#1;
      ck(stored && release_valid && release_txn==transactions[c][s] && dut.phase_release[c]==1'(s),"fresh release");
      tick();wait_stored(s+1,1'(c));
    end
    close_window(1,1);window_end=3;tick();window_end=0;
    ck(!flags_fault && window_valid==3 && window_ok==3 && window_gen==isolate_gen &&
       observed_flags[mac[3][0]]==20 && observed_flags[!mac[3][0]]==4,"high block flags");
    $display("T014_FLAGS gen=%0d ctx0=%0d ctx1=%0d",window_gen[0],observed_flags[0],observed_flags[1]);
    // Each owner once holds instance 3 and the read in flight.
    quad_single(1,first_seq,1,1);quad_single(0,first_seq,2,1);
    $display("T014_PASS tb_cu_quad accepted=%0d stored=%0d released=%0d failed=%0d late=%0d stale_rsp=%0d writes=%0d checks=%0d",
             issued_count,stored_count,releases,failed_chains,late_drops,stale_responses,local_sent,checks);
    $finish;
  end
