`timescale 1ns/1ps
module tb_cu_chain_end;
  import c033_event_pkg::*;
  import c038_scalar_pkg::*;
  `include "cu_exec_carriers.svh"

  bit clk, rst_n, valid, comp_ready;
  bit [1:0] drained;
  bit [31:0] inst;
  bit [15:0] issue_gen;
  owner_t [1:0] owners;
  bit [13:0][63:0] action;
  wire ready, fault, alloc, comp_valid, wait_valid;
  bit [1:0] pairs;
  wire [2:0] rsp;
  wire [1:0] active;
  event_key_t alloc_key, chain_key;
  completion_t comp;
  int checks;
  wire c040_endpoint_pkg::launch_desc_t [63:0] empty_views;
  for (genvar k=0;k<64;k++) assign empty_views[k]='0;
  localparam logic [15:0] GEN = 16'd9;
  localparam logic [4:0] CHAIN = 5'd0;

  cu_tile_issue dut(.clk,.rst_n,.exec_i(1'b1),.valid_i(valid),.ctx_i(1'b1),.inst_i(inst),.rs_i('0),
    .frame_cpu_i('0),.current_i(2'b10),.entry_i('0),.cancel_i('0),.engine_closed_i(drained),.end_drain_i('1),
    .task_pairs_i(pairs),
    .mfe_inflight_o(),
    .owner_i(owners),.issue_gen_i(issue_gen),.program_epoch_i('0),.frame_gen_i('0),.frame_size_i('0),
    .action_valid_i(1'b1),.a(action),.bind_cap_i('0),.chain_ordinal_i({1'b0,CHAIN}),
    .input_mask_i('0),.output_mask_i('0),.descs_i(empty_views),.desc_count_i('0),.early_live_i('0),
    .early_known_i('0),.early_start_i('0),.early_len_i('0),.bridge_live_i('0),.bridge_write_i('0),
    .bridge_ctx_i('0),.bridge_addr_i('0),.bridge_len_i('0),.legacy_fire_i(1'b0),.legacy_pass_o(),
    .ready_o(ready),.fault_o(fault),.rsp_o(rsp),.mfe_valid_o(),.mfe_ready_i(1'b1),.mfe_o(),
    .term_valid_i(1'b0),.term_i('0),.term_ready_o(),.cancel_valid_o(),.cancel_txn_o(),
    .alloc_valid_o(alloc),.alloc_can_i(1'b1),.alloc_reject_i(1'b0),.alloc_key_o(alloc_key),.alloc_kind_o(),
    .comp_valid_o(comp_valid),.comp_ready_i(comp_ready),.comp_o(comp),.wait_valid_o(wait_valid),.wait_key_o(),
    .wait_ready_i(1'b0),.wait_reject_i(1'b0),.wait_park_i(1'b0),.wait_dok_i(1'b0),.wait_dfail_i(1'b0),
    .armed_i('0),.wake_ok_i('0),.wake_fail_i('0),.outstanding_o(),.chain_active_o(active),.any_protocol_error_o());

  function automatic logic [31:0] csrwi(input logic [11:0] csr,input logic [4:0] imm);
    return {csr,imm,3'b101,5'd0,7'h73};
  endfunction
  task automatic tick; #2;clk=1;#2;clk=0;#1;endtask
  task automatic ck(input logic ok,input string why);
    if(ok !== 1'b1) $fatal(1,"CU_END_ASSERT %s",why);
    checks++;
  endtask
  initial begin
    owners='0; owners[1].ctx.ctx_slot=1; owners[1].ctx.ctx_generation=64'(GEN);
    owners[1].task_key.task_id=64'h1_0000_0007;issue_gen=GEN; tick();rst_n=1;
    // Grant the phase and let its own reliable terminal finish before opening the chain.
    action='0;action[2]=1;action[9]=1;action[12]=2;valid=1;inst=csrwi(CU_CSR_ACTION_SUBMIT,2);
    #1;ck(ready && fault && !alloc,"unfunded phase took a credit");tick();
    pairs=2'b10;action[13]=1;
    #1;ck(ready && fault && !alloc,"phase preceded its input producer");tick();action[13]=0;
    #1;ck(ready && alloc && !fault,"phase not granted");tick();valid=0;tick();
    ck(comp_valid && comp.key.local_event_id==2 && comp.status==EV_DONE,"missing phase completion");
    comp_ready=1;tick();comp_ready=0;
    action='0;action[3]=1;action[12]=3;valid=1;inst=csrwi(CU_CSR_ACTION_SUBMIT,3);
    #1;ck(ready && alloc && !fault,"chain not opened");chain_key=alloc_key;tick();
    ck(active==2'b10 && !comp_valid,"chain did not remain open");
    valid=1;inst=csrwi(12'(CN_CSR_NEXUS_EVENT_WAIT),3);
    #1;ck(ready && fault && !wait_valid && !alloc,"chain parked before its own END");tick();

    // Wrong issue generation is the ONLY mismatch: correct Context, owner, chain number and drain.
    drained=2'b10;inst=csrwi(CU_CSR_CHAIN_END,CHAIN);issue_gen=GEN-1'b1;
    #1;ck(ready && fault && rsp==RSP_FAULT,"stale END was not consumed as a fault");tick();valid=0;
    repeat(4) begin
      ck(active==2'b10 && !comp_valid,"stale END closed the live chain or created a terminal");tick();
    end
    issue_gen=GEN;valid=1;drained=0;#1;ck(!ready && !fault && active==2'b10,"live END bypassed drain");tick();
    drained=2'b10;#1;ck(ready && !fault && rsp==RSP_OK,"current owner could not END after drain");
    tick();valid=0;tick();
    repeat(2) begin
      ck(comp_valid && comp.key==chain_key && comp.status==EV_DONE,"lost or foreign chain completion");tick();
    end
    comp_ready=1;tick();ck(!comp_valid && active==0,"duplicate completion after ACK");
    $display("T004_PASS tb_cu_chain_end checks=%0d",checks);$finish;
  end
endmodule
