// T028: decoded phase → actual CU issue and ledger. The peers drive MFE
// terminal and W6 handshakes, never the DUT's consumed bits or phase state.
`timescale 1ns/1ps
module tb_cu_publication;
  import c033_event_pkg::*;
  import c038_scalar_pkg::*;
  `include "cu_exec_carriers.svh"
  localparam logic [15:0] GEN=16'h8107;
  bit clk,rst_n,valid,legacy_fire,comp_ready,term_valid,wait_ready;
  bit wait_park;
  bit [1:0] armed, wake;
  bit [1:0] entry, cancel, redirect;
  bit [31:0] inst, rs;
  bit ctx=1, view_ok=1, mfe_ready=1, credit=1;
  word_t [1:0] epoch, frame_gen;
  wire [1:0] outstanding;
  bit [31:0] frame_cpu;
  bit [3:0] early_live, early_known;
  bit [3:0][31:0] early_start, early_len;
  bit [1:0] bridge_live, bridge_write;
  bit [1:0][31:0] bridge_ctx, bridge_addr, bridge_len;
  bit [15:0] issue_gen=GEN;
  owner_t [1:0] owners;
  c040_endpoint_pkg::launch_desc_t [63:0] views;
  c032_mfe_pkg::mfe_desc_t desc;
  c032_mfe_pkg::mfe_terminal_t terminal;
  bit [13:0][63:0] action;
  bit [2:0][63:0] cap;
  wire ready,fault,alloc,comp_valid,wait_valid,passed,move,term_ready,error;
  wire [2:0] rsp;
  event_key_t alloc_key,wait_key,key;
  completion_t completion;
  int checks;

  cu_tile_issue dut(.clk,.rst_n,.exec_i(1'b1),.valid_i(valid),.ctx_i(ctx),.inst_i(inst),.rs_i(rs),
    .frame_cpu_i(frame_cpu),.current_i(2'b11),.entry_i(entry),.cancel_i(cancel),.engine_closed_i('1),.end_drain_i('1),
    .task_pairs_i('0),.chain_valid_i(1'b0),.chain_i('0),.phase_ordinal_i('0),.direct_drained_i('0),
    .open_o(),.active_chains_o(),.parent_chain_o(),.move_view_ok_i(view_ok),.move_offset_o(),.move_len_o(),
    .granted_phase_o(),.parent_route_o(),.parent_txn_o(),.incarnation_o(),
    .phase_id_o(),.mapping_o(),.consumed_o(),.input_allow_i(1'b1),.operands_closed_i('1),.input_offer_o(),
    .owner_i(owners),.issue_gen_i(issue_gen),.program_epoch_i(epoch),.frame_gen_i(frame_gen),
    .frame_size_i({64'd192,64'd192}),.redirect_i(redirect),
    .action_valid_i(1'b1),.a(action),.bind_cap_i(cap),.chain_ordinal_i('0),.input_mask_i('0),
    .output_mask_i(32'h8000_0001),.descs_i(views),.desc_count_i({6'd1,6'd1}),.early_live_i(early_live),
    .early_known_i(early_known),.early_start_i(early_start),.early_len_i(early_len),
    .bridge_live_i(bridge_live),.bridge_write_i(bridge_write),
    .bridge_ctx_i(bridge_ctx),.bridge_addr_i(bridge_addr),.bridge_len_i(bridge_len),
    .legacy_fire_i(legacy_fire),.legacy_pass_o(passed),
    .ready_o(ready),.fault_o(fault),.rsp_o(rsp),.mfe_valid_o(move),.mfe_ready_i(mfe_ready),.mfe_o(desc),
    .term_valid_i(term_valid),.term_i(terminal),.term_ready_o(term_ready),.cancel_valid_o(),.cancel_txn_o(),
    .alloc_valid_o(alloc),.alloc_can_i(credit),.alloc_reject_i(1'b0),.alloc_key_o(alloc_key),.alloc_kind_o(),
    .comp_valid_o(comp_valid),.comp_ready_i(comp_ready),.comp_o(completion),.wait_valid_o(wait_valid),
    .wait_key_o(wait_key),.wait_ready_i(wait_ready),.wait_reject_i(1'b0),.wait_park_i(wait_park),
    .wait_dok_i(wait_ready && !wait_park),.wait_dfail_i(1'b0),.armed_i(armed),.wake_ok_i(wake),.wake_fail_i('0),
    .outstanding_o(outstanding),.chain_active_o(),.mfe_inflight_o(),.any_protocol_error_o(error));

  function automatic logic [31:0] op(input logic [11:0] csr,input logic [4:0] idx);
    return {csr,idx,3'b101,5'd0,7'h73};
  endfunction
  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic check(input logic ok,input string why);
    if(ok!==1'b1 || error) $fatal(1,"CU_PUBLICATION_ASSERT %s count=%0d",why,checks);
    checks++;
  endtask
  // A refused hypothetical offer is withdrawn without clocking a fault.
  task automatic phase(input bit output_phase,allow,fire,input string why);
    valid=1; inst=op(12'(CN_CSR_NEXUS_PHASE_SIGNAL),5'(output_phase));legacy_fire=fire;#1;
    check(passed==allow && fault!=allow && !move && !alloc && !wait_valid &&
          (allow || (ready && rsp==RSP_FAULT)),why);
    if(allow) tick();
    valid=0;legacy_fire=0;
  endtask
  task automatic deliver(input logic [4:0] id);
    action[12]=64'(id);inst=op(CU_CSR_ACTION_SUBMIT,id);valid=1;#1;
    check(move && alloc && ready && !fault && desc.bytes==16,"missing move");
    key=alloc_key;terminal.txn_id=desc.txn_id;tick();valid=0;
    phase(1,0,0,"unfinished move");
    term_valid=1;#1;check(term_ready,"terminal stall");tick();term_valid=0;#1;
    repeat(3) begin
      check(comp_valid && completion.key==key && completion.status==EV_DONE,"terminal lost");
      phase(1,0,0,"W6 stalled");tick();
    end
    comp_ready=1;tick();comp_ready=0;
    phase(1,0,0,"missing WAIT");
    inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),id);valid=1;wait_ready=1;#1;
    check(wait_valid && wait_key==key && ready && !fault,"WAIT mismatch");
    tick();valid=0;wait_ready=0;
  endtask
  // Present the wrong event's real publication while the second move
  // waits. WAKE alone cannot stand in for that waiter's own keyed store.
  task automatic parked_event;
    event_key_t earlier;
    action[6]=0;action[7]=0;action[12]=0;
    inst=op(CU_CSR_ACTION_SUBMIT,0);valid=1;#1;
    check(ready && alloc && move && !fault,"earlier submit");
    earlier=alloc_key;terminal.txn_id=desc.txn_id;tick();valid=0;
    term_valid=1;tick();term_valid=0;
    action[6]=16;action[7]=16;action[12]=31;
    inst=op(CU_CSR_ACTION_SUBMIT,31);valid=1;#1;
    check(ready && alloc && move && !fault,"parked submit");
    key=alloc_key;terminal.txn_id=desc.txn_id;tick();
    inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),31);wait_ready=1;wait_park=1;#1;
    check(ready && wait_valid && !fault && wait_key==key && rsp==RSP_PARK,"parked WAIT");
    tick();valid=0;wait_park=0;wait_ready=0;#1;
    check(dut.pending_park[1] && !dut.release_valid[1],"unconfirmed disarm");
    tick();armed=2;
    owners[1].task_key.task_id[60]=1;cancel=2;#1;
    check(dut.pending_park[1] && !dut.release_valid[1],"foreign parked owner");
    cancel=0;owners[1].task_key.task_id[60]=0;
    comp_ready=1;wake=2;#1;
    check(comp_valid && completion.key==earlier && !dut.release_valid[1] &&
          !dut.wait_success[1],"foreign parked key");
    tick();comp_ready=0;wake=0;
    term_valid=1;tick();term_valid=0;wake=2;#1;
    check(comp_valid && completion.key==key && !dut.release_valid[1],"unapplied parked offer");
    comp_ready=1;#1;
    check(dut.wait_success[1] && dut.release_key[1]==key,"exact parked release");
    tick();comp_ready=0;wake=0;armed=0;
    inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),0);valid=1;wait_ready=1;#1;
    check(wait_key==earlier && ready && !fault && !dut.pending_park[1],"old direct wait");
    tick();valid=0;wait_ready=0;
    check(outstanding==0 && dut.consumed[1]==32'h8000_0001,"parked residual");
  endtask
  // Drive the same four CSRRW fields as the scalar helper, not an already
  // resolved descriptor. The two contexts deliberately reuse the event id.
  task automatic put(input logic [11:0] csr, input logic [31:0] value);
    inst={csr,5'd6,3'b001,5'd0,7'h73};rs=value;valid=1;#1;
    check(ready && !fault && !move && !alloc,"parameter issued a move");tick();valid=0;
  endtask
  task automatic prepare(input logic [31:0] ext, local_off, size, token);
    put(CU_CSR_PARAM_L2_OFFSET,ext);
    put(CU_CSR_PARAM_FRAME_OFFSET,local_off);
    put(CU_CSR_PARAM_LENGTH,size);
    put(CU_CSR_PARAM_TOKEN,token);
  endtask
  task automatic attempt;
    inst=op(CU_CSR_ACTION_SUBMIT,1);valid=1;#1;
  endtask
  task automatic refuse(input string why);
    attempt();
    check(ready && fault && rsp==RSP_FAULT && !move && !alloc,why);
    tick();valid=0;
    check(!outstanding[ctx] && !comp_valid,"refusal created an obligation");
  endtask
  task automatic complete_move(input logic [31:0] ext, local_off, size);
    c032_mfe_pkg::mfe_desc_t held;
    credit=0;attempt();
    check(!ready && !fault && !move && !outstanding[ctx],"W6 credit bypass");
    tick();credit=1;mfe_ready=0;#1;
    held=desc;key=alloc_key;
    check(move && !alloc && !fault && !ready && held.binding_offset==ext &&
          held.local_offset==local_off && held.bytes==size && held.src_kind==c032_mfe_pkg::KIND_EXT &&
          held.dst_kind==c032_mfe_pkg::KIND_LOCAL && held.ctx_slot==32'(ctx) &&
          held.binding_id==views[32*int'(ctx)].binding_id[31:0] &&
          held.binding_generation==views[32*int'(ctx)].binding_generation[31:0] &&
          held.arena_generation==frame_gen[ctx][31:0] && key.ctx==owners[ctx].ctx &&
          key.local_event_id==action[12] && key.event_generation==frame_gen[ctx],"snapshot identity");
    repeat(5) begin
      rs=~rs;tick();#1;
      check(move && !alloc && !fault && !ready && desc==held && alloc_key==key &&
            !outstanding[ctx],"unstable descriptor");
    end
    mfe_ready=1;#1;
    check(move && alloc && ready && !fault && desc==held && alloc_key==key,"atomic accept");
    tick();valid=0;terminal.txn_id=held.txn_id;term_valid=1;#1;
    check(outstanding[ctx] && term_ready,"accepted but not owned");
    tick();term_valid=0;#1;
    check(comp_valid && completion.key==key && completion.status==EV_DONE,"wrong held terminal");
    comp_ready=1;tick();comp_ready=0;
    inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),action[12][4:0]);valid=1;wait_ready=1;#1;
    check(wait_valid && wait_key==key && ready && !fault,"dynamic WAIT");
    tick();valid=0;wait_ready=0;
    refuse("parameters consumed twice");
  endtask
  task automatic stalled(input string why);
    attempt();
    check(!move && !ready && !alloc && !fault,why);
    tick();valid=0;
  endtask

  task automatic backing_ranges;
    ctx=1;credit=1;mfe_ready=1;
    // Use the same legal relative operands. Overflow of the translated
    // CPU start and overflow of the exclusive CPU end are distinct faults.
    frame_cpu=32'hffff_ff80;prepare(64,128,16,7);refuse("CPU base wrap");
    frame_cpu=32'hffff_ff78;prepare(64,128,16,7);refuse("CPU end wrap");
    frame_cpu=32'hffff_ff70;prepare(64,128,16,7);complete_move(64,128,16);
    frame_cpu=32'h10000;
    prepare(64,128,16,7);
    early_live[2]=1;early_start[2]=frame_cpu+144;early_len[2]=16;
    stalled("unresolved older core read");
    early_known[2]=1;early_start[2]=frame_cpu+143;
    stalled("partial overlap at last byte");
    early_start[2]=frame_cpu+144;
    // Unresolved foreign bridge slot (low bit 0) is NOT a disjoint owner.
    bridge_live[1]=1;bridge_ctx[1]=2;bridge_len[1]=16;bridge_addr[1]=frame_cpu+128;
    stalled("unresolved bridge backing");
    bridge_ctx[1]=0;
    // Different W1 placements share the same CPU address. While the older
    // request is live, changing any high TaskKey bit invalidates its pin.
    mfe_ready=0;attempt();check(move && !alloc && !ready && !fault,"independent placement");
    tick();valid=0;mfe_ready=1;
    owners[0].task_key.task_id[53]=1;
    stalled("stale placement key");
    owners[0].task_key.task_id[53]=0;
    complete_move(64,128,16);
    bridge_live=0;early_live=0;tick();

    // Hold a durable W6 terminal, then attempt two wrong uses of it:
    // a stale WAIT, and a different event on a prematurely reassigned Frame.
    prepare(64,128,16,7);attempt();
    check(move && alloc && ready && !fault,"old reservation");
    key=alloc_key;terminal.txn_id=desc.txn_id;tick();valid=0;
    term_valid=1;tick();term_valid=0;comp_ready=1;#1;
    check(comp_valid && completion.key==key,"old completion");
    tick();comp_ready=0;
    epoch[1][48]=!epoch[1][48];inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),7);
    wait_ready=1;valid=1;#1;
    check(fault && ready && !wait_valid,"stale WAIT epoch");
    tick();valid=0;wait_ready=0;epoch[1][48]=!epoch[1][48];
    frame_gen[1]++;action[12]=8;
    prepare(64,128,16,8);
    stalled("old stored generation");
    frame_gen[1]--;action[12]=7;
    inst=op(12'(CN_CSR_NEXUS_EVENT_WAIT),7);wait_ready=1;valid=1;#1;
    check(wait_valid && ready && !fault && wait_key==key,"old waiter lost");
    tick();valid=0;wait_ready=0;
    frame_gen[1]++;owners[1].task_key.task_id[51]=1;entry=2;tick();entry=0;
    prepare(64,128,16,7);complete_move(64,128,16);
    check(!(|outstanding),"recycled Frame left a credit");
    frame_cpu=0;
  endtask

  task automatic dynamic_ranges;
    rst_n=0;tick();rst_n=1;
    for(int c=0;c<2;c++) begin
      owners[c].ctx.ctx_slot=64'(c);
      owners[c].ctx.ctx_generation=64'(GEN);
      epoch[c]=(64'd1<<40)+64'(c);
      frame_gen[c]=64'(c)+3;
      views[c*32]='{bytes:64,frame_offset:128,binding_offset:64,binding_bytes:128,
                    binding_generation:64'(c)+5,binding_id:64'(c)+1,
                    writable:0,readable:1,dir_in:1};
    end
    action='0;action[0]=1;action[4]=1;action[6]=64;action[7]=128;action[8]=64;action[12]=7;
    cap='0;cap[0]=1;cap[2]=128;
    prepare(64,128,32,7);
    ctx=0;prepare(96,160,16,7);
    ctx=1;complete_move(64,128,32);
    ctx=0;complete_move(96,160,16);
    ctx=1;
    // No invalid request may become a parked descriptor, even at zero credit.
    credit=0;mfe_ready=0;
    prepare(64,128,0,7);refuse("zero length");
    prepare(32'hffff_fff0,128,32,7);refuse("wrapped L2");
    prepare(64,32'hffff_fff0,32,7);refuse("wrapped Frame");
    prepare(62,128,32,7);refuse("L2 below base");
    prepare(64,126,32,7);refuse("Frame below base");
    prepare(98,160,32,7);refuse("L2 upper end");
    prepare(96,162,32,7);refuse("Frame upper end");
    prepare(65,128,16,7);refuse("unaligned L2");
    prepare(64,129,16,7);refuse("unaligned Frame");
    prepare(64,128,15,7);refuse("unaligned length");
    prepare(64,128,16,39);refuse("truncated token");
    put(CU_CSR_PARAM_L2_OFFSET,64);put(CU_CSR_PARAM_FRAME_OFFSET,128);
    put(CU_CSR_PARAM_TOKEN,7);refuse("missing length");
    prepare(64,128,16,7);view_ok=0;refuse("inactive view");view_ok=1;
    prepare(64,128,16,7);views[32].readable=0;refuse("read permission");views[32].readable=1;
    prepare(64,128,16,7);views[32].dir_in=0;refuse("wrong direction");views[32].dir_in=1;
    prepare(64,128,16,7);views[32].binding_generation[32]=1;
    refuse("wide binding generation");views[32].binding_generation[32]=0;
    prepare(64,128,16,7);issue_gen=GEN^16'h4000;refuse("stale issue");issue_gen=GEN;
    entry=2;tick();entry=0;
    prepare(64,128,16,7);epoch[1][48]=1;refuse("stale epoch");
    prepare(64,128,16,7);frame_gen[1]++;refuse("stale Frame");
    prepare(64,128,16,7);owners[1].task_key.task_id[47]=1;refuse("foreign Task");
    frame_gen[1][32]=1;prepare(64,128,16,7);refuse("wide Frame generation");frame_gen[1][32]=0;
    // Even if the old epoch reappears, no staged word survives its absence.
    prepare(64,128,16,7);epoch[1][48]=0;ctx=0;tick();epoch[1][48]=1;ctx=1;
    refuse("epoch disappeared while peer selected");
    prepare(64,128,16,7);cancel=2;tick();cancel=0;refuse("cancelled record");
    credit=1;mfe_ready=1;
    prepare(64,128,16,7);ctx=0;prepare(72,144,16,7);ctx=1;
    redirect=2;attempt();
    check(!ready && !fault && !move && !alloc,"redirect accepted MOVE");
    tick();valid=0;redirect=0;refuse("redirect retained parameters");
    ctx=0;complete_move(72,144,16);
    check(!(|outstanding),"residual dynamic state");
    backing_ranges();
  endtask
  initial begin
    epoch='0;frame_gen={64'd2,64'd1};
    owners='0;owners[1].ctx.ctx_slot=1;owners[1].ctx.ctx_generation=64'(GEN);
    for(int i=0;i<64;i++) views[i]='0;
    views[32].writable=1;views[32].bytes=64;views[32].binding_bytes=64;
    action[1]=1;action[8]=16;cap[1]=1;cap[2]=64;
    terminal='0;terminal.final_state=c032_mfe_pkg::MFE_COMPLETED;
    tick();rst_n=1;phase(0,1,1,"input release");
    deliver(0);phase(1,0,0,"missing high bit");
    action[6]=16;action[7]=16;deliver(31);
    issue_gen=GEN^16'h8000;phase(1,0,0,"wrong generation");issue_gen=GEN;
    phase(1,1,0,"blocked publication");
    // A fresh transaction with the same event consumes the previous WAIT proof.
    deliver(31);phase(1,1,1,"complete coverage");phase(1,0,0,"duplicate publication");
    entry=2;tick();entry=0;phase(0,1,1,"next input release");phase(1,0,0,"prior owner");
    parked_event();
    dynamic_ranges();
    $display("T028_PASS tb_cu_publication checks=%0d",checks);$finish;
  end
endmodule
