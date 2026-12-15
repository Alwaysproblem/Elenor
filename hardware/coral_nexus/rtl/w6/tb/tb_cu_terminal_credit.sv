// T035: credit-boundary test at the actual ledger/W6 ports. This drives
// worst-case independent reservations, not the PC sequence of a kernel.
`timescale 1ns/1ps
module tb_cu_terminal_credit;
  import c033_event_pkg::*;
  import "DPI-C" function int seed_ledger_suffix();
  bit clk, rst_n, submit, move, ret, return_move, publish, wait_req, replay;
  bit [1:0] release_valid, cancel;
  bit c;
  bit [4:0] event_id;
  bit [31:0] ret_tag;
  owner_t [1:0] owners, actors;
  event_key_t [1:0] releasing;
  event_key_t alloc_key, pub_key, wait_key;
  event_key_t [1:0][6:0] saved;
  completion_t old;
  completion_t [1:0] offer;
  event_view_t query;
  wire [1:0] occupied, active, transport;
  wire reserve, can_alloc, allocated, refused, fire, stale, pub, ok, applied, rejected;
  wire wait_valid, wait_ready, wait_bad, direct, fault, wait_fault;
  wire [63:0] live;
  wire [31:0] tag;
  owner_t publishing;
  bit cmd, sink;
  wire cmd_ready, cmd_reject, message;
  cmd_kind_t kind;
  terminal_msg_t msg;
  int checks, issued, stored, consumed;

  terminal_store #(.CONTEXT_COUNT(2)) tasks(
    .clk_i(clk),.rst_ni(rst_n),.issue_frozen_i(1'b0),.reset_failure_i(1'b0),.reset_ref_i('0),
    .cmd_valid_i(cmd),.cmd_kind_i(kind),.cmd_owner_i(owners[c]),
    .exec_drained_i(!occupied[c]),.no_old_inflight_i(!occupied[c]),.region_ended_i(!occupied[c]),
    .local_reclaimed_i(!occupied[c]),.w4_closed_i(!occupied[c]),.finish_status_i(TS_DONE),
    .drain_evidence_seq_i(64'd1),.first_fault_ref_i('0),.cmd_ready_o(cmd_ready),.cmd_reject_o(cmd_reject),
    .abort_valid_i(1'b0),.abort_owner_i('0),.abort_status_i(TS_ERROR),.abort_ref_i('0),
    .phase_valid_i(1'b0),.phase_owner_i('0),.phase_direction_i('0),.phase_seq_i('0),
    .phase_ready_o(),.phase_valid_o(),.phase_o(),.phase_ready_i(1'b1),
    .msg_valid_o(message),.msg_o(msg),.msg_ready_i(sink),.active_o(active),.ready_pending_o(),
    .retire_sent_o(),.completion_pending_o(),.live_owner_o(),.aborted_o(),.phase_pending_o(),.phase_probe_o());

  cu_move_ledger #(.INSTANCES(4)) ledger(
    .clk,.rst_n,.submit_move_i(move),.submit_valid_i(submit),.dependencies_i('0),
    .cancel_context_i(cancel),.release_context_i(release_valid),.local_settled_i('1),
    .live_owner_i(actors),.context_release_key_i(releasing),.reserve_request_o(reserve),
    .mfe_ready_i(1'b1),.reserve_ready_i(can_alloc && !refused),.order_ok_i(1'b1),
    .submit_owner_i(owners[c]),.program_epoch_i(64'h1_0000_0002),.frame_gen_i(64'h1_0000_0031),
    .binding_gen_i(64'h2_0000_0004),.submit_event_i(event_id),.inbound_i(!event_id[0]),
    .backing_i(64'd5),.range_start_i('0),.range_bytes_i(32'd32),.submit_fault_o(fault),
    .desc_valid_o(),.accept_o(fire),.txn_o(tag),.alloc_key_o(alloc_key),
    .terminal_i(ret),.terminal_move_i(return_move),.terminal_txn_i(ret_tag),.terminal_ok_i(1'b1),
    .stale_terminal_o(stale),.publish_valid_o(pub),.publish_ready_i(applied),
    .publish_key_o(pub_key),.publish_owner_o(publishing),.publish_program_epoch_o(),
    .publish_frame_gen_o(),.publish_binding_gen_o(),.publish_ok_o(ok),
    .wait_valid_i(wait_req),.w6_wait_accept_i(wait_ready && !wait_bad),.wait_owner_i(owners[c]),
    .wait_event_i(event_id),.wait_fault_o(wait_fault),.wait_can_issue_o(wait_valid),.wait_key_o(wait_key),
    .cancel_valid_o(),.cancel_ready_i(1'b1),.cancel_txn_o(),.occupied_o(occupied),
    .range_live_o(),.range_write_o(),.range_backing_o(),.range_start_o(),.range_bytes_o());

  assign offer[0] = replay ? old : completion_t'{key:pub_key, status:ok ? EV_DONE : EV_ERROR,
                                               producer_id:CU_ACTION_PRODUCER, error_code:'0};
  assign offer[1]='0;
  event_table #(.CONTEXT_COUNT(2),.FRONTIER(8),.OPERANDS(1),.SOURCES(2),.COUNTER_BITS(16)) events(
    .clk_i(clk),.rst_ni(rst_n),.cu_alloc_can_o(can_alloc),.cu_cancel_i('0),.cu_cancel_ctx_i('0),
    .cu_comp_stored_o(applied),.cu_comp_refused_o(rejected),.cu_comp_collision_o(),.cu_live_events_o(),
    .alloc_valid_i(reserve),.alloc_key_i(alloc_key),
    .alloc_kind_i(move ? EV_KIND_TRANSFER_DONE : EV_KIND_REGION_DONE),
    .alloc_producer_i(CU_ACTION_PRODUCER),.alloc_future_i(64'd1),.alloc_ready_o(allocated),.alloc_reject_o(refused),
    .comp_valid_i({1'b0,replay || (publish && pub)}),.comp_i(offer),.comp_ready_o(transport),
    .wait_valid_i(wait_valid),.wait_all_i(1'b0),.wait_count_i(64'd1),.wait_ctx_i(owners[c].ctx),
    .wait_keys_i(wait_key),.wait_ready_o(wait_ready),.wait_reject_o(wait_bad),.direct_ok_o(direct),
    .direct_fail_o(),.park_o(),.armed_o(),.wake_ok_o(),.wake_fail_o(),.fault_valid_i(1'b0),.fault_ctx_i('0),
    .query_key_i(saved[0][0]),.query_o(query),.counts_o(),.counts_seen_o(),.mark_events_i(1'b0),
    .mark_count_o(),.abandon_events_i(1'b0),.abandon_ready_o(),.live_events_o(live));

  task automatic ck(input logic result, input string why);
    if(result!==1'b1) $fatal(1,"T035_ASSERT %s issued=%0d stored=%0d consumed=%0d",why,issued,stored,consumed);
    checks++;
  endtask
  task automatic step;
    #1;ck(fire==allocated && !refused,"non-atomic W6 allocation");
    ck(live==64'(issued-consumed) && live+64'($countones(active))<=16,"W6 accounting");
    if(fire) issued++;
    if(applied) stored++;
    if(direct) consumed++;
    #1;clk=1;#2;clk=0;#1;
  endtask
  task automatic command(input cmd_kind_t op);
    kind=op;cmd=1;#1;ck(cmd_ready && !cmd_reject,"Task command");step();cmd=0;
  endtask
  task automatic allocate(input bit ctx, input int idx);
    c=ctx;event_id=5'(idx);move=idx<2;submit=1;#1;
    ck(fire && !fault && alloc_key.ctx==owners[c].ctx,"reservation");
    saved[c][idx]=alloc_key;ret_tag=tag;step();submit=0;
  endtask
  task automatic settle;
    ret=1;return_move=!move;#1;
    ck(stale && !pub,"foreign terminal class");step();
    return_move=move;#1;ck(!stale && !pub,"exact return lost");step();ret=0;#1;
    ck(pub && ok && pub_key==saved[c][event_id[2:0]] && publishing==owners[c],"published foreign owner");
    if(c==0 && event_id==0 && issued==1) old=offer[0];
    publish=1;#1;ck(applied && !rejected,"publication");step();publish=0;
  endtask
  task automatic consume(input bit ctx, input int idx);
    c=ctx;event_id=5'(idx);wait_req=1;#1;
    ck(!wait_fault && wait_ready && !wait_bad && direct && wait_key==saved[c][idx],"WAIT key");
    releasing[c]=wait_key;release_valid[c]=1;step();wait_req=0;release_valid='0;
  endtask
  task automatic finish_task(input bit ctx);
    c=ctx;command(CMD_DRAIN);
    // The RR selector registers its choice from committed pending masks.
    step();ck(message && !msg.is_completion && msg.owner==owners[c],"READY");
    sink=1;step();sink=0;command(CMD_RETIRE);command(CMD_FINISH);step();
    repeat(7) begin
      ck(active[c] && message && msg.is_completion && msg.status==TS_DONE && msg.owner==owners[c],"held Task credit");
      step();
    end
    sink=1;step();sink=0;ck(!active[c],"Task credit release");
  endtask

  initial begin
    owners='0;
    for(int k=0;k<2;k++) begin
      owners[k].ctx.ctx_slot=64'(k);owners[k].ctx.ctx_generation=64'hfffe;
      owners[k].task_key.task_id=64'h8000_0000_0000_0001+64'(k);
    end
    actors=owners;repeat(2) step();rst_n=1;
    c=0;command(CMD_START);c=1;command(CMD_START);
    for(int j=0;j<7;j++) for(int k=0;k<2;k++) begin
      allocate(1'(k),j);
      if(k==0 && j==0) begin
        actors[0].task_key.task_id[63]=0;cancel=1;step();cancel=0;actors=owners;
      end
      settle();
    end
    ck(active==3 && live==14 && stored==14 && occupied==3,"maximum 16");
    c=0;event_id=7;submit=1;move=0;
    repeat(31) begin
      #1;ck(can_alloc && !fire && !reserve && !fault,"overbooked Task credit");step();
    end
    submit=0;kind=CMD_DRAIN;cmd=1;#1;ck(!cmd_ready && !cmd_reject,"premature Task drain");step();cmd=0;
    // W6 has consumed the old record. Delay the consumer receipt at the
    // ledger boundary and present the wrong Frame generation first.
    event_id=0;wait_req=1;#1;ck(direct && wait_ready && !wait_fault,"pin old event");step();wait_req=0;
    releasing[0]=saved[0][0];releasing[0].event_generation[63]=1;release_valid=1;step();
    event_id=7;submit=1;#1;ck(!reserve && !fire,"foreign WAIT release");
    releasing[0]=saved[0][0];step();submit=0;release_valid=0;
    allocate(0,0);ck(saved[0][0].seq==old.key.seq+1,"nonmonotone event sequence");
    replay=1;#1;ck(transport[0] && rejected && !applied && query.live && query.status==EV_PENDING,"old W6 echo");
    step();replay=0;settle();
    for(int j=0;j<7;j++) for(int k=0;k<2;k++) consume(1'(k),j);
    ck(live==0 && occupied==0 && issued==stored && stored==consumed,"unreturned action");
    // Deposit only an empty-table counter prefix. Both final assignments,
    // the increment and the exhaustion latch are unmodified DUT behavior.
    ck(seed_ledger_suffix()==1,"counter deposit");step();
    allocate(1,0);
    ck(ret_tag==32'hffff_fffe,"penultimate ID unavailable");settle();consume(1,0);
    allocate(0,0);
    ck(ret_tag==32'hffff_ffff,"last ID unavailable");settle();consume(0,0);
    c=1;event_id=0;submit=1;
    repeat(64) begin
      #1;ck(fault && !reserve && !fire && live==0 && occupied==0,"tag wrapped");step();
    end
    submit=0;finish_task(0);finish_task(1);
    ck(active==0 && !message && live==0 && occupied==0 && issued==17 && stored==issued && consumed==stored,"residual");
    $display("T035_PASS tb_cu_terminal_credit peak=16 actions=%0d stored=%0d consumed=%0d tasks=2 wrap=blocked checks=%0d",
             issued,stored,consumed,checks);
    $finish;
  end
endmodule
