// V4-11 standalone directed Verilator TB for production cu_v4_operand_ingress +
// cu_v4_source_lock_gate. Exercises all 9 source-lock invariants and kills all 6
// compilable W3 mutants with tagged V4_11_ASSERT markers.
`timescale 1ns/1ps
`include "cu_r5_slice.svh"
`include "cu_v4_slice.svh"

module tb_cu_v4_operand_ingress;
  import cu_r5_slice_pkg::*;
  import cu_v4_slice_pkg::*;
  import c033_event_pkg::event_key_t;

  logic clk = 1'b0;
  always #5 clk = ~clk;

  logic rst_n;
  logic [1:0] live_i, entry_i, cancel_i, stream_i;
  logic [1:0][15:0] generation_i;
  logic [1:0][63:0] phase_i;
  logic [1:0][5:0]  phase_ordinal_i;
  logic [1:0][1:0][3:0] mapping_i;
  source_t sources_i[2][10];
  v4_source_lock_t locks_i[2][32];
  v4_chain_bind_t  chain_binds_i[2][10];
  logic [1:0][9:0][63:0] incarnation_i;
  logic [31:0] frame_base_i;
  logic [1:0][63:0] text_base_i;
  logic [1:0] frame_valid_i;
  logic [1:0][63:0] frame_gen_i, frame_size_i;
  logic [1:0][1:0] store_valid_i, store_hold_o;
  logic [1:0][1:0][15:0] store_gen_i;
  logic [1:0][1:0][31:0] store_addr_i, store_mask_i, store_seq_i;
  logic [1:0] s_vis_valid_i, v_vis_valid_i;
  logic [1:0][15:0] s_vis_gen_i, v_vis_gen_i;
  logic [1:0][31:0] s_vis_pc_i, s_vis_addr_i, v_vis_pc_i, v_vis_addr_i, v_vis_mask_i;
  logic [1:0][2:0]  s_vis_bc_i;
  logic offer_i, accepted_i, any_in_accept_i, ctx_i;
  logic [4:0]  move_action_i, event_i;
  event_key_t  move_key_i;
  logic [31:0] move_txn_i, base_i, length_i, move_pc_i;
  logic [1:0][31:0] consumed_i;
  logic [1:0] wait_rel_valid_i, wait_rel_ok_i, phase_rel_i;
  event_key_t [1:0] wait_rel_key_i;
  logic allow_o;
  logic req_fire_i, req_ctx_i;
  logic [15:0] req_gen_i;
  logic [31:0] req_addr_i, req_pc_i, req_mask_i, req_seq_i;
  logic [7:0]  req_sub_i;
  logic rsp_valid_i, rsp_ctx_i, rsp_match_i;
  logic [15:0] rsp_gen_i;
  logic [31:0] rsp_seq_i, rsp_mask_i;
  logic [7:0]  rsp_sub_i;
  logic [255:0] rsp_data_i;
  logic stall_o, fault_o;
  logic [1:0] busy_o;
  fill_t fill_o;
  logic fill_ready_i;

  cu_v4_operand_ingress dut (
    .clk, .rst_n,
    .live_i, .entry_i, .cancel_i, .stream_i,
    .generation_i, .phase_i, .phase_ordinal_i, .mapping_i,
    .sources_i, .locks_i, .chain_binds_i, .incarnation_i,
    .frame_base_i, .text_base_i, .frame_valid_i, .frame_gen_i, .frame_size_i,
    .store_valid_i, .store_gen_i, .store_addr_i, .store_mask_i, .store_seq_i, .store_hold_o,
    .s_vis_valid_i, .s_vis_gen_i, .s_vis_pc_i, .s_vis_addr_i, .s_vis_bc_i,
    .v_vis_valid_i, .v_vis_gen_i, .v_vis_pc_i, .v_vis_addr_i, .v_vis_mask_i,
    .offer_i, .accepted_i, .any_in_accept_i, .ctx_i,
    .move_action_i, .move_key_i, .move_txn_i, .base_i, .length_i, .move_pc_i, .event_i,
    .consumed_i, .wait_rel_valid_i, .wait_rel_ok_i, .phase_rel_i, .wait_rel_key_i, .allow_o,
    .req_fire_i, .req_ctx_i, .req_gen_i, .req_addr_i, .req_pc_i, .req_mask_i, .req_seq_i, .req_sub_i,
    .rsp_valid_i, .rsp_ctx_i, .rsp_match_i, .rsp_gen_i, .rsp_seq_i, .rsp_mask_i, .rsp_sub_i, .rsp_data_i,
    .stall_o, .fault_o, .busy_o, .chain_busy_o(), .fill_o, .fill_ready_i
  );

  localparam logic [31:0] FBASE = 32'h0001_0000;
  localparam logic [63:0] TBASE = 64'h0000_0000;

  task automatic fail_msg(input string tag, input string msg);
    $fatal(1, "V4_11_ASSERT %s %s", tag, msg);
  endtask

  task automatic step();
    @(posedge clk);
    #1;
  endtask

  task automatic clear_pulses();
    entry_i = '0;
    cancel_i = '0;
    store_valid_i = '0;
    s_vis_valid_i = '0;
    v_vis_valid_i = '0;
    offer_i = 1'b0;
    accepted_i = 1'b0;
    any_in_accept_i = 1'b0;
    wait_rel_valid_i = '0;
    wait_rel_ok_i = '0;
    phase_rel_i = '0;
    req_fire_i = 1'b0;
    rsp_valid_i = 1'b0;
  endtask

  task automatic reset_and_arm(input logic [15:0] gen_val, input logic [63:0] arena_val);
    rst_n = 1'b0;
    live_i = '0;
    stream_i = '0;
    generation_i = '0;
    phase_i = '0;
    phase_ordinal_i = '{6'h3f, 6'h3f};
    mapping_i = '0;
    incarnation_i = '0;
    frame_base_i = FBASE;
    text_base_i = '{TBASE, TBASE};
    frame_valid_i = '0;
    frame_gen_i = '0;
    frame_size_i = '{64'd4096, 64'd4096};
    store_gen_i = '0;
    store_addr_i = '0;
    store_mask_i = '0;
    store_seq_i = '0;
    s_vis_gen_i = '0; s_vis_pc_i = '0; s_vis_addr_i = '0; s_vis_bc_i = '0;
    v_vis_gen_i = '0; v_vis_pc_i = '0; v_vis_addr_i = '0; v_vis_mask_i = '0;
    ctx_i = 1'b0;
    move_action_i = '0; event_i = '0; move_key_i = '0;
    move_txn_i = '0; base_i = '0; length_i = '0; move_pc_i = 32'h0000_0040;
    consumed_i = '0;
    wait_rel_key_i = '0;
    req_ctx_i = 1'b0; req_gen_i = '0; req_addr_i = '0; req_pc_i = '0;
    req_mask_i = '0; req_seq_i = '0; req_sub_i = '0;
    rsp_ctx_i = 1'b0; rsp_match_i = 1'b1; rsp_gen_i = '0; rsp_seq_i = '0;
    rsp_mask_i = '0; rsp_sub_i = '0; rsp_data_i = '0;
    fill_ready_i = 1'b1;
    for (int c = 0; c < 2; c++) begin
      for (int ch = 0; ch < 10; ch++) begin
        sources_i[c][ch] = '0;
        chain_binds_i[c][ch] = '0;
      end
      for (int sl = 0; sl < 32; sl++) locks_i[c][sl] = '0;
    end
    clear_pulses();
    step();
    rst_n = 1'b1;
    live_i[0] = 1'b1;
    stream_i[0] = 1'b1;
    generation_i[0] = gen_val;
    frame_valid_i[0] = 1'b1;
    frame_gen_i[0] = arena_val;
    frame_size_i[0] = 64'd4096;
    phase_i[0] = 64'd1;
    phase_ordinal_i[0] = 6'd0;
    mapping_i[0][0] = 4'b0001;
    mapping_i[0][1] = 4'b0010;
    incarnation_i[0][0] = 64'd1;
    incarnation_i[0][1] = 64'd1;
    entry_i[0] = 1'b1;
    step();
    entry_i[0] = 1'b0;
  endtask

  task automatic issue_ext_move(
    input logic [4:0] act, input logic [4:0] ev, input logic [63:0] kseq,
    input logic [31:0] txn, input logic [31:0] off, input logic [31:0] len,
    input logic do_wait
  );
    offer_i = 1'b1;
    accepted_i = 1'b1;
    any_in_accept_i = 1'b1;
    ctx_i = 1'b0;
    move_action_i = act;
    event_i = ev;
    move_key_i = '0;
    move_key_i.local_event_id = {59'd0, ev};
    move_key_i.seq = kseq;
    move_key_i.event_generation = 64'd1;
    move_txn_i = txn;
    base_i = FBASE + off;
    length_i = len;
    move_pc_i = 32'h0000_0040;
    #1;
    if (!allow_o || fault_o) fail_msg("ext_move:", "legal inbound MOVE blocked or faulted");
    step();
    clear_pulses();
    if (do_wait) begin
      wait_rel_valid_i[0] = 1'b1;
      wait_rel_ok_i[0] = 1'b1;
      wait_rel_key_i[0] = '0;
      wait_rel_key_i[0].local_event_id = {59'd0, ev};
      wait_rel_key_i[0].seq = kseq;
      wait_rel_key_i[0].event_generation = 64'd1;
      consumed_i[0][ev] = 1'b1;
      step();
      clear_pulses();
    end
  endtask

  task automatic send_vec_read(
    input logic [15:0] gen_val, input logic [31:0] addr, input logic [31:0] pc,
    input logic [31:0] mask, input logic [31:0] seq, input logic [7:0] sub,
    input logic [255:0] data,
    output logic req_flt, output logic rsp_flt, output logic got_fill,
    output logic [31:0] got_txn, output logic [255:0] got_data, output logic got_rel
  );
    req_fire_i = 1'b1;
    req_ctx_i = 1'b0;
    req_gen_i = gen_val;
    req_addr_i = addr;
    req_pc_i = pc;
    req_mask_i = mask;
    req_seq_i = seq;
    req_sub_i = sub;
    #1;
    req_flt = fault_o;
    step();
    req_fire_i = 1'b0;
    rsp_valid_i = 1'b1;
    rsp_ctx_i = 1'b0;
    rsp_match_i = 1'b1;
    rsp_gen_i = gen_val;
    rsp_seq_i = seq;
    rsp_mask_i = mask;
    rsp_sub_i = sub;
    rsp_data_i = data;
    #1;
    rsp_flt = fault_o;
    got_fill = (fill_o.route != 4'd0);
    got_txn = fill_o.txn;
    got_data = fill_o.data;
    got_rel = dut.half_release;
    step();
    rsp_valid_i = 1'b0;
  endtask

  // Setup standard 2-chain config:
  //   Chain 0: A = ext lock 0 [0..64), B = local lock 1 [256..304) (split at +272, 24B/row, 2 rows)
  //   Chain 1: A = local lock 2 [512..576) shared with Chain 0 if desired; configured per test.
  task automatic setup_base_tables();
    // Chain 0: k=2, slice_k=2, A=32B @0 (ext lock 0, pc 0x100..0x110), B=24B @272 (local lock 1, pc 0x120..0x130)
    sources_i[0][0].valid = 1'b1;
    sources_i[0][0].slot = 1'b0;
    sources_i[0][0].phase = 6'd0;
    sources_i[0][0].k = 32'd2;
    sources_i[0][0].slice_k = 6'd2;
    sources_i[0][0].src[0] = '{base:32'd0, stride:32'd32, pc_begin:32'h100, pc_end:32'h110,
                               bytes:6'd32, writable:1'b0, view_begin:32'h100, view_end:32'h110};
    sources_i[0][0].src[1] = '{base:32'd272, stride:32'd24, pc_begin:32'h120, pc_end:32'h130,
                               bytes:6'd24, writable:1'b0, view_begin:32'h120, view_end:32'h130};
    chain_binds_i[0][0] = '{a_kind:1'b0, a_lock:5'd0, b_kind:1'b1, b_lock:5'd1, first_group:1'b0};

    // Lock 0: external_move, action=2, event=3, [0, 64), expected_reads=2
    locks_i[0][0] = '0;
    locks_i[0][0].valid = 1'b1;
    locks_i[0][0].producer_kind = 1'b0;
    locks_i[0][0].producer_ref = 5'd2;
    locks_i[0][0].move_event = 5'd3;
    locks_i[0][0].frame_offset = 32'd0;
    locks_i[0][0].byte_length = 32'd64;
    locks_i[0][0].depends_mask = 32'h0000_0008; // bit 3
    locks_i[0][0].consumer_mask = 10'b00_0000_0001;
    locks_i[0][0].expected_reads = 37'd2;
    locks_i[0][0].phase_mask = 10'b00_0000_0001;
    locks_i[0][0].max_phase = 6'd0;
    locks_i[0][0].first_chain = 4'd0;

    // Lock 1: local_frame, writer PC [0x200, 0x240), [272, 320), expected_reads=2
    locks_i[0][1] = '0;
    locks_i[0][1].valid = 1'b1;
    locks_i[0][1].producer_kind = 1'b1;
    locks_i[0][1].frame_offset = 32'd272;
    locks_i[0][1].byte_length = 32'd48;
    locks_i[0][1].depends_mask = 32'd0;
    locks_i[0][1].consumer_mask = 10'b00_0000_0001;
    locks_i[0][1].expected_reads = 37'd2;
    locks_i[0][1].phase_mask = 10'b00_0000_0001;
    locks_i[0][1].max_phase = 6'd0;
    locks_i[0][1].first_chain = 4'd0;
    locks_i[0][1].writer_pc_begin = 32'h200;
    locks_i[0][1].writer_pc_end   = 32'h240;
  endtask

  logic rf, spf, gf, gr;
  logic [31:0] gtxn;
  logic [255:0] gdata;

  initial begin
    // =========================================================================
    // T1: Ordinary VLE at EXACT same Frame address as live ext lock -> bypass!
    // =========================================================================
    reset_and_arm(16'd1, 64'd10);
    setup_base_tables();
    issue_ext_move(5'd2, 5'd3, 64'd1, 32'h1111_0001, 32'd0, 32'd64, 1'b1);
    // Ordinary VLE at PC=0x300 (outside [0x100, 0x110)) reading FBASE+0!
    send_vec_read(16'd1, FBASE, 32'h300, 32'hffff_ffff, 32'd10, 8'd0, 256'hdead_beef,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || gf || gr) fail_msg("bypass:", "ordinary VLE was hijacked or faulted");
    // Now real preload reads BOTH rows of lock 0 -> proves bypass did NOT consume rem_rows!
    send_vec_read(16'd1, FBASE + 32'd0, 32'h104, 32'hffff_ffff, 32'd11, 8'd0, 256'h1122_3344,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h1111_0001 || gr)
      fail_msg("bypass:", "first ext preload row failed after ordinary VLE bypass");
    send_vec_read(16'd1, FBASE + 32'd32, 32'h108, 32'hffff_ffff, 32'd12, 8'd0, 256'h5566_7788,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h1111_0001 || !gr)
      fail_msg("bypass:", "second ext preload row failed or missed half_release");

    // =========================================================================
    // T2: Local Frame producer via unaligned scalar + vector store + split 2-beat read
    // =========================================================================
    // Write [272..320): 272..287 via 4x4B scalar stores (including cross-32B at 286? Let's do unaligned 272, 276, ..., 288!)
    // Actually write 272..295 (row 0 = 24B spanning 272..287 on line 256 and 288..295 on line 288!):
    // Unaligned 4B scalar store at 286..289 crosses the 32B boundary 288!
    for (int off = 272; off < 286; off += 2) begin
      s_vis_valid_i[0] = 1'b1; s_vis_gen_i[0] = 16'd1; s_vis_pc_i[0] = 32'h204;
      s_vis_addr_i[0] = FBASE + off; s_vis_bc_i[0] = 3'd2;
      step(); s_vis_valid_i[0] = 1'b0;
    end
    // Cross-boundary 4-byte unaligned scalar store at 286..289:
    s_vis_valid_i[0] = 1'b1; s_vis_gen_i[0] = 16'd1; s_vis_pc_i[0] = 32'h208;
    s_vis_addr_i[0] = FBASE + 32'd286; s_vis_bc_i[0] = 3'd4;
    step(); s_vis_valid_i[0] = 1'b0;
    // Remaining bytes of row 0 (290..295) + row 1 (296..319) via vector store on line 288 (mask bits 2..31):
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd1; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'hffff_fffc;
    step(); v_vis_valid_i[0] = 1'b0;

    // Split row 0 beat 0 (line 256, bytes 16..31 = 16B): buffers half, no fill yet.
    send_vec_read(16'd1, FBASE + 32'd256, 32'h120, 32'hffff_0000, 32'd100, 8'd0,
                  {128'hAABB_CCDD_EEFF_0011_2233_4455_6677_8899, 128'h0},
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || gf || gr) fail_msg("local_ok:", "split beat 0 failed or emitted premature fill");

    // Check T6 (age-ordered local store_hold_o) while lock 1 is active with first_read_seq=100!
    store_valid_i[0][0] = 1'b1; store_gen_i[0][0] = 16'd1;
    store_addr_i[0][0] = FBASE + 32'd280; store_mask_i[0][0] = 32'd15;
    store_seq_i[0][0] = 32'd99; // older producer store -> MUST NOT block!
    #1;
    if (store_hold_o[0][0]) fail_msg("age_store:", "older local producer store deadlocked");
    store_seq_i[0][0] = 32'd101; // younger WAR store -> MUST block!
    #1;
    if (!store_hold_o[0][0]) fail_msg("age_store:", "younger WAR store not blocked");
    store_valid_i[0][0] = 1'b0;

    // Split row 0 beat 1 (line 288, bytes 0..7 = 8B): completes row 0 with exact reassembly & txn==0!
    send_vec_read(16'd1, FBASE + 32'd288, 32'h120, 32'h0000_00ff, 32'd100, 8'd1,
                  {192'h0, 64'h1357_2468_9ACE_BDF0},
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'd0 || gr ||
        gdata != {64'h0, 64'h1357_2468_9ACE_BDF0, 128'hAABB_CCDD_EEFF_0011_2233_4455_6677_8899})
      fail_msg("local_ok:", "split beat 1 reassembly mismatch or non-zero txn");

    // Row 1 (line 288, bytes 8..31 = 24B, non-split): completes lock 1 with half_release!
    send_vec_read(16'd1, FBASE + 32'd288, 32'h124, 32'hffff_ff00, 32'd101, 8'd0,
                  {192'hCAFE_BABE_1234_5678_9ABC_DEF0_1111_2222_3333_4444_5555_6666, 64'h0},
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'd0 || !gr)
      fail_msg("local_ok:", "row 1 failed or missed half_release");
    // Younger store MUST now be unblocked!
    store_valid_i[0][0] = 1'b1; store_gen_i[0][0] = 16'd1;
    store_addr_i[0][0] = FBASE + 32'd280; store_mask_i[0][0] = 32'd15; store_seq_i[0][0] = 32'd105;
    #1;
    if (store_hold_o[0][0]) fail_msg("age_store:", "younger store stayed blocked after release");
    store_valid_i[0][0] = 1'b0;

    // =========================================================================
    // T3: Missing 1 byte in local scratch -> MUST fault at rsp_valid_i!
    // =========================================================================
    reset_and_arm(16'd2, 64'd20);
    setup_base_tables();
    // Write only 23 of 24 bytes of row 1 (missing byte 319):
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd2; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'h7fff_ff00; // bit 31 missing!
    step(); v_vis_valid_i[0] = 1'b0;
    send_vec_read(16'd2, FBASE + 32'd288, 32'h124, 32'hffff_ff00, 32'd200, 8'd0, 256'h1,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!spf || gf) fail_msg("local_cov:", "incomplete local row was NOT rejected at rsp");

    // =========================================================================
    // T4: Foreign writer PC outside [0x200, 0x240) -> MUST fault at rsp_valid_i!
    // =========================================================================
    reset_and_arm(16'd3, 64'd30);
    setup_base_tables();
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd3; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'hffff_ff00;
    step(); v_vis_valid_i[0] = 1'b0;
    // Overwrite 2 bytes at 296 with foreign PC 0x280!
    s_vis_valid_i[0] = 1'b1; s_vis_gen_i[0] = 16'd3; s_vis_pc_i[0] = 32'h280;
    s_vis_addr_i[0] = FBASE + 32'd296; s_vis_bc_i[0] = 3'd2;
    step(); s_vis_valid_i[0] = 1'b0;
    send_vec_read(16'd3, FBASE + 32'd288, 32'h124, 32'hffff_ff00, 32'd210, 8'd0, 256'h2,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!spf || gf) fail_msg("local_pc:", "foreign writer PC was NOT rejected at rsp");

    // =========================================================================
    // T5: Unrelated non-preload inbound MOVE clobbers local bytes -> MUST fault!
    // =========================================================================
    reset_and_arm(16'd4, 64'd40);
    setup_base_tables();
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd4; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'hffff_ff00;
    step(); v_vis_valid_i[0] = 1'b0;
    any_in_accept_i = 1'b1; offer_i = 1'b0; accepted_i = 1'b0; ctx_i = 1'b0;
    base_i = FBASE + 32'd288; length_i = 32'd32;
    step(); clear_pulses();
    send_vec_read(16'd4, FBASE + 32'd288, 32'h124, 32'hffff_ff00, 32'd220, 8'd0, 256'h3,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!spf || gf) fail_msg("local_clobber:", "inbound MOVE clobber of local bytes was NOT rejected");

    // =========================================================================
    // T7: Shared local fanout (2 consumer chains, expected_reads=4) -> last reader only!
    // =========================================================================
    reset_and_arm(16'd5, 64'd50);
    setup_base_tables();
    // Share local lock 2 [512..576) across chain 0 side A (k=2) and chain 1 side A (k=2):
    sources_i[0][0].src[0] = '{base:32'd512, stride:32'd32, pc_begin:32'h100, pc_end:32'h110,
                               bytes:6'd32, writable:1'b0, view_begin:32'h100, view_end:32'h110};
    sources_i[0][1].valid = 1'b1; sources_i[0][1].slot = 1'b1; sources_i[0][1].phase = 6'd0;
    sources_i[0][1].k = 32'd2; sources_i[0][1].slice_k = 6'd2;
    sources_i[0][1].src[0] = '{base:32'd512, stride:32'd32, pc_begin:32'h140, pc_end:32'h150,
                               bytes:6'd32, writable:1'b0, view_begin:32'h140, view_end:32'h150};
    sources_i[0][1].src[1] = sources_i[0][0].src[1];
    chain_binds_i[0][0].a_kind = 1'b1; chain_binds_i[0][0].a_lock = 5'd2;
    chain_binds_i[0][1] = '{a_kind:1'b1, a_lock:5'd2, b_kind:1'b1, b_lock:5'd1, first_group:1'b0};
    locks_i[0][2] = '0;
    locks_i[0][2].valid = 1'b1; locks_i[0][2].producer_kind = 1'b1;
    locks_i[0][2].frame_offset = 32'd512; locks_i[0][2].byte_length = 32'd64;
    locks_i[0][2].consumer_mask = 10'b00_0000_0011;
    locks_i[0][2].expected_reads = 37'd4;
    locks_i[0][2].phase_mask = 10'b00_0000_0001; locks_i[0][2].max_phase = 6'd0;
    locks_i[0][2].writer_pc_begin = 32'h200; locks_i[0][2].writer_pc_end = 32'h240;
    // Populate [512..576):
    for (int ln = 0; ln < 2; ln++) begin
      v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd5; v_vis_pc_i[0] = 32'h210;
      v_vis_addr_i[0] = FBASE + 32'd512 + ln * 32; v_vis_mask_i[0] = 32'hffff_ffff;
      step(); v_vis_valid_i[0] = 1'b0;
    end
    // Chain 0 reads 2 rows -> MUST NOT release lock 2!
    send_vec_read(16'd5, FBASE + 32'd512, 32'h104, 32'hffff_ffff, 32'd300, 8'd0, 256'hA1,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gr) fail_msg("fanout:", "chain0 row0 failed or released early");
    send_vec_read(16'd5, FBASE + 32'd544, 32'h104, 32'hffff_ffff, 32'd301, 8'd0, 256'hA2,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gr) fail_msg("fanout:", "chain0 row1 released shared lock early");
    // Younger WAR store MUST STILL BE BLOCKED!
    store_valid_i[0][0] = 1'b1; store_gen_i[0][0] = 16'd5;
    store_addr_i[0][0] = FBASE + 32'd512; store_mask_i[0][0] = 32'd15; store_seq_i[0][0] = 32'd350;
    #1;
    if (!store_hold_o[0][0]) fail_msg("fanout:", "WAR store allowed before second fanout reader finished");
    store_valid_i[0][0] = 1'b0;
    // Chain 1 reads 2 rows -> row 1 releases lock 2!
    send_vec_read(16'd5, FBASE + 32'd512, 32'h144, 32'hffff_ffff, 32'd302, 8'd0, 256'hA1,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gr) fail_msg("fanout:", "chain1 row0 failed or released early");
    send_vec_read(16'd5, FBASE + 32'd544, 32'h144, 32'hffff_ffff, 32'd303, 8'd0, 256'hA2,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || !gr) fail_msg("fanout:", "chain1 row1 failed to release shared lock");

    // =========================================================================
    // T8: Temporal overlap reuse -> stale MOVE MUST NOT satisfy temporally-excluded peer lock!
    // =========================================================================
    reset_and_arm(16'd6, 64'd60);
    setup_base_tables();
    // Lock 3 = temporally-excluded peer of Lock 0 on same dynamic [0..64), chain 1 side A:
    sources_i[0][1].valid = 1'b1; sources_i[0][1].slot = 1'b1; sources_i[0][1].phase = 6'd0;
    sources_i[0][1].k = 32'd2; sources_i[0][1].slice_k = 6'd2;
    sources_i[0][1].src[0] = '{base:32'd0, stride:32'd32, pc_begin:32'h140, pc_end:32'h150,
                               bytes:6'd32, writable:1'b0, view_begin:32'h140, view_end:32'h150};
    chain_binds_i[0][1] = '{a_kind:1'b0, a_lock:5'd3, b_kind:1'b1, b_lock:5'd1, first_group:1'b0};
    locks_i[0][0].is_dynamic = 1'b1;
    locks_i[0][0].temporal_excl_mask[3] = 1'b1;
    locks_i[0][3] = locks_i[0][0];
    locks_i[0][3].consumer_mask = 10'b00_0000_0010;
    locks_i[0][3].first_chain = 4'd1;
    locks_i[0][3].temporal_excl_mask = 32'd0;
    locks_i[0][3].temporal_excl_mask[0] = 1'b1;
    // Issue ONE MOVE -> lock 0 claims & completes (claiming also excludes lock 3 and reclaims slot!):
    issue_ext_move(5'd2, 5'd3, 64'd1, 32'h2222_0001, 32'd0, 32'd64, 1'b1);
    send_vec_read(16'd6, FBASE + 32'd0, 32'h104, 32'hffff_ffff, 32'd400, 8'd0, 256'h1,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf) fail_msg("temporal:", "lock 0 row 0 failed");
    send_vec_read(16'd6, FBASE + 32'd32, 32'h104, 32'hffff_ffff, 32'd401, 8'd0, 256'h2,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || !gr) fail_msg("temporal:", "lock 0 row 1 failed");
    // Now lock 3 attempts to read WITHOUT a fresh MOVE -> MUST FAULT!
    send_vec_read(16'd6, FBASE + 32'd0, 32'h144, 32'hffff_ffff, 32'd402, 8'd0, 256'h3,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!rf || gf) fail_msg("temporal:", "temporally-excluded lock 3 reused stale MOVE");

    // =========================================================================
    // T9: Decoupled same-event_id pool + exact alloc_key wait + depends_mask + untaken branch
    // =========================================================================
    reset_and_arm(16'd7, 64'd70);
    setup_base_tables();
    // Lock 4 on [1024..1088) using SAME action=2, SAME event=3 (AT-05a dynamic half 1!):
    sources_i[0][1].valid = 1'b1; sources_i[0][1].slot = 1'b1; sources_i[0][1].phase = 6'd0;
    sources_i[0][1].k = 32'd1; sources_i[0][1].slice_k = 6'd1;
    sources_i[0][1].src[0] = '{base:32'd1024, stride:32'd32, pc_begin:32'h140, pc_end:32'h150,
                               bytes:6'd32, writable:1'b0, view_begin:32'h140, view_end:32'h150};
    chain_binds_i[0][1] = '{a_kind:1'b0, a_lock:5'd4, b_kind:1'b1, b_lock:5'd1, first_group:1'b0};
    locks_i[0][4] = locks_i[0][0];
    locks_i[0][4].frame_offset = 32'd1024; locks_i[0][4].byte_length = 32'd32;
    locks_i[0][4].expected_reads = 37'd1; locks_i[0][4].consumer_mask = 10'b00_0000_0010;
    locks_i[0][4].first_chain = 4'd1;
    // Extra dependency bit 5 on lock 1 to prove depends_mask enforcement!
    locks_i[0][1].depends_mask = 32'h0000_0020; // bit 5 not consumed yet!
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd7; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'hffff_ff00;
    step(); v_vis_valid_i[0] = 1'b0;
    send_vec_read(16'd7, FBASE + 32'd288, 32'h124, 32'hffff_ff00, 32'd500, 8'd0, 256'h4,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!rf || gf) fail_msg("deps_wait:", "local lock authorized before depends_mask satisfied");

    // Submit Half 0 (seq=1) + wait ONLY seq=1, then submit Half 1 (seq=2) on SAME event_id=3 WITHOUT wait!
    // Clear consumed_i[0][3] on resubmit (just like cu_tile_issue.sv:374 does!).
    issue_ext_move(5'd2, 5'd3, 64'd1, 32'h3333_0001, 32'd0, 32'd64, 1'b1);
    consumed_i[0][3] = 1'b0; // cu_tile_issue clears consumed[event_id] on resubmit!
    issue_ext_move(5'd2, 5'd3, 64'd2, 32'h3333_0002, 32'd1024, 32'd32, 1'b0);
    // Half 0 MUST STILL SUCCEED because its alloc_key wait was permanently latched!
    send_vec_read(16'd7, FBASE + 32'd0, 32'h104, 32'hffff_ffff, 32'd501, 8'd0, 256'h5,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h3333_0001)
      fail_msg("deps_wait:", "AT-05a Half 0 lost permanent wait latch after Half 1 resubmit");
    // Half 1 (unwaited!) MUST FAULT!
    send_vec_read(16'd7, FBASE + 32'd1024, 32'h144, 32'hffff_ffff, 32'd502, 8'd0, 256'h6,
                  rf, spf, gf, gtxn, gdata, gr);
    if (!rf || gf) fail_msg("deps_wait:", "AT-05a unwaited Half 1 was wrongly authorized");
    // Finish Half 0 row 1 -> Half 1 stays unclaimed (untaken branch), busy_o MUST be 0!
    send_vec_read(16'd7, FBASE + 32'd32, 32'h104, 32'hffff_ffff, 32'd503, 8'd0, 256'h7,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || !gr) fail_msg("deps_wait:", "Half 0 row 1 failed");
    #1;
    if (busy_o[0]) fail_msg("deps_wait:", "untaken Half 1 kept busy_o high");
    // Phase release reclaims untaken Half 1 slot!
    phase_rel_i[0] = 1'b1;
    step();
    phase_rel_i[0] = 1'b0;
    if (dut.ext_mv[0][0].valid || dut.ext_mv[0][1].valid)
      fail_msg("deps_wait:", "phase_rel did not reclaim untaken ext_mv slot");

    // =========================================================================
    // T10: Multi-phase shared external & local source locks (BLOCKER-1 regression)
    // =========================================================================
    reset_and_arm(16'd8, 64'd80);
    setup_base_tables();
    // Use clean 32B aligned local B [288..352) for both Chain 0 (phase 0) and Chain 1 (phase 1).
    sources_i[0][0].src[1].base = 32'd288;
    sources_i[0][0].src[1].stride = 32'd32;
    sources_i[0][0].src[1].bytes = 6'd32;
    locks_i[0][1].frame_offset = 32'd288;
    locks_i[0][1].byte_length = 32'd64;
    // Chain 0 in phase 0, Chain 1 in phase 1, both sharing external lock 0 (A) and local lock 1 (B)!
    sources_i[0][1] = sources_i[0][0];
    sources_i[0][1].phase = 6'd1;
    sources_i[0][1].k = 32'd2;
    sources_i[0][1].slice_k = 6'd2;
    sources_i[0][1].src[0].pc_begin = 32'h140; sources_i[0][1].src[0].pc_end = 32'h150;
    sources_i[0][1].src[1].pc_begin = 32'h160; sources_i[0][1].src[1].pc_end = 32'h170;
    chain_binds_i[0][1] = '{a_kind:1'b0, a_lock:5'd0, b_kind:1'b1, b_lock:5'd1, first_group:1'b0};
    locks_i[0][0].consumer_mask = 10'b00_0000_0011;
    locks_i[0][0].expected_reads = 37'd4;
    locks_i[0][0].phase_mask = 10'b00_0000_0011;
    locks_i[0][0].max_phase = 6'd1;
    locks_i[0][1].consumer_mask = 10'b00_0000_0011;
    locks_i[0][1].expected_reads = 37'd4;
    locks_i[0][1].phase_mask = 10'b00_0000_0011;
    locks_i[0][1].max_phase = 6'd1;
    // Populate local B [288..352) via vector stores inside writer PC [0x200..0x240)
    v_vis_valid_i[0] = 1'b1; v_vis_gen_i[0] = 16'd8; v_vis_pc_i[0] = 32'h210;
    v_vis_addr_i[0] = FBASE + 32'd288; v_vis_mask_i[0] = 32'hffff_ffff;
    step();
    v_vis_addr_i[0] = FBASE + 32'd320; v_vis_mask_i[0] = 32'hffff_ffff;
    step();
    v_vis_valid_i[0] = 1'b0;
    // Issue & wait external A MOVE (txn 0x0 — 0-indexed!)
    issue_ext_move(5'd2, 5'd3, 64'd1, 32'h0000_0000, 32'd0, 32'd64, 1'b1);
    // Phase 0 reads 2 rows of A and 2 rows of B -> locks stay active (rem_rows=2), NO half_release yet!
    send_vec_read(16'd8, FBASE + 32'd0, 32'h104, 32'hffff_ffff, 32'd600, 8'd0, 256'h10,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p0 A row 0 failed");
    send_vec_read(16'd8, FBASE + 32'd32, 32'h104, 32'hffff_ffff, 32'd601, 8'd0, 256'h11,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p0 A row 1 failed");
    send_vec_read(16'd8, FBASE + 32'd288, 32'h124, 32'hffff_ffff, 32'd602, 8'd0, 256'h12,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p0 B row 0 failed");
    send_vec_read(16'd8, FBASE + 32'd320, 32'h124, 32'hffff_ffff, 32'd603, 8'd0, 256'h13,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p0 B row 1 failed");
    // At end of Phase 0 (phase_ordinal=0 < max_phase=1): busy_o MUST be 0 so Phase 0 can release!
    #1;
    if (busy_o[0]) fail_msg("multiphase:", "busy_o deadlocked Phase 0 for multi-phase lock");
    // Release Phase 0 -> must NOT wipe loc_valid or reclaim ext_mv!
    phase_rel_i[0] = 1'b1;
    step();
    phase_rel_i[0] = 1'b0;
    // Between phases (idle phase_ordinal=6'h3f): busy_o MUST be 1 (preventing early Task close) AND
    // store_block_o MUST still protect both A and B against younger stores!
    phase_i[0] = 64'd0; phase_ordinal_i[0] = 6'h3f;
    store_valid_i[0][0] = 1'b1; store_gen_i[0][0] = 16'd8;
    store_addr_i[0][0] = FBASE + 32'd296; store_mask_i[0][0] = 32'd15; store_seq_i[0][0] = 32'd610;
    #1;
    if (!busy_o[0]) fail_msg("multiphase:", "idle busy_o failed to block Task close on open lock");
    if (!store_hold_o[0][0]) fail_msg("multiphase:", "inter-phase younger store not blocked on shared local B");
    store_valid_i[0][0] = 1'b0;
    // Open Phase 1 -> read remaining 2 rows of A and 2 rows of B; half_release fires on row 1 of each!
    phase_i[0] = 64'd81; phase_ordinal_i[0] = 6'd1;
    incarnation_i[0][1] = 64'd1;
    send_vec_read(16'd8, FBASE + 32'd0, 32'h144, 32'hffff_ffff, 32'd620, 8'd0, 256'h20,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p1 A row 0 failed");
    send_vec_read(16'd8, FBASE + 32'd32, 32'h144, 32'hffff_ffff, 32'd621, 8'd0, 256'h21,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || !gr) fail_msg("multiphase:", "p1 A final row missing half_release");
    send_vec_read(16'd8, FBASE + 32'd288, 32'h164, 32'hffff_ffff, 32'd622, 8'd0, 256'h22,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || gr) fail_msg("multiphase:", "p1 B row 0 failed (loc_valid wiped?)");
    send_vec_read(16'd8, FBASE + 32'd320, 32'h164, 32'hffff_ffff, 32'd623, 8'd0, 256'h23,
                  rf, spf, gf, gtxn, gdata, gr);
    if (rf || spf || !gf || gtxn != 32'h0 || !gr) fail_msg("multiphase:", "p1 B final row missing half_release");
    #1;
    if (busy_o[0]) fail_msg("multiphase:", "busy_o stuck high after final Phase 1 close");

    $display("V4_11_PASS tb_cu_v4_operand_ingress");
    $finish;
  end
endmodule
