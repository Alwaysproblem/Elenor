// V4-13 standalone Verilator TB for N=1 selector-less dual-bank parent check
// (`cu_r5_parent_check #(.MULTI(0), .V4_N1(1))` + production `cu_v4_n1_select_gate`).
`timescale 1ns/1ps
module tb_cu_v4_n1_parent;
  import vme_policy_pkg::*;
  `include "cu_r5_modes.svh"

  bit clk, rst_n, live, entry, open_v;
  bit [5:0] open_chain;
  bit [9:0] active;
  bit [18:0][63:0] shape;
  logic [7:0][63:0] ops[32];
  bit [5:0] op_count;
  bit n1_live_lease, n1_select_attempt;
  bit [1:0] n1_open, n1_closing;
  bit [1:0][5:0] n1_ord;
  bit [1:0][31:0] n1_txn;
  bit [3:0] accept, valid, fire, is_tn, prev_vl;
  bit [3:0][3:0] accept_step, step, tile_idx;
  bit [3:0][31:0] accept_pc, pc, mtype, vtype, drain_tss;
  bit [3:0][7:0] vl;
  bit [3:0][63:0] accept_tag, tag;

  wire [3:0] reject_o;
  wire [3:0][31:0] slice_o;
  wire [3:0][4:0] first_row_o;
  wire [3:0][5:0] rows_o;
  wire [3:0] paired_o;
  wire drained_o;
  wire [3:0] n1_e2_valid_o, n1_e2_bank_o, n1_settle_bank_o;
  wire [3:0][5:0] n1_e2_chain_o, n1_settle_chain_o;
  wire [3:0][31:0] n1_e2_txn_o, n1_settle_txn_o;
  wire [1:0] drained_banks_o;

  integer checks;
  localparam logic [31:0] FP  = 32'd16417;
  localparam logic [31:0] BF2 = 32'd16450;
  localparam logic [31:0] FVT = 32'd210;
  localparam logic [31:0] BVT = 32'd457;
  localparam logic [63:0] TEXT_BASE = 64'h1000;
  localparam logic [15:0] GEN = 16'd9;

  cu_r5_parent_check #(.MULTI(0), .V4_N1(1), .LANES(4)) dut (
    .clk(clk), .rst_n(rst_n), .live_i(live), .entry_i(entry),
    .generation_i(GEN), .text_base_i(TEXT_BASE),
    .count_i(op_count), .operations_i(ops), .active_i(active),
    .open_i(open_v), .open_chain_i(open_chain), .parent_i(6'd0),
    .shape_i(shape), .selected_i(5'd0),
    .n1_live_lease_i(n1_live_lease), .n1_select_attempt_i(n1_select_attempt),
    .n1_open_i(n1_open), .n1_closing_i(n1_closing),
    .n1_ord_i(n1_ord), .n1_txn_i(n1_txn),
    .n1_e2_valid_o(n1_e2_valid_o), .n1_e2_bank_o(n1_e2_bank_o),
    .n1_e2_chain_o(n1_e2_chain_o), .n1_e2_txn_o(n1_e2_txn_o),
    .n1_settle_bank_o(n1_settle_bank_o), .n1_settle_chain_o(n1_settle_chain_o),
    .n1_settle_txn_o(n1_settle_txn_o), .drained_banks_o(drained_banks_o),
    .drain_started_banks_o(),
    .accept_i(accept), .valid_i(valid), .fire_i(fire),
    .tn_i(is_tn), .prev_vl_i(prev_vl),
    .accept_tag_i(accept_tag), .tag_i(tag),
    .accept_pc_i(accept_pc), .pc_i(pc),
    .mtype_i(mtype), .vtype_i(vtype), .drain_i(drain_tss),
    .accept_step_i(accept_step), .step_i(step), .tile_i(tile_idx), .vl_i(vl),
    .reject_o(reject_o), .slice_o(slice_o), .first_row_o(first_row_o),
    .rows_o(rows_o), .paired_o(paired_o), .drained_o(drained_o)
  );

  task automatic tick; #2; clk = 1; #2; clk = 0; #1; endtask

  task automatic ck(input bit ok, input string msg);
    checks++;
    if (!ok) begin
      $fatal(1, "V4_13_ASSERT %s checks=%0d rej=%b e2v=%b e2b=%b sb=%b db=%b",
             msg, checks, reject_o, n1_e2_valid_o, n1_e2_bank_o, n1_settle_bank_o, drained_banks_o);
    end
  endtask

  task automatic clear_inputs;
    accept = '0; valid = '0; fire = '0; is_tn = '0; prev_vl = '0;
    accept_step = '0; step = '0; tile_idx = '0;
    accept_pc = '0; pc = '0; mtype = '0; vtype = '0; drain_tss = '0;
    vl = '0; accept_tag = '0; tag = '0;
  endtask

  task automatic set_op(
    input int idx, input int ch, input bit s, input bit m, input bit d,
    input int rel_lo, input int rel_hi, input logic [31:0] mt_v, input logic [31:0] vt_v
  );
    ops[idx][0] = 64'(ch);
    ops[idx][1] = 64'(s);
    ops[idx][2] = 64'(m);
    ops[idx][3] = 64'(d);
    ops[idx][4] = 64'(rel_lo);
    ops[idx][5] = 64'(rel_hi);
    ops[idx][6] = 64'(mt_v);
    ops[idx][7] = 64'(vt_v);
  endtask

  task automatic setup_3chain_ops;
    for (int i = 0; i < 32; i++) ops[i] = '0;
    // Chain 0: seed [0x00,0x04), mac [0x04,0x08), drain [0x08,0x0c)
    set_op(0, 0, 1, 0, 0, 'h00, 'h04, FP,  FVT);
    set_op(1, 0, 0, 1, 0, 'h04, 'h08, BF2, BVT);
    set_op(2, 0, 0, 0, 1, 'h08, 'h0c, FP,  FVT);
    // Chain 1: seed [0x10,0x14), mac [0x14,0x18), drain [0x18,0x1c)
    set_op(3, 1, 1, 0, 0, 'h10, 'h14, FP,  FVT);
    set_op(4, 1, 0, 1, 0, 'h14, 'h18, BF2, BVT);
    set_op(5, 1, 0, 0, 1, 'h18, 'h1c, FP,  FVT);
    // Chain 2: seed [0x20,0x24), mac [0x24,0x28), drain [0x28,0x2c)
    set_op(6, 2, 1, 0, 0, 'h20, 'h24, FP,  FVT);
    set_op(7, 2, 0, 1, 0, 'h24, 'h28, BF2, BVT);
    set_op(8, 2, 0, 0, 1, 'h28, 'h2c, FP,  FVT);
    op_count = 6'd9;
  endtask

  task automatic open_chain_shape(input int ch, input int k_v, input logic [15:0] rmask);
    shape = '0;
    shape[2] = 64'd0;
    shape[3] = 64'd16;
    shape[4] = 64'd16;
    shape[5] = 64'(k_v);
    shape[6] = 64'(rmask);
    shape[7] = 64'hffff;
    shape[8] = 64'(k_v);
    open_v = 1'b1;
    open_chain = 6'(ch);
    tick();
    open_v = 1'b0;
  endtask

  task automatic do_cfg(input logic [3:0] op, input logic [31:0] mt_v, input logic [31:0] vt_v);
    clear_inputs();
    valid[0] = 1'b1; step[0] = op; mtype[0] = mt_v; vtype[0] = vt_v;
    is_tn[0] = (op == VME_OP_MSET_DIM);
    #1;
    ck(reject_o[0] == 1'b0, "cfg: mode transition must succeed");
    fire[0] = 1'b1;
    tick();
    clear_inputs();
  endtask

  function automatic logic [63:0] mk_tag(input int seq_id);
    return (64'(GEN) << 45) | (64'(seq_id) << 13);
  endfunction

  task automatic run_parent(
    input int lane, input logic [3:0] op_k, input int rel_pc,
    input logic [31:0] mt_v, input logic [31:0] vt_v, input int row_id,
    input bit exp_e2v, input bit exp_bk, input int exp_ch, input logic [31:0] exp_txn,
    input bit exp_rej, input string tag_msg
  );
    automatic logic [63:0] tg;
    tg = mk_tag(checks + 100);
    clear_inputs();
    accept[lane] = 1'b1;
    accept_step[lane] = op_k;
    accept_pc[lane] = 32'(TEXT_BASE) + 32'(rel_pc);
    accept_tag[lane] = tg;
    #1;
    ck(n1_e2_valid_o[lane] == exp_e2v, {tag_msg, " e2_valid"});
    if (exp_e2v) begin
      ck(n1_e2_bank_o[lane] == exp_bk, {tag_msg, " e2_bank"});
      ck(n1_e2_chain_o[lane] == 6'(exp_ch), {tag_msg, " e2_chain"});
      ck(n1_e2_txn_o[lane] == exp_txn, {tag_msg, " e2_txn"});
    end
    tick();
    accept = '0;
    valid[lane] = 1'b1;
    step[lane] = op_k;
    pc[lane] = 32'(TEXT_BASE) + 32'(rel_pc);
    tag[lane] = tg;
    mtype[lane] = mt_v;
    vtype[lane] = vt_v;
    vl[lane] = 8'd16;
    drain_tss[lane] = 32'(row_id);
    #1;
    if (exp_e2v) begin
      ck(n1_settle_bank_o[lane] == exp_bk, {tag_msg, " settle_bank"});
      ck(n1_settle_chain_o[lane] == 6'(exp_ch), {tag_msg, " settle_chain"});
      ck(n1_settle_txn_o[lane] == exp_txn, {tag_msg, " settle_txn"});
    end
    ck(reject_o[lane] == exp_rej, {tag_msg, " reject"});
    fire[lane] = !exp_rej;
    tick();
    clear_inputs();
  endtask

  initial begin
    checks = 0;
    rst_n = 0; live = 1; entry = 0; open_v = 0; open_chain = 0; active = 0;
    n1_live_lease = 0; n1_select_attempt = 0;
    n1_open = 2'b00; n1_closing = 2'b00; n1_ord = '0; n1_txn = '0;
    clear_inputs();
    setup_3chain_ops();
    tick(); rst_n = 1; entry = 1; tick(); entry = 0;

    // ------------------------------------------------------------------
    // 1. bank_sel: Concurrent M(C1, bank1) & D(C0, bank0) WITHOUT SELECT
    // ------------------------------------------------------------------
    n1_live_lease = 1'b1;
    n1_open = 2'b11; n1_closing = 2'b00;
    n1_ord[0] = 6'd0; n1_txn[0] = 32'hA000;
    n1_ord[1] = 6'd1; n1_txn[1] = 32'hB111;
    active = 10'b00_0000_0011;
    open_chain_shape(0, 2, 16'h0003); // C0: K=2, rows {0,1}
    open_chain_shape(1, 4, 16'h0003); // C1: K=4, rows {0,1}

    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(0, VME_OP_TILE_SEED, 'h00, FP, FVT, 0, 1, 0, 0, 32'hA000, 0, "bank_sel: seed C0 b0");
    run_parent(1, VME_OP_TILE_SEED, 'h10, FP, FVT, 0, 1, 1, 1, 32'hB111, 0, "bank_sel: seed C1 b1");

    do_cfg(VME_OP_MSET, BF2, BVT);
    do_cfg(VME_OP_MSET_DIM, BF2, BVT);
    // C0 finishes K=2 in 1 TK2 MAC; C1 runs 1 TK2 MAC (2 of 4) on bank 1.
    run_parent(0, VME_OP_TILE_MAC, 'h04, BF2, BVT, 0, 1, 0, 0, 32'hA000, 0, "bank_sel: mac C0 b0");
    run_parent(2, VME_OP_TILE_MAC, 'h14, BF2, BVT, 0, 1, 1, 1, 32'hB111, 0, "bank_sel: mac1 C1 b1");

    // Interleave: Drain C0 row 0 on bank 0, then MAC C1 (final 2 of 4) on bank 1, then Drain C0 row 1.
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h08, FP, FVT, 0, 1, 0, 0, 32'hA000, 0, "bank_sel: drain C0 r0");
    ck(drained_banks_o == 2'b00, "bank_sel: C0 partial drain not yet full");

    // Sibling partial-drain exclusion: while C0 has partial drain (row 0 of {0,1}), C1 cannot drain
    // even after finishing its MACs!
    do_cfg(VME_OP_MSET, BF2, BVT);
    do_cfg(VME_OP_MSET_DIM, BF2, BVT);
    run_parent(3, VME_OP_TILE_MAC, 'h14, BF2, BVT, 0, 1, 1, 1, 32'hB111, 0, "bank_sel: mac2 C1 b1 during C0 drain");

    // ------------------------------------------------------------------
    // 2. conc_drain: Sibling partial-drain exclusion (cross-cycle + same-beat)
    // ------------------------------------------------------------------
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(1, VME_OP_TILE_DRAIN_MV, 'h18, FP, FVT, 0, 1, 1, 1, 32'hB111, 1, "conc_drain: C1 drain refused while C0 partial");

    // Finish C0 drain row 1 -> drained_banks_o becomes 2'b01 (bank 1 untouched).
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h08, FP, FVT, 1, 1, 0, 0, 32'hA000, 0, "bank_sel: drain C0 r1");
    ck(drained_banks_o == 2'b01, "bank_sel: C0 drained without touching bank1");

    // ------------------------------------------------------------------
    // 3. closing_refuse: Closing bank 0 refused without disturbing bank 1
    // ------------------------------------------------------------------
    n1_closing = 2'b01;
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h08, FP, FVT, 0, 0, 0, 0, 32'd0, 1, "closing_refuse: bank0 closing refused");
    // Unmatched PC window refused.
    run_parent(0, VME_OP_TILE_MAC, 'h40, BF2, BVT, 0, 0, 0, 0, 32'd0, 1, "closing_refuse: unmatched PC refused");

    // ------------------------------------------------------------------
    // 4. rotate_open: Reopen bank 0 with C2 (AM0->AM1->AM0) MUST NOT clobber bank 1!
    // ------------------------------------------------------------------
    n1_closing = 2'b00;
    n1_ord[0] = 6'd2; n1_txn[0] = 32'hC222;
    active = 10'b00_0000_0110; // chains 1 & 2 active
    open_chain_shape(2, 2, 16'h0003); // resets progress[2] only; progress[1] MUST stay seeded+accumulated!
    run_parent(0, VME_OP_TILE_SEED, 'h20, FP, FVT, 0, 1, 0, 2, 32'hC222, 0, "rotate_open: seed C2 on recycled b0");
    // Bank 1 (C1) must still be able to drain immediately without re-seeding or re-running MACs!
    run_parent(1, VME_OP_TILE_DRAIN_MV, 'h18, FP, FVT, 0, 1, 1, 1, 32'hB111, 0, "rotate_open: C1 drain r0 after C2 open");
    run_parent(1, VME_OP_TILE_DRAIN_MV, 'h18, FP, FVT, 1, 1, 1, 1, 32'hB111, 0, "rotate_open: C1 drain r1 after C2 open");
    ck(drained_banks_o == 2'b10, "rotate_open: C1 fully drained while C2 live on b0");

    // Same-beat live-folded partial-drain exclusion check: finish C2 MACs, open C0 on b1 with K=2 done,
    // then in ONE beat lane 0 drains C2 row 0 and lane 1 attempts C0 row 0 -> lane 1 MUST reject!
    do_cfg(VME_OP_MSET, BF2, BVT);
    do_cfg(VME_OP_MSET_DIM, BF2, BVT);
    run_parent(0, VME_OP_TILE_MAC, 'h24, BF2, BVT, 0, 1, 0, 2, 32'hC222, 0, "rotate_open: mac C2 b0");
    n1_ord[1] = 6'd0; n1_txn[1] = 32'hD000;
    active = 10'b00_0000_0101;
    open_chain_shape(0, 2, 16'h0003);
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(1, VME_OP_TILE_SEED, 'h00, FP, FVT, 0, 1, 1, 0, 32'hD000, 0, "conc_drain: seed C0 on b1");
    do_cfg(VME_OP_MSET, BF2, BVT);
    do_cfg(VME_OP_MSET_DIM, BF2, BVT);
    run_parent(1, VME_OP_TILE_MAC, 'h04, BF2, BVT, 0, 1, 1, 0, 32'hD000, 0, "conc_drain: mac C0 on b1");
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    begin
      automatic logic [63:0] tg0, tg1;
      tg0 = mk_tag(501); tg1 = mk_tag(502);
      clear_inputs();
      accept[0] = 1'b1; accept_step[0] = VME_OP_TILE_DRAIN_MV; accept_pc[0] = 32'(TEXT_BASE) + 32'h28; accept_tag[0] = tg0;
      accept[1] = 1'b1; accept_step[1] = VME_OP_TILE_DRAIN_MV; accept_pc[1] = 32'(TEXT_BASE) + 32'h08; accept_tag[1] = tg1;
      #1;
      ck(n1_e2_valid_o[0] && !n1_e2_bank_o[0] && n1_e2_valid_o[1] && n1_e2_bank_o[1], "conc_drain: dual-lane E2 valid");
      tick();
      accept = '0;
      valid[0] = 1'b1; step[0] = VME_OP_TILE_DRAIN_MV; pc[0] = 32'(TEXT_BASE) + 32'h28; tag[0] = tg0; mtype[0] = FP; vtype[0] = FVT; vl[0] = 8'd16; drain_tss[0] = 32'd0;
      valid[1] = 1'b1; step[1] = VME_OP_TILE_DRAIN_MV; pc[1] = 32'(TEXT_BASE) + 32'h08; tag[1] = tg1; mtype[1] = FP; vtype[1] = FVT; vl[1] = 8'd16; drain_tss[1] = 32'd0;
      #1;
      ck(reject_o[0] == 1'b0 && reject_o[1] == 1'b1, "conc_drain: same-beat live-folded sibling partial drain must reject lane1");
      clear_inputs();
    end

    // ------------------------------------------------------------------
    // 5. select_refuse: Any SELECT attempt on N=1 refused unconditionally
    // ------------------------------------------------------------------
    n1_select_attempt = 1'b1;
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h28, FP, FVT, 0, 0, 0, 0, 32'd0, 1, "select_refuse: SELECT attempt blocks E2 and rejects");
    n1_select_attempt = 1'b0;

    // ------------------------------------------------------------------
    // 6. ambig_refuse: Ambiguous dual-window hit & same-ordinal conflict
    // ------------------------------------------------------------------
    // Temporarily give chain 0 a drain window overlapping chain 2's [0x28, 0x2c).
    set_op(2, 0, 0, 0, 1, 'h28, 'h2c, FP, FVT);
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h28, FP, FVT, 0, 0, 0, 0, 32'd0, 1, "ambig_refuse: dual hit refused");
    setup_3chain_ops();
    // Same-ordinal conflict (ord0 == ord1 == 2).
    n1_ord[1] = 6'd2;
    run_parent(0, VME_OP_TILE_DRAIN_MV, 'h28, FP, FVT, 0, 0, 0, 0, 32'd0, 1, "ambig_refuse: same_ord conflict refused");

    // ------------------------------------------------------------------
    // 7. bank1_only: Sole open bank is bank 1 (open0=0, open1=1, ord1=0)
    // ------------------------------------------------------------------
    entry = 1; tick(); entry = 0;
    n1_open = 2'b10; n1_closing = 2'b00;
    n1_ord[0] = 6'd0; n1_txn[0] = 32'd0;
    n1_ord[1] = 6'd0; n1_txn[1] = 32'hF101;
    active = 10'b00_0000_0001;
    open_chain_shape(0, 2, 16'h0001);
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(2, VME_OP_TILE_SEED, 'h00, FP, FVT, 0, 1, 1, 0, 32'hF101, 0, "bank1_only: seed b1");
    do_cfg(VME_OP_MSET, BF2, BVT);
    do_cfg(VME_OP_MSET_DIM, BF2, BVT);
    run_parent(2, VME_OP_TILE_MAC, 'h04, BF2, BVT, 0, 1, 1, 0, 32'hF101, 0, "bank1_only: mac b1");
    do_cfg(VME_OP_MSET, FP, FVT);
    do_cfg(VME_OP_MSET_DIM, FP, FVT);
    run_parent(2, VME_OP_TILE_DRAIN_MV, 'h08, FP, FVT, 0, 1, 1, 0, 32'hF101, 0, "bank1_only: drain b1");
    ck(drained_banks_o == 2'b10, "bank1_only: bank1 drained cleanly");

    $display("V4_13_PASS tb_cu_v4_n1_parent checks=%0d", checks);
    $finish;
  end
endmodule
