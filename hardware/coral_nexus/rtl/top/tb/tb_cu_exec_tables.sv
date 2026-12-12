`timescale 1ns/1ps
module tb_cu_exec_tables;
  bit clk,rst,session,setup,valid,slot,query_slot;
  bit [63:0] setup_id,setup_addr,setup_epoch,word_data;
  bit [9:0] idx,count;
  bit [1:0] resident,ready,ident;
  bit [127:0] ids,vers,epochs,addrs;
  bit [511:0] hashes;
  wire stream_ready,fault,query_valid;
  wire [1:0] active;
  wire [13:0][63:0] action;
  wire [2:0][63:0] binding_row;
  wire [31:0] inputs,outputs;
  int checks;
  cu_exec_tables dut(.clk,.rst_n(rst),.exec_i(session),.setup_fire_i(setup),.setup_pid_i(setup_id),
    .setup_ver_i(64'd1),.setup_epoch_i(setup_epoch),.setup_addr_i(setup_addr),.setup_hash_i(256'(setup_id)),
    .valid_i(valid),.ready_o(stream_ready),.slot_i(slot),.index_i(idx),.count_i(count),.word_i(word_data),
    .resident_i(resident),.ready_i(ready),.ident_valid_i(ident),.pid_i(ids),.ver_i(vers),.epoch_i(epochs),
    .addr_i(addrs),.hash_i(hashes),.active_o(active),.fault_o(fault),.query_slot_i(query_slot),
    .query_action_i(5'd0),.action_o(action),.binding_o(binding_row),.action_valid_o(query_valid),.frame_o(),
    .stack_top_o(),.bindings_o(),.actions_o(),.pairs_o(),.inbound_events_o(inputs),.outbound_events_o(outputs),.chain_ordinal_o());
  task automatic tick; #2; clk=1; #2; clk=0; #1; endtask
  task automatic ck(input bit ok,input string why);
    checks++; if(!ok) $fatal(1,"CU_TABLE_ASSERT %s, active=%b idx=%d",why,active,idx);
  endtask
  task automatic install(input bit phys);
    slot=phys;setup_addr=phys?4096:0;setup_id=phys?2:1;setup_epoch=64'h1_0000_0002+64'(phys);
    setup=1;tick();setup=0;
  endtask
  function automatic bit [63:0] value(input int i,input bit phys);
    case(i)
      0: return phys ? 3072:1024;
      4,5: return 1; // one binding, one action
      6,9: return 64'(!phys); 7,10: return 64'(phys); // static inbound A, outbound B
      8,17: return 32; // binding / action extent
      21: return phys?5:3; // local event
      default:return 0;
    endcase
  endfunction
  task automatic send_word(input int i);
    idx=10'(i);word_data=value(i,slot);valid=1;#1;ck(stream_ready,"backpressure on valid addressed slot");tick();valid=0;
  endtask
  initial begin
    tick();session=1;rst=1;count=23;query_slot=0;
    // Real PROGRAM CAM order is opposite to the two linked slot addresses.
    ids={64'd1,64'd2};vers={64'd1,64'd1};epochs={64'h1_0000_0002,64'h1_0000_0003};
    addrs={64'd0,64'd4096};hashes={256'd1,256'd2};resident=3;ready=3;ident=3;
    install(0);for(int i=0;i<22;i++) send_word(i);#1;
    ck(active==0 && !query_valid,"truncated A must not activate even when both CAM entries are ready");
    send_word(22);#1;ck(active==2 && query_valid && inputs==8 && outputs==0 && binding_row[0]==1,"A maps only to CAM 1");
    install(1);query_slot=1;for(int i=0;i<23;i++) send_word(i);#1;
    ck(active==3 && query_valid && inputs==0 && outputs==32 && binding_row[1]==1,"B's action must not alias A");
    epochs[63:0]=3;#1;ck(active==2 && !query_valid,"high epoch word is significant");tick();epochs[63:0]=64'h1_0000_0003;#1;
    ck(active==2 && !query_valid,"invalidated prior B stream cannot reactivate");
    query_slot=0;ready[1]=0;#1;ck(active==0 && !query_valid,"same-edge ready loss closes gate");
    tick();ready[1]=1;#1;ck(active==0,"A needs new authorization after ready loss");
    rst=0;tick();rst=1;install(0);send_word(1);#1;ck(fault && active==0 && !stream_ready,"out-of-sequence table must fail closed");
    $display("T004_PASS tb_cu_exec_tables checks=%0d",checks);$finish;
  end
endmodule
