// T028: decoded phase → actual CU issue and ledger. The peers drive MFE
// terminal and W6 handshakes, never the DUT's consumed bits or phase state.
`timescale 1ns/1ps
module tb_cu_publication;
  import c033_event_pkg::*;
  import c038_scalar_pkg::*;
  `include "cu_exec_carriers.svh"
  localparam logic [15:0] GEN=16'h8107;
  bit clk,rst_n,valid,legacy_fire,comp_ready,term_valid,wait_ready;
  bit [1:0] entry;
  bit [31:0] inst;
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

  cu_tile_issue dut(.clk,.rst_n,.exec_i(1'b1),.valid_i(valid),.ctx_i(1'b1),.inst_i(inst),.rs_i('0),
    .frame_cpu_i('0),.current_i(2'b10),.entry_i(entry),.cancel_i('0),.engine_closed_i('1),.end_drain_i('1),
    .task_pairs_i('0),.chain_valid_i(1'b0),.chain_i('0),.phase_ordinal_i('0),.direct_drained_i('0),
    .open_o(),.active_chains_o(),.parent_chain_o(),.move_view_ok_i(1'b1),.move_offset_o(),.move_len_o(),
    .granted_phase_o(),.parent_route_o(),.parent_txn_o(),.incarnation_o(),
    .phase_id_o(),.mapping_o(),.consumed_o(),.input_allow_i(1'b1),.operands_closed_i('1),.input_offer_o(),
    .owner_i(owners),.issue_gen_i(issue_gen),.program_epoch_i('0),.frame_gen_i('0),.frame_size_i({64'd64,64'd0}),
    .action_valid_i(1'b1),.a(action),.bind_cap_i(cap),.chain_ordinal_i('0),.input_mask_i('0),
    .output_mask_i(32'h8000_0001),.descs_i(views),.desc_count_i({6'd1,6'd0}),.early_live_i('0),
    .early_known_i('0),.early_start_i('0),.early_len_i('0),.bridge_live_i('0),.bridge_write_i('0),
    .bridge_ctx_i('0),.bridge_addr_i('0),.bridge_len_i('0),.legacy_fire_i(legacy_fire),.legacy_pass_o(passed),
    .ready_o(ready),.fault_o(fault),.rsp_o(rsp),.mfe_valid_o(move),.mfe_ready_i(1'b1),.mfe_o(desc),
    .term_valid_i(term_valid),.term_i(terminal),.term_ready_o(term_ready),.cancel_valid_o(),.cancel_txn_o(),
    .alloc_valid_o(alloc),.alloc_can_i(1'b1),.alloc_reject_i(1'b0),.alloc_key_o(alloc_key),.alloc_kind_o(),
    .comp_valid_o(comp_valid),.comp_ready_i(comp_ready),.comp_o(completion),.wait_valid_o(wait_valid),
    .wait_key_o(wait_key),.wait_ready_i(wait_ready),.wait_reject_i(1'b0),.wait_park_i(1'b0),
    .wait_dok_i(wait_ready),.wait_dfail_i(1'b0),.armed_i('0),.wake_ok_i('0),.wake_fail_i('0),
    .outstanding_o(),.chain_active_o(),.mfe_inflight_o(),.any_protocol_error_o(error));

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
  initial begin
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
    $display("T028_PASS tb_cu_publication checks=%0d",checks);$finish;
  end
endmodule
