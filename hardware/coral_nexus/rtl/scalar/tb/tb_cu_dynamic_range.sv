module tb_cu_dynamic_range;
  bit clk; always #5 clk=~clk;
  bit rst,kill,life,change,stage,submit,other,ok,dyn,inbound,match_binding,rd,wr,order_ok,credit,ready;
  bit [3:0] field; bit [4:0] ev; bit [31:0] val,lb,fb,span,frame;
  bit [32:0] extent;
  wire offer,taken,fault,fire; wire [31:0] ext,loc,n;
  int checks,accepted;
  always @(posedge clk) if (fire) ++accepted;
  cu_move_submit dut(.clk_i(clk),.reset_ni(rst),.kill_i(kill),.context_live_i(life),.owner_changed_i(change),
    .stage_valid_i(stage),.stage_field_i(field),.rs1_i(val),.submit_valid_i(submit),.other_submit_fire_i(other),
    .action_ok_i(ok),.dynamic_i(dyn),.inbound_i(inbound),.event_i(ev),.l2_base_i(lb),.frame_base_i(fb),
    .span_i(span),.binding_match_i(match_binding),.readable_i(rd),.writable_i(wr),.binding_bytes_i(extent),
    .frame_bytes_i(frame),.order_ok_i(order_ok),.credit_i(credit),.desc_ready_i(ready),.desc_valid_o(offer),
    .instr_ready_o(taken),.fault_o(fault),.fire_o(fire),.l2_offset_o(ext),.frame_offset_o(loc),.length_o(n));
  task automatic tick; @(posedge clk); @(negedge clk); endtask
  task automatic check(input bit q,input string msg); if (!q) $fatal(1,"CU_RANGE_ASSERT %s",msg); ++checks; endtask
  task automatic put(input bit [3:0] f,input bit [31:0] v);
    stage=1;field=f;val=v; #1; check(taken && !offer && !fault,"stage is private");tick(); stage=0;
  endtask
  task automatic args4(input bit [31:0] l,input bit [31:0] f,input bit [31:0] len,input bit [31:0] token);
    put(1,l);put(2,f);put(4,len);put(8,token);
  endtask
  task automatic refuse(input string why);
    int prev; prev=accepted; submit=1;#1;check(taken && fault && !offer && !fire,why);tick();submit=0;
    check(accepted==prev,"refused submission had an external acceptance");
  endtask
  initial begin
    tick();rst=1;life=1;ok=1;match_binding=1;rd=1;inbound=1;frame=1024;ev=3;
    lb=32'hffffffe0; fb=96;span=32;extent=33'h1_0000_0000;
    submit=1;#1;check(!taken && !offer && !fault,"valid static waiting on credit");
    credit=1;order_ok=1;#1;check(offer && !taken && !fire,"backpressure");
    ready=1;#1;check(fire && ext==lb && loc==fb && n==32,"exact 4GiB endpoint");tick();submit=0;
    span=34;ready=0;credit=0;order_ok=0;refuse("sealed range wraps above 4GiB");span=32;
    dyn=1;refuse("nothing staged");args4(32'hfffffff0,112,16,3);submit=1;order_ok=1;credit=1;#1;
    check(offer && !taken && ext==32'hfffffff0 && loc==112 && n==16,"dynamic second half, stalled");
    tick();#1;check(offer && !fire && ext==32'hfffffff0 && loc==112 && n==16,"held presentation");
    ready=1;#1;check(fire,"single dynamic handshake");tick();submit=0;refuse("must restage after acceptance");
    credit=0;ready=0;order_ok=0;
    args4(32'hfffffff0,112,18,3);refuse("upper end past capability/extent");
    args4(32'hfffffff0,94,16,3);refuse("below Frame half");
    args4(32'hfffffff0,111,16,3);refuse("BF16 unaligned");
    args4(32'hfffffff0,112,0,3);refuse("zero length");
    args4(32'hfffffff0,112,16,32'h80000003);refuse("token high bits");
    args4(32'hfffffff0,112,16,3);change=1;tick();change=0;refuse("epoch change clears private params");
    args4(32'hfffffff0,112,16,3);other=1;tick();other=0;refuse("phase/chain submit consumes stages");
    dyn=0;inbound=0;refuse("outbound on read-only binding");wr=1;match_binding=0;refuse("old binding generation");
    match_binding=1;frame=120;refuse("installed Frame too small");frame=1024;
    kill=1;credit=1;order_ok=1;ready=1;submit=1;#1;check(!offer && !taken && !fault,"cancel wins");tick();
    check(accepted==2,"accepted descriptor count");$display("T004_PASS tb_cu_dynamic_range checks=%0d accepted=%0d",checks,accepted);$finish;
  end
endmodule
