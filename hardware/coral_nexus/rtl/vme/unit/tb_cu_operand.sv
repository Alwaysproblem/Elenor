// T009 unit boundary: drive MOVE / WAIT and vector returns, receive the real
// store's data at the RS interface. Consume and VMERT are stimulus, not PE work.
`timescale 1ns/1ps
module tb_cu_operand;
  bit clk, rst_n, serial, trace_on;
  bit [1:0] entry, cancel;
  bit [1:0][15:0] generation;
  bit [1:0][63:0] phase;
  bit [1:0][1:0][3:0] mapping;
  bit [1:0][31:0] consumed;
  bit offer, accepted, move_side;
  bit [5:0] move_block;
  wire allow, stall, fault, fill_ready, mac_ready, busy;
  wire [1:0] half_busy;
  wire [3:0] route, step;
  wire [511:0] a, b;

  typedef struct packed {
    logic ctx;
    logic [15:0] gen;
    logic [63:0] grant;
    logic [31:0] txn, seqno;
    logic [5:0] block_id;
    logic grp, side;
    logic [4:0] row;
    logic [255:0] data;
  } line_t;
  line_t response, fill, pending;
  bit vec_valid, vec_match;
  bit [31:0] vec_addr, seqno;
  bit mac_ctx, mac_group, consume, commit_valid;
  bit [5:0] mac_block;
  bit [15:0] mac_gen;
  bit [63:0] mac_phase, mac_tag, commit_tag;
  bit [31:0] mac_txn;

  // Both runs use identical input bytes. Only the group assignment and the
  // legal ordering of the transfers change. C2 reuses C0's two Frame halves.
  function automatic bit grp(input int id);
    return !serial && id == 1;
  endfunction
  function automatic logic [31:0] base(input int id, input bit side);
    return 32'h0001_0020 + (side ? 2048 : 0) + (id[0] ? 1024 : 0);
  endfunction
  function automatic logic [31:0] move_id(input int id, input bit side);
    return 32'h8000_0051 + 2*id + int'(side);
  endfunction
  function automatic logic [255:0] payload(input int id, input bit side, input int row);
    logic [31:0] key;
    for (int w=0; w<8; w++) begin
      key = {generation[1],id[5:0],side,row[4:0],w[2:0],1'b1};
      payload[w*32+:32] = (key * 32'h9e37_79b1) ^ 32'h7583_cf11;
    end
  endfunction
  wire [4:0] event_id = {move_block[3:0],move_side};
  wire move_group = grp(int'(move_block));
  cu_operand_ingress ingress (
    .clk, .rst_n, .live_i(2'b11), .entry_i(entry), .cancel_i(cancel), .stream_i(2'b10),
    .generation_i(generation), .phase_i(phase), .mapping_i(mapping),
    .offer_i(offer), .accepted_i(accepted), .ctx_i(1'b1), .slot_i(1'b1),
    .group_i(move_group), .side_i(move_side), .block_i(move_block),
    .move_txn_i(move_id(int'(move_block),move_side)), .base_i(base(int'(move_block),move_side)),
    .event_i(event_id), .consumed_i(consumed), .allow_o(allow),
    .vec_valid_i(vec_valid), .vec_ctx_i(response.ctx), .vec_match_i(vec_match),
    .vec_gen_i(response.gen), .vec_addr_i(vec_addr), .vec_seq_i(response.seqno),
    .vec_data_i(response.data), .stall_o(stall), .fault_o(fault), .busy_o(half_busy),
    .fill_route_o(route), .fill_ready_i(fill_ready), .fill_ctx_o(fill.ctx),
    .fill_gen_o(fill.gen), .fill_phase_o(fill.grant), .fill_txn_o(fill.txn),
    .fill_seq_o(fill.seqno), .fill_block_o(fill.block_id), .fill_group_o(fill.grp),
    .fill_side_o(fill.side), .fill_row_o(fill.row), .fill_data_o(fill.data)
  );
  cu_operand_store store (
    .clk, .rst_n, .flush_i(1'b0), .cancel_i(cancel), .stream_i(2'b10),
    .generation_i(generation), .phase_i(phase), .fill_valid_i(route[2]),
    .fill_ctx_i(fill.ctx), .fill_gen_i(fill.gen), .fill_phase_i(fill.grant),
    .fill_txn_i(fill.txn), .fill_seq_i(fill.seqno), .fill_block_i(fill.block_id),
    .fill_group_i(fill.grp), .fill_side_i(fill.side), .fill_row_i(fill.row),
    .fill_data_i(fill.data), .fill_ready_o(fill_ready),
    .mac_ctx_i(mac_ctx), .mac_gen_i(mac_gen), .mac_phase_i(mac_phase),
    .mac_group_i(mac_group), .mac_block_i(mac_block), .mac_txn_i(mac_txn),
    .mac_tag_i(mac_tag), .consume_i(consume), .commit_valid_i(commit_valid),
    .commit_tag_i(commit_tag), .mac_ready_o(mac_ready), .a_o(a), .b_o(b),
    .step_o(step), .busy_o(busy)
  );

  int cycle, k, half_stalls, group_stalls, port_stalls;
  bit expect_fault, expect_fill, missing, foreign, check_data, last_pending;
  bit block_refill, staged;
  bit [2:0] word_idx;
  bit [1:0] releasing;
  always #5 clk = !clk;
  task automatic tick; @(negedge clk); endtask
  task automatic ck(input logic ok, input string msg);
    if (ok !== 1'b1)
      $fatal(1,"T009_ASSERT %s cycle=%0d block=%0d k=%0d seq=%0d",msg,cycle,mac_block,k,seqno);
  endtask

  // The expected write schedule starts at a successful vector transfer, not
  // at an internal DUT valid bit. No line may bypass staging or retire twice.
  always @(posedge clk) begin : monitor
    cycle++;
    if (cycle > 20000) $fatal(1,"watchdog");
    if (!rst_n) begin
      staged = 0;
    end else begin
      if (offer) begin
        ck(allow == accepted, "HALFREGION_SINGLE_RELEASE");
        if (!allow) half_stalls++;
        else if (trace_on)
          $display("T009 %0d %0d S %0d %0d %0d",serial,cycle,move_block,move_group,move_side);
      end
      ck(fault == expect_fault, "response status");
      if (expect_fill) begin
        ck(route == 4'b0100 && fill == response && stall == !fill_ready, "fill identity");
        if (block_refill) begin
          ck(stall && busy, "REFILL_BEFORE_LAST_CONSUME");
          group_stalls++;
        end else if (stall) port_stalls++;
      end else ck(!stall && route == 0, "unexpected fill");
      if (missing) ck(!mac_ready, "TAG_ON_SUBMIT");
      if (foreign) ck(!mac_ready, "foreign MAC");
      if (check_data || last_pending) begin
        ck(mac_ready == !last_pending && step == k[3:0], "consumer cursor");
        ck(a == {payload(int'(mac_block),0,2*k+1),payload(int'(mac_block),0,2*k)} &&
           b == {payload(int'(mac_block),1,2*k+1),payload(int'(mac_block),1,2*k)}, "A/B payload");
      end
      ck(store.consume_fire == consume && store.release_fire == releasing, "consumer settlement");
      if (cancel[1]) staged = 0;
      if (staged && consume) ck(store.write_fire, "SERIALIZE_PRELOAD");
      ck(store.l_fire == staged && store.write_fire == staged, "LSOURCE_L1_RESPONSE");
      if (staged) begin
        ck(!fill_ready && store.l_ctx == pending.ctx && store.l_gen == pending.gen &&
           store.l_phase == pending.grant && store.l_block == pending.block_id &&
           store.l_group == pending.grp && store.l_side == pending.side &&
           store.l_txn == pending.txn && store.l_seq == pending.seqno &&
           store.l_row == pending.row && store.l_word == word_idx &&
           store.l_data == pending.data[word_idx*32+:32], "word address or data");
        if (trace_on)
          $display("T009 %0d %0d L %0d %0d %0d %0d %0d %08x",serial,cycle,store.l_block,
                   store.l_group,store.l_side,store.l_row,store.l_word,store.l_data);
        staged = word_idx != 7;
        word_idx++;
      end
      if (expect_fill && !stall) begin
        if (trace_on)
          $display("T009 %0d %0d F %0d %0d %0d %0d %0d %064x",serial,cycle,fill.block_id,
                   fill.grp,fill.side,fill.row,ingress.half_release,fill.data);
        pending = response;
        staged = 1;
        word_idx = 0;
      end
      if (trace_on && store.consume_fire)
        $display("T009 %0d %0d C %0d %0d %0d %0128x %0128x",serial,cycle,mac_block,mac_group,step,a,b);
      if (trace_on && |store.release_fire)
        $display("T009 %0d %0d R %0d %0d",serial,cycle,mac_block,mac_group);
    end
  end

  task automatic propose(input int id, input bit side);
    move_block = id[5:0]; move_side = side; offer = 1;
  endtask
  task automatic submit;
    accepted = 1; tick(); accepted = 0; offer = 0;
  endtask
  task automatic wait_success;
    tick(); consumed[1][event_id] = 1; tick();
  endtask
  task automatic move(input int id, input bit side);
    propose(id,side); submit(); wait_success();
  endtask
  task automatic present(input int id, input bit side, input int row);
    seqno++;
    response = '{1'b1,generation[1],phase[1],move_id(id,side),seqno,id[5:0],
                 grp(id),side,row[4:0],payload(id,side,row)};
    vec_addr = base(id,side) + 32*row;
    vec_valid = 1; vec_match = 1; expect_fill = 1;
  endtask
  task automatic transfer;
    #1;
    while (stall) tick();
    tick(); vec_valid = 0; expect_fill = 0;
  endtask
  task automatic load(input int id, input int index);
    present(id,index[0],index/2); transfer();
  endtask
  task automatic reject_line;
    expect_fault = 1; expect_fill = 0; tick();
    vec_valid = 0; expect_fault = 0;
  endtask
  task automatic select_step(input int id, input int n);
    mac_ctx = 1; mac_block = id[5:0]; mac_group = grp(id);
    mac_gen = generation[1]; mac_phase = phase[1]; mac_txn = 32'h9000_0111 + id;
    mac_tag = {generation[1],16'hcafe,id[5:0],22'h125,n[3:0]}; k = n;
  endtask
  task automatic take(input int id, input int n);
    select_step(id,n); check_data = 1;
    if (block_refill) repeat (7) tick();
    consume = 1; tick(); consume = 0; check_data = 0;
    last_pending = n == 15;
    if (last_pending) begin
      // Wrong return, then a quiet interval. No refill on the commit edge either.
      commit_valid = 1; commit_tag = mac_tag ^ 64'h8000_0000_0000_0000; tick();
      commit_valid = 0; repeat (5) tick();
      releasing[mac_group] = 1;
    end
    commit_valid = 1; commit_tag = mac_tag; tick();
    commit_valid = 0; releasing = 0; last_pending = 0;
  endtask

  initial begin
    generation = {16'h052c,16'h3141}; seqno = 32'h8000_1234;
    mapping[1][0] = 4'b0001; mapping[1][1] = 4'b0100;
    tick(); rst_n = 1; phase[1] = 64'h7000_0001;
    move(0,0); load(0,0); repeat (3) tick();
    // Cancel in the middle of a row with a second return at the interface.
    present(0,0,1); expect_fill = 0; cancel = 2; tick();
    vec_valid = 0; cancel = 0;
    ck(!busy && half_busy == 0, "cancel left live state");
    generation[1] ^= 16'h8000; phase[1] = 0; consumed = 0; entry = 2; tick(); entry = 0;

    trace_on = 1;
    propose(0,0); submit();  // submitted before the physical grant
    phase[1] = 64'h8000_0000_7000_0001;
    present(0,0,0); reject_line();  // no W6 WAIT success yet
    wait_success();
    present(0,0,0); response.gen ^= 16'h8000; reject_line();
    present(0,0,0); vec_match = 0; reject_line();
    present(0,0,0); vec_addr++; reject_line();
    move(0,1); move(1,0); move(1,1);
    select_step(0,0); missing = 1;
    load(0,0);
    // Keep the next offer asserted through 31 more distinct A reads,
    // including the backpressured last one. A repeated row cannot help.
    propose(2,0);
    present(0,0,0); reject_line();
    mapping[1][1] = 4'b0010; present(0,0,1); reject_line(); mapping[1][1] = 4'b0100;
    load(0,2); load(0,1); repeat (8) tick();
    // A0, A1, B0 complete. A B1 response alone is not a ready K pair.
    load(0,3); repeat (8) tick(); missing = 0;
    check_data = 1; cancel = 1; tick(); cancel = 0; check_data = 0;
    foreign = 1;
    mac_gen ^= 16'h8000; tick(); mac_gen = generation[1];
    mac_phase[63] = !mac_phase[63]; tick(); mac_phase = phase[1];
    mac_ctx = 0; tick(); mac_ctx = 1;
    mac_group = 1; tick(); mac_group = 0;
    mac_block = 2; tick(); mac_block = 0; foreign = 0;

    // Keep two whole 2048 B groups live before reading either. Independent
    // permutations cross sides, K pairs and groups, leaving A31/B31 last.
    for (int i=0; i<64; i++) begin
      load(1,(19*i)%64);
      if (i<58) load(0,4+(13*i)%58);
    end
    load(0,62); submit(); wait_success();
    propose(2,1); repeat (2) tick(); load(0,63); submit(); wait_success();
    repeat (8) tick();
    for (int n=0; n<15; n++) take(0,n);
    // The L1 halves are reusable; their old operand group is not. Hold a
    // competing write to the actual last pair through consumption and VMERT.
    present(2,0,30); block_refill = 1; take(0,15); block_refill = 0; transfer();
    for (int i=0; i<64; i++) begin
      if (i>0) load(2,(60+37*i)%64);
      if (i<16) take(1,i);
    end
    repeat (8) tick();
    for (int n=0; n<16; n++) take(2,n);
    ck(!busy && half_busy == 0 && !staged, "dual residual");
    ck(half_stalls>0 && group_stalls>0 && port_stalls>0, "missing backpressure");
    $display("T009_STALL half=%0d group=%0d staging=%0d",half_stalls,group_stalls,port_stalls);

    // Single-group scheduling control on the very same two-group instance.
    serial = 1; entry = 2; consumed = 0; phase[1]++; tick(); entry = 0;
    for (int id=0; id<3; id++) begin
      move(id,0); move(id,1);
      for (int i=0; i<64; i++) load(id,(60+37*i)%64);
      repeat (8) tick();
      for (int n=0; n<16; n++) take(id,n);
      ck(!busy && half_busy == 0 && !staged, "serial residual");
    end
    $display("T009_PASS tb_cu_operand cycles=%0d",cycle);
    $finish;
  end
endmodule
