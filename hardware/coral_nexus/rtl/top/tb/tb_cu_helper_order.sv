module tb_cu_helper_order;
  bit offer,sink,inbound,named;
  bit [63:0] backing; bit [31:0] start,n;
  bit [2:0] live, wr, mfe, known_b, known_r;
  logic [2:0][63:0] ob; logic [2:0][31:0] os,onum;
  wire safe,v,r;
  helper_mfe_order #(.SLOTS(3)) dut(.offer_i(offer),.sink_ready_i(sink),.inbound_i(inbound),
    .backing_known_i(named),.backing_i(backing),.start_i(start),.length_i(n),.live_i(live),
    .write_i(wr),.mfe_i(mfe),.backing_known_old_i(known_b),.interval_known_i(known_r),
    .backing_old_i(ob),.start_old_i(os),.length_old_i(onum),.safe_o(safe),.desc_valid_o(v),.desc_ready_o(r));
  byte storage[8]; int count, fires;
  task automatic evaluate(input bit expected,input string label_name);
    #1;
    if(safe!==expected || r!==(sink&&expected) || v!==(offer&&expected)) $fatal(1,"CU_ORDER_ASSERT %s",label_name);
    ++count;
    if(v && sink) begin ++fires; if(inbound && start<8) storage[start]=8'h62;end
  endtask
  initial begin
    storage[1]=8'h41; offer=1;sink=1;named=1;backing=9;live=1;known_b=1;known_r=1;ob[0]=9;
    os[0]=1;onum[0]=2;start=1;n=2;inbound=1;
    evaluate(0,"WAR");if(storage[1]!=8'h41) $fatal(1,"CU_ORDER_ASSERT older read lost its bytes");
    start=3;evaluate(1,"adjacent half-open inbound bypass while prior read live");
    known_r=0;evaluate(0,"older not yet resolved at DBus");ob[0]=10;evaluate(1,"proven other backing");
    known_b=0;evaluate(0,"unresolved backing could alias");known_b=1;known_r=1;ob[0]=9;start=1;
    inbound=0;evaluate(1,"independent core read/read");wr=1;evaluate(0,"RAW");inbound=1;evaluate(0,"WAW");
    wr=0;inbound=0;mfe=1;evaluate(0,"older MFE overlapping local leg until terminal");
    live=0;evaluate(1,"old obligation settled");live=4;known_b=4;known_r=4;ob[2]=9;os[2]=0;onum[2]=2;
    wr=4;evaluate(0,"scan includes final outstanding entry"); start=32'hfffffff0;n=16;os[2]=32'hfffffffe;
    onum[2]=2;evaluate(0,"nonwrapped end at 4GiB");start=16;n=16;evaluate(1,"disjoint high range");
    sink=0;evaluate(1,"eligible stalled sink");offer=0;sink=1;evaluate(1,"idle valid");
    if(fires!=5) $fatal(1,"CU_ORDER_ASSERT wrong number of descriptor handshakes: %0d",fires);
    $display("T004_PASS tb_cu_helper_order checks=%0d accepts=%0d",count,fires);$finish;
  end
endmodule
