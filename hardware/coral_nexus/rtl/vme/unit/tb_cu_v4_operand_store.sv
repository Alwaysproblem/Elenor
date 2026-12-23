// V4-12 standalone directed Verilator TB for production cu_v4_operand_store +
// cu_v4_operand_group_gate + cu_operand_gate.
// Verifies independent first_group rotation (0->1->0 & inverted 1->0->1), early C2
// preload without AM allocation, last-consumer + final-VMERT + zero-other-refs
// release discipline, 4-lane MAC first_group & scoreboard latching, duplicate slice
// / closed-slice replay fault, cancel fence + fresh recovery, and long-K order.
`timescale 1ns/1ps
module tb_cu_v4_operand_store;
  import cu_r5_slice_pkg::*;

  logic clk = 1'b0;
  always #5 clk = ~clk;

  logic rst_n, flush_i;
  logic [1:0][15:0] generation_i;
  logic [1:0][9:0] first_group_i;
  supply_t supply_i;
  logic rs_mac_i;
  logic [63:0] rs_tag_i;
  logic [2:0] rs_tk_i;
  logic [31:0] rs_txn_i;
  logic consume_i, commit_valid_i;
  logic [63:0] commit_tag_i;
  logic fill_ready_o, busy_o, fault_o, mac_ready_o, preload_o;
  logic [511:0] a_o, b_o;

  cu_v4_operand_store #(.INSTANCE(0), .CHECK_TXN(1'b1)) dut (
    .clk, .rst_n, .flush_i,
    .generation_i, .first_group_i,
    .supply_i,
    .rs_mac_i, .rs_tag_i, .rs_tk_i, .rs_txn_i,
    .consume_i, .commit_valid_i, .commit_tag_i,
    .fill_ready_o, .busy_o, .fault_o, .mac_ready_o, .preload_o,
    .chain_busy_o(), .supply_filled_o(),
    .a_o, .b_o
  );

  task automatic ck(input logic cond, input string msg);
    if (!cond) begin
      $fatal(1, "V4_12_ASSERT %s", msg);
    end
  endtask

  function automatic logic [63:0] make_tag(
    input logic ctx, input logic [15:0] gen, input logic [43:0] seq_id
  );
    return {3'b000, gen, seq_id, ctx};
  endfunction

  function automatic logic [255:0] row_pat(input logic [31:0] seed);
    logic [255:0] v;
    for (int w = 0; w < 8; w++) v[w*32 +: 32] = seed + 32'(w);
    return v;
  endfunction

  task automatic step_clk();
    @(posedge clk);
    #1;
  endtask

  task automatic clear_inputs();
    supply_i.fill = '0;
    for (int l = 0; l < 4; l++) supply_i.mac[l] = '0;
    rs_mac_i = 1'b0;
    rs_tag_i = 64'd0;
    rs_tk_i = 3'd2;
    rs_txn_i = 32'd0;
    consume_i = 1'b0;
    commit_valid_i = 1'b0;
    commit_tag_i = 64'd0;
  endtask

  // Offer a 32-byte row fill, wait until accepted, then drain its 8 word-write cycles.
  task automatic send_fill_row(
    input logic ctx, input logic [15:0] gen, input logic [63:0] phase,
    input logic [63:0] inc, input logic [31:0] sidx, input logic [5:0] blk,
    input logic [5:0] rows, input logic side, input logic [4:0] row_idx,
    input logic [31:0] txn, input logic [255:0] payload,
    input logic expect_group, input string tag_prefix
  );
    int waits;
    supply_i.fill = '{
      route: 4'b0001,
      ctx: ctx,
      gen: gen,
      fragment: '{phase: phase, incarnation: inc, slice_index: sidx,
                  block_id: blk, slot: 1'b0, rows: rows},
      txn: txn,
      seq: 32'd1 + {27'd0, row_idx},
      side: side,
      row_index: row_idx,
      bytes: 6'd32,
      data: payload
    };
    #1;
    waits = 0;
    while (!fill_ready_o && waits < 20) begin
      ck(!fault_o, {tag_prefix, " unexpected fault while waiting fill_ready"});
      step_clk();
      waits++;
    end
    ck(fill_ready_o && !fault_o, {tag_prefix, " fill_ready_o not asserted"});
    ck(dut.fill_group_i === expect_group, {tag_prefix, " fill_group_i mismatch"});
    step_clk();
    supply_i.fill = '0;
    #1;
    // Wait 8 write cycles for the staged 32B row to commit into group RAM.
    for (int w = 0; w < 8; w++) begin
      ck(!fault_o, {tag_prefix, " fault during staged write"});
      ck(dut.l_group === expect_group, {tag_prefix, " l_group mismatch during write"});
      step_clk();
    end
  endtask

  task automatic insert_mac(
    input int lane, input logic [63:0] tag, input logic [63:0] phase,
    input logic [63:0] inc, input logic [31:0] sidx, input logic [5:0] blk,
    input logic [5:0] rows, input logic [31:0] txn, input logic [4:0] row_idx,
    input logic tk2
  );
    supply_i.mac[lane] = '{
      route: 4'b0001,
      preload: 1'b1,
      tag: tag,
      fragment: '{phase: phase, incarnation: inc, slice_index: sidx,
                  block_id: blk, slot: 1'b0, rows: rows},
      txn: txn,
      row_index: row_idx,
      tk2: tk2
    };
  endtask

  task automatic consume_mac(
    input logic [63:0] tag, input logic [2:0] tk, input logic [31:0] txn,
    input logic expect_group, input logic [511:0] exp_a, input logic [511:0] exp_b,
    input string tag_prefix
  );
    rs_mac_i = 1'b1;
    rs_tag_i = tag;
    rs_tk_i = tk;
    rs_txn_i = txn;
    #1;
    ck(preload_o && mac_ready_o && !fault_o, {tag_prefix, " mac_ready_o not asserted"});
    ck(dut.mac_group_i === expect_group, {tag_prefix, " mac_group_i mismatch"});
    ck(a_o === exp_a && b_o === exp_b, {tag_prefix, " a_o/b_o operand data mismatch"});
    consume_i = 1'b1;
    step_clk();
    consume_i = 1'b0;
    rs_mac_i = 1'b0;
    #1;
  endtask

  task automatic commit_mac(input logic [63:0] tag, input string tag_prefix);
    commit_valid_i = 1'b1;
    commit_tag_i = tag;
    #1;
    ck(!fault_o, {tag_prefix, " commit fault"});
    step_clk();
    commit_valid_i = 1'b0;
    commit_tag_i = 64'd0;
    #1;
  endtask

  initial begin
    logic [63:0] ph;
    logic [63:0] t0_0, t0_1, t1_0, t2_0, t3_0, t3_1, t4_0, t5_0;
    logic [63:0] tlk_a, tlk_b;
    logic [31:0] g0_gen_c0, g1_gen_c3;

    rst_n = 1'b0;
    flush_i = 1'b0;
    generation_i = '{16'h0002, 16'h0001};
    // Chain 0: fg=0, Chain 1: fg=1, Chain 2: fg=0 (0->1->0)
    // Chain 3: fg=1, Chain 4: fg=0, Chain 5: fg=1 (1->0->1)
    // Chain 6: fg=0 (long-K legacy), Chain 7: fg=1 (long-K inverted)
    first_group_i = '0;
    first_group_i[0] = 10'b00_1010_1010; // b1=1, b3=1, b5=1, b7=1; b0=0, b2=0, b4=0, b6=0
    supply_i = '0;
    clear_inputs();
    repeat (3) step_clk();
    rst_n = 1'b1;
    step_clk();

    ph = 64'h0000_0000_0000_0100;
    supply_i.stream[0] = 1'b1;
    supply_i.phase[0] = ph;
    step_clk();

    // =========================================================================
    // T1: 0->1->0 (C0 G0 -> C1 G1 -> C2 G0), delayed final VMERT, other_refs,
    //     and early C2 preload into G0 while C1 is live in G1!
    // =========================================================================
    // Fill C0 (blk=0, fg=0, slice=0 -> G0, 4 rows -> 2 TK2 steps).
    for (int r = 0; r < 4; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd0, 6'd4, 1'b0, 5'(r), 32'h10,
                    row_pat(32'hA000 + 32'(r)*16), 1'b0, "fg_rot: C0 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd0, 6'd4, 1'b1, 5'(r), 32'h11,
                    row_pat(32'hB000 + 32'(r)*16), 1'b0, "fg_rot: C0 B");
    end
    ck(dut.live_q == 2'b01, "fg_rot: C0 must occupy G0 only");
    g0_gen_c0 = dut.group_gen_q[0];

    // Concurrently fill C1 (blk=1, fg=1, slice=0 -> G1, 2 rows -> 1 TK2 step) while C0 is live on G0!
    for (int r = 0; r < 2; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd1, 6'd2, 1'b0, 5'(r), 32'h20,
                    row_pat(32'hA100 + 32'(r)*16), 1'b1, "fg_rot: C1 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd1, 6'd2, 1'b1, 5'(r), 32'h21,
                    row_pat(32'hB100 + 32'(r)*16), 1'b1, "fg_rot: C1 B");
    end
    ck(dut.live_q == 2'b11, "fg_rot: C0(G0) and C1(G1) must coexist live");

    // Settle C0's 2 MAC steps + C1's 1 MAC step into sb_q.
    t0_0 = make_tag(1'b0, 16'h0001, 44'd1);
    t0_1 = make_tag(1'b0, 16'h0001, 44'd2);
    t1_0 = make_tag(1'b0, 16'h0001, 44'd3);
    insert_mac(0, t0_0, ph, 64'd1, 32'd0, 6'd0, 6'd4, 32'h100, 5'd0, 1'b1);
    insert_mac(1, t0_1, ph, 64'd1, 32'd0, 6'd0, 6'd4, 32'h100, 5'd2, 1'b1);
    insert_mac(2, t1_0, ph, 64'd1, 32'd0, 6'd1, 6'd2, 32'h101, 5'd0, 1'b1);
    #1;
    ck(!fault_o, "fg_rot: MAC insert must not fault");
    step_clk();
    for (int l = 0; l < 4; l++) supply_i.mac[l] = '0;

    // Consume C0 step 0 (rows 0..1) -> still NOT last_pending; offer C2 -> must stall!
    consume_mac(t0_0, 3'd2, 32'h100, 1'b0,
                {row_pat(32'hA010), row_pat(32'hA000)},
                {row_pat(32'hB010), row_pat(32'hB000)}, "fg_rot: C0 step0");
    // Consume C0 step 1 (rows 2..3) -> last_pending_q[0] == 1, NO VMERT yet!
    consume_mac(t0_1, 3'd2, 32'h100, 1'b0,
                {row_pat(32'hA030), row_pat(32'hA020)},
                {row_pat(32'hB030), row_pat(32'hB020)}, "fg_rot: C0 step1");
    ck(dut.last_pending_q[0] && dut.live_q[0], "vmert_hold: C0 must remain live before VMERT");

    // Offer early C2 (blk=2, fg=0, slice=0 -> G0) BEFORE C0's VMERT -> MUST stall cleanly!
    supply_i.fill = '{
      route: 4'b0001, ctx: 1'b0, gen: 16'h0001,
      fragment: '{phase: ph, incarnation: 64'd1, slice_index: 32'd0, block_id: 6'd2, slot: 1'b0, rows: 6'd2},
      txn: 32'h30, seq: 32'd1, side: 1'b0, row_index: 5'd0, bytes: 6'd32, data: row_pat(32'hA200)
    };
    #1;
    ck(!fill_ready_o && !fault_o, "vmert_hold: C2 must stall on G0 before C0 final VMERT");
    step_clk();

    // T1c: Out-of-order VMERT: commit FINAL tag t0_1 while earlier tag t0_0 is STILL in flight!
    // other_refs[0] MUST block release of G0!
    commit_valid_i = 1'b1;
    commit_tag_i = t0_1;
    #1;
    ck(!dut.release_fire[0] && !fill_ready_o && !fault_o,
       "other_refs: final VMERT with earlier tag still live must NOT release G0");
    step_clk();
    commit_valid_i = 1'b0;
    #1;
    ck(dut.live_q[0] && !fill_ready_o, "other_refs: G0 must stay live while t0_0 unreturned");

    // Now commit earlier tag t0_0 -> other_refs[0] drops to 0, final_seen_q[0]==1 -> G0 releases!
    commit_valid_i = 1'b1;
    commit_tag_i = t0_0;
    #1;
    ck(dut.release_fire[0] && !fault_o, "other_refs: G0 must release once last ref commits");
    step_clk();
    commit_valid_i = 1'b0;
    supply_i.fill = '0;
    #1;
    ck(dut.live_q == 2'b10, "fg_rot: G0 freed while C1 stays live on G1");

    // Early C2 preload into G0 NOW succeeds while C1 is STILL live on G1 (before C2 MAC/AM open)!
    for (int r = 0; r < 2; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd2, 6'd2, 1'b0, 5'(r), 32'h30,
                    row_pat(32'hA200 + 32'(r)*16), 1'b0, "fg_rot: C2 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd2, 6'd2, 1'b1, 5'(r), 32'h31,
                    row_pat(32'hB200 + 32'(r)*16), 1'b0, "fg_rot: C2 B");
    end
    ck(dut.live_q == 2'b11 && dut.group_gen_q[0] == g0_gen_c0 + 32'd1,
       "fg_rot: C2 must increment group_gen on G0 while C1 stays live on G1");

    // Consume & commit C1 on G1, then settle/consume/commit C2 on G0.
    consume_mac(t1_0, 3'd2, 32'h101, 1'b1,
                {row_pat(32'hA110), row_pat(32'hA100)},
                {row_pat(32'hB110), row_pat(32'hB100)}, "fg_rot: C1 step0");
    commit_mac(t1_0, "fg_rot: C1 commit");
    t2_0 = make_tag(1'b0, 16'h0001, 44'd4);
    insert_mac(0, t2_0, ph, 64'd1, 32'd0, 6'd2, 6'd2, 32'h102, 5'd0, 1'b1);
    step_clk();
    supply_i.mac[0] = '0;
    consume_mac(t2_0, 3'd2, 32'h102, 1'b0,
                {row_pat(32'hA210), row_pat(32'hA200)},
                {row_pat(32'hB210), row_pat(32'hB200)}, "fg_rot: C2 step0");
    commit_mac(t2_0, "fg_rot: C2 commit");
    ck(!busy_o, "fg_rot: store must be idle after 0->1->0 completes");

    // =========================================================================
    // T2: Inverted 1->0->1 (C3 G1 -> C4 G0 -> C5 G1) + delayed VMERT on G1!
    // =========================================================================
    for (int r = 0; r < 2; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd3, 6'd2, 1'b0, 5'(r), 32'h40,
                    row_pat(32'hA300 + 32'(r)*16), 1'b1, "inv_rot: C3 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd3, 6'd2, 1'b1, 5'(r), 32'h41,
                    row_pat(32'hB300 + 32'(r)*16), 1'b1, "inv_rot: C3 B");
    end
    ck(dut.live_q == 2'b10, "inv_rot: C3(fg=1) must occupy G1 only");
    g1_gen_c3 = dut.group_gen_q[1];

    // Before C3 releases G1, C5 (blk=5, fg=1 -> G1) MUST stall on G1 (kills wrong internal mux!).
    supply_i.fill = '{
      route: 4'b0001, ctx: 1'b0, gen: 16'h0001,
      fragment: '{phase: ph, incarnation: 64'd1, slice_index: 32'd0, block_id: 6'd5, slot: 1'b0, rows: 6'd2},
      txn: 32'h60, seq: 32'd1, side: 1'b0, row_index: 5'd0, bytes: 6'd32, data: row_pat(32'hA500)
    };
    #1;
    ck(!fill_ready_o && !fault_o, "inv_rot: C5(fg=1) must stall while C3(fg=1) owns G1");
    supply_i.fill = '0;
    step_clk();

    // Concurrently fill C4 (blk=4, fg=0 -> G0) while C3 is live in G1!
    for (int r = 0; r < 2; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd4, 6'd2, 1'b0, 5'(r), 32'h50,
                    row_pat(32'hA400 + 32'(r)*16), 1'b0, "inv_rot: C4 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd4, 6'd2, 1'b1, 5'(r), 32'h51,
                    row_pat(32'hB400 + 32'(r)*16), 1'b0, "inv_rot: C4 B");
    end
    ck(dut.live_q == 2'b11, "inv_rot: C3(G1) and C4(G0) must coexist");

    t3_0 = make_tag(1'b0, 16'h0001, 44'd10);
    t4_0 = make_tag(1'b0, 16'h0001, 44'd11);
    insert_mac(0, t3_0, ph, 64'd1, 32'd0, 6'd3, 6'd2, 32'h103, 5'd0, 1'b1);
    insert_mac(1, t4_0, ph, 64'd1, 32'd0, 6'd4, 6'd2, 32'h104, 5'd0, 1'b1);
    step_clk();
    supply_i.mac[0] = '0;
    supply_i.mac[1] = '0;
    consume_mac(t3_0, 3'd2, 32'h103, 1'b1,
                {row_pat(32'hA310), row_pat(32'hA300)},
                {row_pat(32'hB310), row_pat(32'hB300)}, "inv_rot: C3 step0");
    commit_mac(t3_0, "inv_rot: C3 commit");
    ck(dut.live_q == 2'b01, "inv_rot: G1 freed while C4 stays live on G0");

    // Early C5 (blk=5, fg=1 -> G1) preloads into G1 while C4 is live on G0!
    for (int r = 0; r < 2; r++) begin
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd5, 6'd2, 1'b0, 5'(r), 32'h60,
                    row_pat(32'hA500 + 32'(r)*16), 1'b1, "inv_rot: C5 A");
      send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd5, 6'd2, 1'b1, 5'(r), 32'h61,
                    row_pat(32'hB500 + 32'(r)*16), 1'b1, "inv_rot: C5 B");
    end
    ck(dut.live_q == 2'b11 && dut.group_gen_q[1] == g1_gen_c3 + 32'd1,
       "inv_rot: C5 must increment group_gen on G1");

    // T4 (sb_latch): Settle C5 (fg=1) into sb_q, then flip first_group_i[0][5] -> 0 and
    // verify RS head still consumes C5 from latched G1!
    t5_0 = make_tag(1'b0, 16'h0001, 44'd12);
    insert_mac(0, t5_0, ph, 64'd1, 32'd0, 6'd5, 6'd2, 32'h105, 5'd0, 1'b1);
    step_clk();
    supply_i.mac[0] = '0;
    consume_mac(t4_0, 3'd2, 32'h104, 1'b0,
                {row_pat(32'hA410), row_pat(32'hA400)},
                {row_pat(32'hB410), row_pat(32'hB400)}, "inv_rot: C4 step0");
    commit_mac(t4_0, "inv_rot: C4 commit");

    first_group_i[0][5] = 1'b0;
    #1;
    consume_mac(t5_0, 3'd2, 32'h105, 1'b1,
                {row_pat(32'hA510), row_pat(32'hA500)},
                {row_pat(32'hB510), row_pat(32'hB500)}, "sb_latch: C5 must use latched fg=1");
    commit_mac(t5_0, "sb_latch: C5 commit");
    first_group_i[0][5] = 1'b1;

    // =========================================================================
    // T3 (mac_lanes): Lane 3 replay on closed G1 slice of C3 (fg=1, slice=0) MUST fault!
    // =========================================================================
    t3_1 = make_tag(1'b0, 16'h0001, 44'd20);
    insert_mac(3, t3_1, ph, 64'd1, 32'd0, 6'd3, 6'd2, 32'h103, 5'd0, 1'b1);
    #1;
    ck(fault_o, "mac_lanes: lane 3 replay on closed fg=1 slice must fault");
    supply_i.mac[3] = '0;
    step_clk();
    ck(!fault_o, "mac_lanes: fault clears after invalid offer removed");

    // =========================================================================
    // T5 (dup_slice): Closed-slice replay & live duplicate row on fg=1 MUST fault!
    // =========================================================================
    supply_i.fill = '{
      route: 4'b0001, ctx: 1'b0, gen: 16'h0001,
      fragment: '{phase: ph, incarnation: 64'd1, slice_index: 32'd0, block_id: 6'd3, slot: 1'b0, rows: 6'd2},
      txn: 32'h40, seq: 32'd9, side: 1'b0, row_index: 5'd0, bytes: 6'd32, data: row_pat(32'hDEAD)
    };
    #1;
    ck(fault_o && !fill_ready_o, "dup_slice: closed fg=1 slice replay must fault");
    supply_i.fill = '0;
    step_clk();

    // =========================================================================
    // T7 (long_k): Legacy long-K (b=6, fg=0: 0->1->0->1) & Inverted long-K (b=7, fg=1: 1->0->1->0)
    // =========================================================================
    for (int s = 0; s < 4; s++) begin
      logic exp_g;
      exp_g = 1'(s & 1);
      for (int r = 0; r < 2; r++) begin
        send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'(s), 6'd6, 6'd2, 1'b0, 5'(r), 32'h70,
                      row_pat(32'hC000 + 32'(s)*64 + 32'(r)*16), exp_g, "long_k: legacy A");
        send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'(s), 6'd6, 6'd2, 1'b1, 5'(r), 32'h71,
                      row_pat(32'hD000 + 32'(s)*64 + 32'(r)*16), exp_g, "long_k: legacy B");
      end
      tlk_a = make_tag(1'b0, 16'h0001, 44'(30 + s));
      insert_mac(0, tlk_a, ph, 64'd1, 32'(s), 6'd6, 6'd2, 32'h106, 5'd0, 1'b1);
      step_clk();
      supply_i.mac[0] = '0;
      consume_mac(tlk_a, 3'd2, 32'h106, exp_g,
                  {row_pat(32'hC010 + 32'(s)*64), row_pat(32'hC000 + 32'(s)*64)},
                  {row_pat(32'hD010 + 32'(s)*64), row_pat(32'hD000 + 32'(s)*64)}, "long_k: legacy mac");
      commit_mac(tlk_a, "long_k: legacy commit");
    end
    for (int s = 0; s < 4; s++) begin
      logic exp_g;
      exp_g = 1'((1 + s) & 1);
      for (int r = 0; r < 2; r++) begin
        send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'(s), 6'd7, 6'd2, 1'b0, 5'(r), 32'h80,
                      row_pat(32'hE000 + 32'(s)*64 + 32'(r)*16), exp_g, "long_k: inv A");
        send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'(s), 6'd7, 6'd2, 1'b1, 5'(r), 32'h81,
                      row_pat(32'hF000 + 32'(s)*64 + 32'(r)*16), exp_g, "long_k: inv B");
      end
      // Live duplicate row test on first slice of inverted long-K!
      if (s == 0) begin
        supply_i.fill = '{
          route: 4'b0001, ctx: 1'b0, gen: 16'h0001,
          fragment: '{phase: ph, incarnation: 64'd1, slice_index: 32'd0, block_id: 6'd7, slot: 1'b0, rows: 6'd2},
          txn: 32'h80, seq: 32'd99, side: 1'b0, row_index: 5'd0, bytes: 6'd32, data: row_pat(32'hBEEF)
        };
        #1;
        ck(fault_o && !fill_ready_o, "dup_slice: live duplicate row on fg=1 must fault");
        supply_i.fill = '0;
        step_clk();
      end
      tlk_b = make_tag(1'b0, 16'h0001, 44'(40 + s));
      insert_mac(0, tlk_b, ph, 64'd1, 32'(s), 6'd7, 6'd2, 32'h107, 5'd0, 1'b1);
      step_clk();
      supply_i.mac[0] = '0;
      consume_mac(tlk_b, 3'd2, 32'h107, exp_g,
                  {row_pat(32'hE010 + 32'(s)*64), row_pat(32'hE000 + 32'(s)*64)},
                  {row_pat(32'hF010 + 32'(s)*64), row_pat(32'hF000 + 32'(s)*64)}, "long_k: inv mac");
      commit_mac(tlk_b, "long_k: inv commit");
    end

    // =========================================================================
    // T6 (cancel): Cancel mid-flight while live, verify fence & fresh phase recovery!
    // =========================================================================
    send_fill_row(1'b0, 16'h0001, ph, 64'd2, 32'd0, 6'd1, 6'd2, 1'b0, 5'd0, 32'h90,
                  row_pat(32'h1234), 1'b1, "cancel: pre-cancel fill");
    ck(busy_o && dut.live_q == 2'b10, "cancel: G1 live before cancel");
    supply_i.cancel[0] = 1'b1;
    step_clk();
    supply_i.cancel[0] = 1'b0;
    #1;
    ck(!busy_o && dut.live_q == 2'b00, "cancel: store must clear immediately on cancel");
    // Stale fill on fenced phase must fault.
    supply_i.fill = '{
      route: 4'b0001, ctx: 1'b0, gen: 16'h0001,
      fragment: '{phase: ph, incarnation: 64'd2, slice_index: 32'd0, block_id: 6'd1, slot: 1'b0, rows: 6'd2},
      txn: 32'h90, seq: 32'd2, side: 1'b0, row_index: 5'd1, bytes: 6'd32, data: row_pat(32'h5678)
    };
    #1;
    ck(fault_o && !fill_ready_o, "cancel: stale fill on fenced phase must fault");
    supply_i.fill = '0;
    step_clk();

    // Fresh phase immediately recovers on G1!
    ph = 64'h0000_0000_0000_0200;
    supply_i.phase[0] = ph;
    step_clk();
    send_fill_row(1'b0, 16'h0001, ph, 64'd1, 32'd0, 6'd1, 6'd2, 1'b0, 5'd0, 32'h91,
                  row_pat(32'h7777), 1'b1, "cancel: fresh phase recovery");
    ck(dut.live_q == 2'b10 && !fault_o, "cancel: fresh phase must recover cleanly on G1");

    $display("V4_12_PASS tb_cu_v4_operand_store");
    $finish;
  end
endmodule
