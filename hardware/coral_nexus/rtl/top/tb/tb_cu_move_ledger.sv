`timescale 1ns/1ps
module tb_cu_move_ledger;
  import c033_event_pkg::*;
  bit clk;always #5 clk=~clk;
  bit rst,sv,ready,credit,ordered,inbound,term,good,pubready,wv,wa,release_wait,can,canready;
  owner_t so,wo,co,po;word_t pe,fg,bg,ppe,pfg,pbg;
  bit [4:0] ev,we; bit [31:0] tt,start,n; wire [31:0] tag,ct;wire fault,dv,fire,stale,pv,pok,wf,wi,cv;
  event_key_t ak,pk,wk,rk,first,second,reused; wire [1:0] occ;wire [63:0] live,writes;
  word_t backing[64];wire [31:0] ranges[64],lengths[64];int checks;
  bit move_kind=1; bit [31:0] dependencies;
  event_key_t held[8]; logic [31:0] base_tag;
  cu_move_ledger dut(.clk,.rst_n(rst),.submit_valid_i(sv),.mfe_ready_i(ready),.reserve_ready_i(credit),
    .local_settled_i('1),
    .submit_move_i(move_kind),.dependencies_i(dependencies),.cancel_context_i({1'b0,can}),
    .live_owner_i({owner_t'('0),co}),.release_context_i({1'b0,release_wait}),
    .context_release_key_i({event_key_t'('0),rk}),.reserve_request_o(),
    .order_ok_i(ordered),.submit_owner_i(so),.program_epoch_i(pe),.frame_gen_i(fg),.binding_gen_i(bg),
    .submit_event_i(ev),.inbound_i(inbound),.backing_i(64'd91),.range_start_i(start),.range_bytes_i(n),
    .submit_fault_o(fault),.desc_valid_o(dv),.accept_o(fire),.txn_o(tag),.alloc_key_o(ak),.terminal_i(term),
    .terminal_txn_i(tt),.terminal_move_i(move_kind),.terminal_ok_i(good),.stale_terminal_o(stale),.publish_valid_o(pv),
    .publish_ready_i(pubready),.publish_key_o(pk),.publish_owner_o(po),.publish_program_epoch_o(ppe),
    .publish_frame_gen_o(pfg),.publish_binding_gen_o(pbg),.publish_ok_o(pok),.wait_valid_i(wv),
    .w6_wait_accept_i(wa),.wait_owner_i(wo),.wait_event_i(we),.wait_fault_o(wf),.wait_can_issue_o(wi),
    .wait_key_o(wk),
    .cancel_valid_o(cv),.cancel_ready_i(canready),.cancel_txn_o(ct),.occupied_o(occ),.range_live_o(live),
    .range_write_o(writes),.range_backing_o(backing),.range_start_o(ranges),.range_bytes_o(lengths));
  task automatic tick; @(posedge clk);@(negedge clk);endtask
  task automatic ck(input bit value,input string name);if(!value)$fatal(1,"CU_LEDGER_ASSERT %s",name);++checks;endtask
  task automatic accept_move(input bit [4:0] event_id,input bit dir,input int addr,output event_key_t result);
    sv=1;ev=event_id;inbound=dir;start=addr;n=16;#1;ck(fire && dv && !fault,"move accepted");result=ak;tick();sv=0;
  endtask
  task automatic finish_tag(input int tid);tt=tid;term=1;#1;ck(!stale,"matched terminal");tick();term=0;endtask
  initial begin
    tick();rst=1;credit=1;ordered=1;ready=1;good=1;pe=64'h100000003;fg=64'h100000002;bg=64'h100000001;
    so='0;
    so.ctx.ctx_generation=64'h111100000003;so.task_key.task_id=64'h100000000;wo=so;wv=1;we=3;#1;
    ck(wf && !wi,"absent producer never parks");wv=0;
    accept_move(3,1,16,first); accept_move(5,0,64,second);#1;
    ck(live[3] && live[5] && backing[3]==91 && ranges[3]==16 && lengths[5]==16 && writes[3] && !writes[5],"accepted ranges");
    ev=4;sv=1;inbound=1;#1;ck(!dv && !fire && !fault,"direction credit");sv=0;
    wv=1;we=3;wa=0;#1;ck(wi && wk==first,"accepted producer wait");tick();#1;
    ck(wi && !wf,"presentation alone did not acquire WAIT reference");wa=1;tick();wv=0;wa=0;
    finish_tag(1);#1;ck(pv && pk==second && po==so && pok && ppe==pe && pfg==fg && pbg==bg,"later move completes first by txn");
    tick();finish_tag(0);#1;ck(pv && pk==second,"backpressured completion remains stable");pubready=1;tick();#1;
    ck(pv && pk==first,"first move own terminal");tick();pubready=0;
    sv=1;ev=3;#1;ck(fault && !fire,"no reuse until WAIT released");sv=0;rk=first;release_wait=1;tick();release_wait=0;
    accept_move(3,1,80,reused);#1;ck(reused.seq==first.seq+1 && ranges[3]==80,"same selector new incarnation/range");
    tt=0;term=1;#1;ck(stale && !pv && live[3],"late terminal did not settle new incarnation");tick();term=0;
    wv=1;we=5;wa=1;rk=second;release_wait=1;#1;ck(wi && wk==second,"direct completion and consume");tick();wv=0;wa=0;release_wait=0;
    wv=1;we=3;wa=1;wo.task_key.task_id=0;#1;ck(wf && !wi,"same low word wrong Task");wo=so;#1;ck(wi && wk==reused,"new wait");tick();wv=0;wa=0;
    can=1;co=so;rk=reused;release_wait=1;tick();can=0;release_wait=0;#1;ck(cv && ct==2 && live[3],"cancel is not terminal");
    canready=1;tick();canready=0;#1;ck(!cv && live[3] && occ[0],"cancel mark still holds move");finish_tag(2);#1;
    ck(pv && !pok && pk==reused,"old cancelled producer cannot wake success");pubready=1;tick();#1;ck(occ==0,"all old obligations consumed");
    // A reliable terminal is still occupied after W6 stores it. No ninth action can reserve
    // until an actual consumer releases one of the existing eight, even without any live moves.
    move_kind=0;base_tag=tag;
    for(int i=0;i<8;i++) begin
      accept_move(5'(i),0,0,held[i]); finish_tag(int'(base_tag)+i);tick();
    end
    ev=8;sv=1;#1;ck(!fire && !dv && !fault && live==0,"stored terminals still consume capacity");sv=0;
    we=0;wv=1;wa=1;rk=held[0];release_wait=1;tick();release_wait=0;wv=0;wa=0;
    // Complete out of order: event 9 may publish only after its same-owner dependency 8.
    accept_move(8,0,0,first);
    we=1;wv=1;wa=1;rk=held[1];release_wait=1;tick();release_wait=0;wv=0;wa=0;
    dependencies=1<<8;accept_move(9,0,0,second);dependencies=0;
    finish_tag(int'(base_tag)+9);#1;ck(!pv,"no early success before depended-on terminal");
    finish_tag(int'(base_tag)+8);#1;ck(pv && pk==first,"dependency publishes first");tick();
    #1;ck(pv && pk==second,"matched dependency unlocks later publication");
    $display("T004_PASS tb_cu_move_ledger checks=%0d",checks);$finish;
  end
endmodule
