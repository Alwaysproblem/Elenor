// tb_c048_native_units.sv — narrow self-checking unit bench for the C048
// top-fabric modules: declaration carrier, task flag window, accept/completion
// settle tracker and the C033 allocation arbiter. No DUT fake: every check
// observes the module's real handshake outputs.
`timescale 1ns/1ps
module tb_c048_native_units
  import c033_event_pkg::*;
  import vme_region_pkg::*;
#(
  parameter int unsigned C = 2,
  parameter int unsigned RV = 4,
  parameter int unsigned VM = 4
);
  logic clk = 1'b0;
  logic rst_n = 1'b0;
  always #5 clk = ~clk;

  int errors = 0;
  task automatic chk(input logic ok, input string what);
    if (!ok) begin
      errors = errors + 1;
      $display("C048_UNIT_FAIL %s", what);
    end
  endtask

  // ---------------- declaration carrier ----------------
  logic [C-1:0] dc_valid, dc_end;
  logic [C-1:0][31:0] dc_inst;
  logic [C-1:0][15:0] dc_gen;
  logic [C-1:0][31:0] dc_pc, dc_seq;
  logic [C-1:0] dc_wr;
  logic [7:0] dc_fault_ctx;
  logic [C-1:0][2:0] dc_kind;
  logic [C-1:0][7:0] dc_cid;
  logic dc_fault;
  logic [7:0] dc_fcode;

  vme_decl_carrier #(.CONTEXT_COUNT(C), .GEN_W(16)) u_dec (
    .clk_i(clk), .rst_ni(rst_n),
    .carrier_valid_i(dc_valid), .carrier_inst_i(dc_inst),
    .carrier_ctx_gen_i(dc_gen), .carrier_pc_i(dc_pc),
    .carrier_op_seq_i(dc_seq),
    .decl_wr_valid_o(dc_wr), .decl_wr_kind_o(dc_kind),
    .decl_wr_chain_id_o(dc_cid), .end_accept_o(dc_end),
    .fault_valid_o(dc_fault), .fault_code_o(dc_fcode), .fault_ctx_o(dc_fault_ctx)
  );

  // ---------------- flags window ----------------
  logic [RV-1:0] rd_valid, rd_vxsat;
  logic [RV-1:0][0:0] rd_ctx;
  logic [RV-1:0][15:0] rd_gen;
  logic [RV-1:0][4:0] rd_fflags;
  logic [VM-1:0] vd_valid;
  logic [VM-1:0][0:0] vd_ctx;
  logic [VM-1:0][15:0] vd_gen;
  logic [VM-1:0][4:0] vd_fflags;
  logic [C-1:0] tb_valid, te_valid, te_ok, ctx_cancel, ctx_reset;
  logic [C-1:0][15:0] tb_gen;
  logic [C-1:0][63:0] tb_pid, tb_ver, tb_slot;
  logic [C-1:0][31:0] tb_epoch;
  logic [C-1:0] fw_valid, fw_ok, fw_vme_valid, fw_open;
  logic [C-1:0][15:0] fw_gen;
  logic [C-1:0][63:0] fw_pid, fw_ver, fw_slot;
  logic [C-1:0][31:0] fw_epoch;
  logic [C-1:0][4:0] fw_rvv, fw_vme;
  logic [C-1:0] fw_xs;
  logic fw_fault;

  vme_flags_window #(.CONTEXT_COUNT(C), .RVV_LANES(RV), .VME_LANES(VM), .GEN_W(16)) u_fw (
    .clk_i(clk), .rst_ni(rst_n),
    .rvv_delta_valid_i(rd_valid), .rvv_delta_ctx_i(rd_ctx),
    .rvv_delta_gen_i(rd_gen), .rvv_delta_fflags_i(rd_fflags),
    .rvv_delta_vxsat_i(rd_vxsat),
    .vme_delta_valid_i(vd_valid), .vme_delta_ctx_i(vd_ctx),
    .vme_delta_gen_i(vd_gen), .vme_delta_fflags_i(vd_fflags),
    .task_begin_valid_i(tb_valid), .task_begin_ctx_gen_i(tb_gen),
    .task_begin_program_id_i(tb_pid), .task_begin_program_version_i(tb_ver),
    .task_begin_program_epoch_i(tb_epoch), .task_begin_slot_addr_i(tb_slot),
    .task_end_valid_i(te_valid), .task_end_ok_i(te_ok),
    .ctx_cancel_i(ctx_cancel), .ctx_reset_i(ctx_reset),
    .snap_valid_o(fw_valid), .snap_ok_o(fw_ok), .snap_vme_valid_o(fw_vme_valid),
    .snap_ctx_gen_o(fw_gen), .snap_program_id_o(fw_pid),
    .snap_program_version_o(fw_ver), .snap_program_epoch_o(fw_epoch),
    .snap_slot_addr_o(fw_slot), .snap_rvv_fflags_o(fw_rvv),
    .snap_rvv_vxsat_o(fw_xs), .snap_vme_fflags_o(fw_vme),
    .window_open_o(fw_open), .fault_o(fw_fault)
  );

  // ---------------- settle tracker ----------------
  logic [VM-1:0] st_acc_valid, st_acc_tile;
  logic [VM-1:0][0:0] st_acc_ctx;
  logic [VM-1:0][15:0] st_acc_gen;
  logic [VM-1:0][63:0] st_acc_tag, st_cmp_tag;
  logic [VM-1:0] rt_valid, rt_drain;
  logic [VM-1:0][15:0] rt_gen;
  logic [VM-1:0][31:0] rt_seq;
  logic [VM-1:0] st_cmp_valid;
  logic [VM-1:0][0:0] st_cmp_ctx;
  logic [VM-1:0][15:0] st_cmp_gen;
  logic [C-1:0] st_settle, st_stale, st_over, st_rst;
  logic [C-1:0][2:0] st_count;
  logic [C-1:0][3:0] st_out;
  logic st_fault;

  vme_settle_tracker #(
    .CONTEXT_COUNT(C), .ACCEPT_LANES(VM), .COMPLETE_LANES(VM),
    .DEPTH(8), .TAG_W(64), .GEN_W(16), .RV_RETIRE_LANES(VM)
  ) u_st (
    .clk_i(clk), .rst_ni(rst_n),
    .e2_accept_valid_i(st_acc_valid), .e2_accept_is_tile_i(st_acc_tile),
    .e2_accept_ctx_i(st_acc_ctx), .e2_accept_gen_i(st_acc_gen),
    .e2_accept_tag_i(st_acc_tag),
    .completion_valid_i(st_cmp_valid), .completion_ctx_i(st_cmp_ctx),
    .completion_gen_i(st_cmp_gen), .completion_tag_i(st_cmp_tag),
    .rvv_valid_i(rt_valid), .rvv_is_vtmv_i(rt_drain), .rvv_ctx_i('0),
    .rvv_gen_i(rt_gen), .rvv_op_seq_i(rt_seq), .reject_valid_i('0),
    .reject_ctx_i('0), .reject_gen_i('0), .reject_tag_i('0),
    .ctx_reset_i(st_rst),
    .settle_valid_o(st_settle), .settle_count_o(st_count),
    .outstanding_o(st_out), .stale_completion_o(st_stale),
    .overflow_o(st_over), .fault_o(st_fault)
  );

  // ---------------- alloc arbiter ----------------
  logic a0v, a0r, a0rej, a0ack, a1v, a1r, a1rej, a1ack;
  event_key_t a0k, a1k, ak;
  logic [1:0] a0kd, a1kd, akd;
  word_t a0p, a1p, ap, a0f, a1f, af;
  logic av, ar, arej, ack_side, rej_side;

  c033_alloc_arbiter u_ar (
    .clk_i(clk), .rst_ni(rst_n),
    .c0_valid_i(a0v), .c0_ready_o(a0r), .c0_key_i(a0k),
    .c0_kind_i(a0kd), .c0_producer_i(a0p), .c0_future_i(a0f),
    .c0_reject_o(a0rej), .c0_ack_o(a0ack),
    .c1_valid_i(a1v), .c1_ready_o(a1r), .c1_key_i(a1k),
    .c1_kind_i(a1kd), .c1_producer_i(a1p), .c1_future_i(a1f),
    .c1_reject_o(a1rej), .c1_ack_o(a1ack),
    .alloc_valid_o(av), .alloc_ready_i(ar), .alloc_reject_i(arej),
    .alloc_key_o(ak), .alloc_kind_o(akd), .alloc_producer_o(ap),
    .alloc_future_o(af),
    .ack_side_o(ack_side), .reject_side_o(rej_side)
  );

  task automatic step();
    @(posedge clk); #1;
  endtask

  initial begin
    dc_valid = '0; dc_inst = '0; dc_gen = '0; dc_pc = '0; dc_seq = '0;
    rd_valid = '0; rd_ctx = '0; rd_gen = '0; rd_fflags = '0; rd_vxsat = '0;
    vd_valid = '0; vd_ctx = '0; vd_gen = '0; vd_fflags = '0;
    tb_valid = '0; tb_gen = '0; tb_pid = '0; tb_ver = '0; tb_epoch = '0; tb_slot = '0;
    te_valid = '0; te_ok = '0; ctx_cancel = '0; ctx_reset = '0;
    st_acc_valid = '0; st_acc_tile = '0; st_acc_ctx = '0; st_acc_gen = '0; st_acc_tag = '0;
    st_cmp_valid = '0; st_cmp_ctx = '0; st_cmp_gen = '0; st_cmp_tag = '0; st_rst = '0;
    rt_valid = '0; rt_drain = '0; rt_gen = '0; rt_seq = '0;
    a0v = '0; a1v = '0; a0k = '0; a1k = '0; a0kd = '0; a1kd = '0;
    a0p = '0; a1p = '0; a0f = '0; a1f = '0; ar = '0; arej = '0;
    repeat (3) step();
    rst_n = 1'b1;
    step();

    // ---- declaration carrier forms ----
    dc_valid[0] = 1'b1;
    dc_inst[0] = 32'h7ca0_5073;  // csrrwi x0, mregion.start, 0
    #1; chk(dc_wr[0] && dc_kind[0] == DECL_REGION_START && !dc_end[0] && !dc_fault, "START form");
    dc_inst[0] = 32'h7cb0_5073;  // csrrwi x0, mregion.end, 0
    #1; chk(dc_wr[0] && dc_kind[0] == DECL_REGION_END && dc_end[0], "END form");
    dc_inst[0] = 32'h7cc1_d073;  // csrrwi x0, mregion.first, 3
    #1; chk(dc_wr[0] && dc_kind[0] == DECL_CHAIN_FIRST && dc_cid[0] == 8'd3, "FIRST chain id");
    dc_inst[0] = 32'h7ca0_1073;  // csrrw x0, ..., x0: wrong form
    #1; chk(dc_fault && !dc_wr[0] && dc_fcode == 8'd1, "bad form rejected");
    dc_valid[0] = 1'b0;
    step();

    // ---- task flag window: independent per-task accumulation ----
    tb_valid[0] = 1'b1; tb_gen[0] = 16'd1; tb_pid[0] = 64'd7; tb_ver[0] = 64'd8;
    tb_epoch[0] = 32'd9; tb_slot[0] = 64'h1000;
    step(); tb_valid[0] = 1'b0;
    rd_valid[0] = 1'b1; rd_ctx[0] = '0; rd_gen[0] = 16'd1; rd_fflags[0] = 5'b00010; rd_vxsat[0] = 1'b1;
    vd_valid[0] = 1'b1; vd_ctx[0] = '0; vd_gen[0] = 16'd1; vd_fflags[0] = 5'b00000;
    step(); rd_valid[0] = 1'b0; vd_valid[0] = 1'b0;
    te_valid[0] = 1'b1; te_ok[0] = 1'b1;
    // Two retiring lanes on the terminal edge: no lane can overwrite a peer's delta.
    rd_valid[2:1] = 2'b11; rd_gen[2] = 1; rd_gen[1] = 1;
    rd_fflags[2] = 5'b00001; rd_fflags[1] = 5'b10000;
    vd_valid[2:1] = 2'b11; vd_gen[2] = 1; vd_gen[1] = 1;
    vd_fflags[2] = 5'b00100; vd_fflags[1] = 5'b10000;
    step(); te_valid[0] = 1'b0; rd_valid = '0; vd_valid = '0; step();
    chk(fw_valid[0] && fw_ok[0] && fw_vme_valid[0], "task snapshot valid");
    chk(fw_rvv[0] == 5'b10011 && fw_xs[0] && fw_vme[0] == 5'b10100, "terminal beat includes all lane deltas");
    chk(fw_pid[0] == 64'd7 && fw_ver[0] == 64'd8 && fw_epoch[0] == 32'd9 && fw_slot[0] == 64'h1000,
        "identity captured");

    // adjacent task repeats the same sticky bit; no subtraction involved
    tb_valid[0] = 1'b1; tb_gen[0] = 16'd2;
    step(); tb_valid[0] = 1'b0;
    rd_valid[0] = 1'b1; rd_gen[0] = 16'd2; rd_fflags[0] = 5'b00010;
    step(); rd_valid[0] = 1'b0;
    te_valid[0] = 1'b1; te_ok[0] = 1'b1;
    step(); te_valid[0] = 1'b0; step();
    chk(fw_valid[0] && fw_gen[0] == 16'd2 && fw_rvv[0] == 5'b00010, "second task independent");

    // cancel publishes no snapshot
    tb_valid[1] = 1'b1; tb_gen[1] = 16'd3;
    step(); tb_valid[1] = 1'b0;
    rd_valid[1] = 1'b1; rd_ctx[1] = 1'b1; rd_gen[1] = 16'd3; rd_fflags[1] = 5'b00100;
    step(); rd_valid[1] = 1'b0;
    te_valid[1] = 1'b1; te_ok[1] = 1'b1; ctx_cancel[1] = 1'b1;
    step(); ctx_cancel[1] = 1'b0; te_valid[1] = 1'b0; step();
    chk(!fw_valid[1], "cancel publishes no success snapshot");

    // C053 R3b: open -> cancel -> cancel drops (endpoint leaves T_RUNNING) -> RETIRE
    // (task_end_valid) must close cleanly with zero fault and zero snapshot; a second
    // unmatched task_end_valid must still fail closed with fw_fault=1.
    tb_valid[1] = 1'b1; tb_gen[1] = 16'd4;
    step(); tb_valid[1] = 1'b0;
    ctx_cancel[1] = 1'b1;
    step(); ctx_cancel[1] = 1'b0;
    step();
    te_valid[1] = 1'b1; te_ok[1] = 1'b1;
    step(); te_valid[1] = 1'b0; te_ok[1] = 1'b0;
    chk(!fw_fault && !fw_valid[1], "cancel-then-retire closes cleanly without spurious fault or snapshot");

    // Unmatched second task_end_valid must still fault.
    te_valid[1] = 1'b1; te_ok[1] = 1'b1;
    step(); te_valid[1] = 1'b0; te_ok[1] = 1'b0;
    chk(fw_fault, "second unmatched task_end_valid still faults");
    step();

    // Reuse the cancelled slot; the generation differs only at its MSB.
    // Valid old deltas must affect neither the new task nor its live peer.
    tb_valid = '1;
    tb_gen[0] = 16'd4;
    tb_gen[1] = 16'h8004;
    step(); tb_valid = '0;
    rd_valid[0] = 1; rd_ctx[0] = 1; rd_gen[0] = 16'd4;
    rd_fflags[0] = 5'b01000; rd_vxsat[0] = 1;
    vd_valid[0] = 1; vd_ctx[0] = 1; vd_gen[0] = 16'd4; vd_fflags[0] = 5'b10000;
    step();
    // Keep both stale deltas asserted on the live completion edge.
    rd_valid[1] = 1; rd_ctx[1] = 1; rd_gen[1] = tb_gen[1]; rd_fflags[1] = 5'b00001;
    vd_valid[1] = 1; vd_ctx[1] = 1; vd_gen[1] = tb_gen[1]; vd_fflags[1] = 5'b00100;
    te_valid = '1; te_ok = '1;
    step(); te_valid = '0; te_ok = '0; rd_valid = '0; vd_valid = '0;
    chk(!fw_fault && (&fw_valid) && (&fw_ok) && fw_gen == tb_gen, "wrong owner after cancel");
    chk(fw_rvv[1] == 5'b00001 && !fw_xs[1], "late RVV delta reached a new generation");
    chk(fw_vme[1] == 5'b00100, "late VME delta reached a new generation");
    chk(fw_rvv[0] == 0 && fw_vme[0] == 0 && !fw_xs[0], "stale delta reached same-generation peer");

    // ---- settle tracker: exact tag match, out of order ----
    st_acc_valid[0] = 1'b1; st_acc_tile[0] = 1'b1; st_acc_ctx[0] = '0;
    st_acc_gen[0] = 16'd1; st_acc_tag[0] = (64'd34 << 13) | 64'haa;
    st_acc_valid[1] = 1'b1; st_acc_tile[1] = 1'b1; st_acc_ctx[1] = '0;
    st_acc_gen[1] = 16'd1; st_acc_tag[1] = 64'hbb;
    step(); st_acc_valid = '0; st_acc_tile = '0;
    st_cmp_valid[0] = 1'b1; st_cmp_ctx[0] = '0; st_cmp_gen[0] = 16'd1; st_cmp_tag[0] = 64'hbb;
    rt_valid[VM-1] = 1'b1; rt_gen[VM-1] = 1; rt_seq[VM-1] = 34; // non-drain retire
    step(); st_cmp_valid[0] = 1'b0;
    chk(st_settle[0] && st_count[0] == 3'd1 && !st_fault, "one ZVT commit settles without false stale");
    step();
    chk(st_out[0] == 4'd1, "one accepted op remains");
    rt_drain[VM-1] = 1'b1;
    step(); rt_valid = '0; rt_drain = '0;
    chk(st_settle[0] && st_count[0] == 3'd1 && !st_fault, "architectural vtmv retire settles A");
    step();
    chk(st_out[0] == 4'd0, "no accepted op remains");
    st_cmp_valid[0] = 1'b1; st_cmp_tag[0] = 64'hcc;
    step(); st_cmp_valid[0] = 1'b0;
    chk(st_stale[0] && st_fault, "unmatched completion faults");

    // ---- alloc arbiter fairness and no swallow ----
    a0v = 1'b1; a1v = 1'b1; a0k.seq = 64'd0; a1k.seq = 64'd1;
    a0kd = EV_KIND_COMPUTE_DONE; a1kd = EV_KIND_REGION_DONE;
    a0p = 64'd1; a1p = 64'd2; a0f = 64'd0; a1f = 64'd1;
    ar = 1'b1; arej = 1'b0; #1;
    chk(a0r && !a1r && av && ak.seq == 64'd0, "first grant to side 0");
    step();
    #1;
    chk(!a0r && a1r && ak.seq == 64'd1, "second grant to side 1");
    step();
    // reject goes only to the selected side
    ar = 1'b0; arej = 1'b1; #1;
    chk(a0rej != a1rej, "reject reaches exactly one side");
    step();

    step();
    if (errors == 0) $display("C048_UNIT_PASS tb_c048_native_units");
    else $fatal(1, "C048_UNIT_FAIL count=%0d", errors);
    $finish;
  end
endmodule
