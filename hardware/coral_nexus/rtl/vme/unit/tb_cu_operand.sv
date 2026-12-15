// T009 unit boundary: drive MOVE / WAIT and vector returns, receive the real
// store's data at the RS interface. Consume and VMERT are stimulus, not PE work.
`timescale 1ns/1ps
`ifdef CN_CU_R5_EXEC
`include "cu_r5_slice.svh"
// T030 R5 unit boundary: drive real cu_r5_operand_ingress and two physical
// cu_r5_operand_store instances (instances 0 and 2) using exact R5 types.
module tb_cu_operand;
  import cu_r5_slice_pkg::*;

  localparam logic [31:0] FRAME_BASE = 32'h0001_0000;
  localparam logic [63:0] TEXT_BASE0 = 64'h0000_0000_0000_1000;
  localparam logic [63:0] TEXT_BASE1 = 64'h0000_0000_0000_2000;
  localparam logic [3:0]  ROUTE0     = 4'b0001;
  localparam logic [3:0]  ROUTE2     = 4'b0100;

  bit clk, rst_n, flush, trace_on;
  bit [1:0] live, entry, cancel, stream;
  bit [1:0][15:0] generation;
  bit [1:0][63:0] phase;
  bit [1:0][5:0]  phase_ordinal;
  bit [1:0][1:0][3:0] mapping;
  source_t sources[2][10];
  bit [1:0][9:0][63:0] incarnation;
  bit [31:0] frame_base;
  bit [1:0][63:0] text_base;

  // Ingress MOVE interface
  bit offer, accepted, move_ctx;
  bit [31:0] move_txn, move_base, move_length;
  bit [4:0]  move_event;
  bit [1:0][31:0] consumed;
  wire allow;
  bit [1:0] placed = 2'b11;
  bit [1:0][63:0] arena = {64'd7,64'd6};
  bit [1:0][1:0] store_valid;
  bit [1:0][1:0][15:0] store_gen;
  bit [1:0][1:0][31:0] store_addr, store_mask;
  wire [1:0][1:0] store_hold;
  bit watch_last_reader;
  bit [31:0] move_pc = 4;

  // Ingress DBus request / response interface
  bit req_fire, req_ctx;
  bit [15:0] req_gen;
  bit [31:0] req_addr, req_pc, req_mask, req_seq;
  bit [7:0]  req_sub;
  bit rsp_valid, rsp_ctx, rsp_match;
  bit [15:0] rsp_gen;
  bit [31:0] rsp_seq, rsp_mask;
  bit [7:0]  rsp_sub;
  bit [255:0] rsp_data;
  wire stall, ingress_fault;
  wire [1:0] ingress_busy;
  fill_t fill;

  // Store RS / settlement / commit interface (0 -> INSTANCE 0, 1 -> INSTANCE 2)
  mac_t [3:0] mac_settle;
  supply_t supply;
  always_comb begin
    supply.stream = stream;
    supply.cancel = cancel;
    supply.phase  = phase;
    supply.fill   = fill;
    supply.mac    = mac_settle;
  end

  bit [1:0] rs_mac, consume, commit_valid;
  bit [1:0][63:0] rs_tag, commit_tag;
  bit [1:0][2:0]  rs_tk;
  bit [1:0][31:0] rs_txn;
  wire fill_ready0, busy0, fault0, mac_ready0, preload0;
  wire fill_ready2, busy2, fault2, mac_ready2, preload2;
  wire [511:0] a0, b0, a2, b2;
  wire fill_ready = fill_ready0 | fill_ready2;

  cu_r5_operand_ingress u_ingress (
    .clk, .rst_n, .live_i(live), .entry_i(entry), .cancel_i(cancel), .stream_i(stream),
    .generation_i(generation), .phase_i(phase), .phase_ordinal_i(phase_ordinal),
    .mapping_i(mapping), .sources_i(sources), .incarnation_i(incarnation),
    .frame_base_i(frame_base), .text_base_i(text_base),
    .frame_valid_i(placed), .frame_gen_i(arena), .frame_size_i({2{64'd8192}}),
    .store_valid_i(store_valid), .store_gen_i(store_gen), .store_addr_i(store_addr),
    .store_mask_i(store_mask), .store_hold_o(store_hold),
    .offer_i(offer), .accepted_i(accepted), .ctx_i(move_ctx),
    .move_txn_i(move_txn), .base_i(move_base), .length_i(move_length), .move_pc_i(move_pc),
    .event_i(move_event), .consumed_i(consumed), .allow_o(allow),
    .req_fire_i(req_fire), .req_ctx_i(req_ctx), .req_gen_i(req_gen),
    .req_addr_i(req_addr), .req_pc_i(req_pc), .req_mask_i(req_mask),
    .req_seq_i(req_seq), .req_sub_i(req_sub),
    .rsp_valid_i(rsp_valid), .rsp_ctx_i(rsp_ctx), .rsp_match_i(rsp_match),
    .rsp_gen_i(rsp_gen), .rsp_seq_i(rsp_seq), .rsp_mask_i(rsp_mask),
    .rsp_sub_i(rsp_sub), .rsp_data_i(rsp_data),
    .stall_o(stall), .fault_o(ingress_fault), .busy_o(ingress_busy),
    .fill_o(fill), .fill_ready_i(fill_ready)
  );

  cu_r5_operand_store #(.INSTANCE(0), .CHECK_TXN(1)) u_store0 (
    .clk, .rst_n, .flush_i(flush), .generation_i(generation), .supply_i(supply),
    .rs_mac_i(rs_mac[0]), .rs_tag_i(rs_tag[0]), .rs_tk_i(rs_tk[0]), .rs_txn_i(rs_txn[0]),
    .consume_i(consume[0]), .commit_valid_i(commit_valid[0]), .commit_tag_i(commit_tag[0]),
    .fill_ready_o(fill_ready0), .busy_o(busy0), .fault_o(fault0),
    .mac_ready_o(mac_ready0), .preload_o(preload0), .a_o(a0), .b_o(b0)
  );

  cu_r5_operand_store #(.INSTANCE(2), .CHECK_TXN(1)) u_store2 (
    .clk, .rst_n, .flush_i(flush), .generation_i(generation), .supply_i(supply),
    .rs_mac_i(rs_mac[1]), .rs_tag_i(rs_tag[1]), .rs_tk_i(rs_tk[1]), .rs_txn_i(rs_txn[1]),
    .consume_i(consume[1]), .commit_valid_i(commit_valid[1]), .commit_tag_i(commit_tag[1]),
    .fill_ready_o(fill_ready2), .busy_o(busy2), .fault_o(fault2),
    .mac_ready_o(mac_ready2), .preload_o(preload2), .a_o(a2), .b_o(b2)
  );

  int cycle;
  int alias_stalls, staging_stalls, reader_stalls;
  bit [31:0] seqno, next_tag_seq;
  bit expect_fill, expect_fault_any, saw_fault_in_op;
  bit expect_alias_stall, expect_half_rel, check_half_rel;
  bit [1:0] watch_write_not_ready;
  bit [1:0][1:0] expect_release;
  bit [1:0] check_release;
  fill_t expected_fill;

  // Independent per-store staging tracker driven ONLY from accepted fill handoffs.
  bit [1:0] staged;
  fill_t pending_fill[2];
  int pending_word[2];
  int pending_min_words[2];

  always #5 clk = !clk;
  task automatic tick; @(negedge clk); endtask

  task automatic ck(input logic ok, input string msg);
    if (ok !== 1'b1)
      $fatal(1, "T030_ASSERT %s cycle=%0d seq=%0d", msg, cycle, seqno);
  endtask

  // ROB tag layout: [0]=ctx, [4:1]=rob_slot, [12:5]=rob_gen, [44:13]=op_seq, [60:45]=ctx_gen.
  function automatic logic [63:0] make_tag(
    input bit c, input logic [3:0] slot4, input logic [7:0] rgen,
    input logic [31:0] op_s, input logic [15:0] cgen
  );
    return {3'd0, cgen, op_s, rgen, slot4, c};
  endfunction

  function automatic logic [7:0] row_byte(
    input logic [15:0] cgen, input bit c, input int tag_id, input bit side,
    input int global_k, input int bidx
  );
    logic [31:0] key, mix;
    key = {cgen[7:0], c, tag_id[4:0], side, global_k[6:0], bidx[4:0], 5'h13};
    mix = (key * 32'h9e37_79b1) ^ 32'h517c_c1b7;
    return mix[23:16] ^ mix[7:0] ^ 8'h3d;
  endfunction

  function automatic logic [255:0] make_row(
    input logic [15:0] cgen, input bit c, input int tag_id, input bit side,
    input int global_k, input int nbytes
  );
    logic [255:0] r;
    r = '0;
    for (int i = 0; i < 32; i++) begin
      if (i < nbytes) r[i*8 +: 8] = row_byte(cgen, c, tag_id, side, global_k, i);
    end
    return r;
  endfunction

  function automatic logic [31:0] span_mask(input int lo, input int count);
    logic [31:0] m;
    m = '0;
    for (int i = 0; i < count; i++) m[lo + i] = 1'b1;
    return m;
  endfunction

  function automatic source_t mk_source(
    input bit valid_v, input bit slot_v, input int phase_v, input int k_v, input int slice_k_v,
    input logic [31:0] a_base, input logic [31:0] a_stride, input int a_bytes,
    input logic [31:0] a_pc0, input logic [31:0] a_pc1,
    input logic [31:0] b_base, input logic [31:0] b_stride, input int b_bytes,
    input logic [31:0] b_pc0, input logic [31:0] b_pc1
  );
    source_t s;
    s = '0;
    s.valid          = valid_v;
    s.slot           = slot_v;
    s.phase          = phase_v[5:0];
    s.k              = k_v[31:0];
    s.slice_k        = slice_k_v[5:0];
    s.src[0].base    = a_base;
    s.src[0].stride  = a_stride;
    s.src[0].bytes   = a_bytes[5:0];
    s.src[0].pc_begin = a_pc0;
    s.src[0].pc_end     = a_pc1;
    s.src[0].writable   = 1'b0;
    s.src[0].view_begin = a_pc0;
    s.src[0].view_end   = a_pc1;
    s.src[1].base       = b_base;
    s.src[1].stride     = b_stride;
    s.src[1].bytes      = b_bytes[5:0];
    s.src[1].pc_begin   = b_pc0;
    s.src[1].pc_end     = b_pc1;
    s.src[1].writable   = 1'b0;
    s.src[1].view_begin = b_pc0;
    s.src[1].view_end   = b_pc1;
    return s;
  endfunction

  function automatic fragment_t mk_frag(
    input logic [63:0] ph, input logic [63:0] inc, input int sidx,
    input int blk, input bit sl, input int rcnt
  );
    fragment_t f;
    f.phase       = ph;
    f.incarnation = inc;
    f.slice_index = sidx[31:0];
    f.block_id    = blk[5:0];
    f.slot        = sl;
    f.rows        = rcnt[5:0];
    return f;
  endfunction

  // Independent cycle-accurate monitor over both production stores and ingress.
  always @(posedge clk) begin : monitor
    cycle++;
    if (cycle > 30000) $fatal(1, "T030_ASSERT watchdog timeout");
    if (!rst_n) begin
      staged = 2'b00;
      pending_word[0] = 0; pending_word[1] = 0;
      pending_min_words[0] = 0; pending_min_words[1] = 0;
    end else begin
      // Multi-instance route qualification: unselected store must drive fill_ready_o == 0.
      if (fill.route != ROUTE0)
        ck(!fill_ready0, "route: unselected store0 drove fill_ready_o");
      if (fill.route != ROUTE2)
        ck(!fill_ready2, "route: unselected store2 drove fill_ready_o");
      ck(!(fill_ready0 && fill_ready2), "route: two stores drove fill_ready_o simultaneously");

      if (ingress_fault) begin
        saw_fault_in_op = 1'b1;
        ck(expect_fault_any, "reader: unexpected ingress_fault");
      end
      ck(!fault0 && !fault2, "store: unexpected store fault_o");
      if (watch_last_reader) begin
        ck(store_hold[1] == 2'b11, "scratch: early store before last shared handoff");
        if (expect_fill && !stall) $display("T033_FINAL %0d", cycle);
      end

      // Expected fill handoff and backpressure checks.
      if (expect_fill) begin
        ck(fill.route == expected_fill.route, "fill: route mismatch");
        ck(fill.ctx == expected_fill.ctx && fill.gen == expected_fill.gen &&
           fill.fragment == expected_fill.fragment && fill.txn == expected_fill.txn &&
           fill.seq == expected_fill.seq && fill.side == expected_fill.side &&
           fill.row_index == expected_fill.row_index && fill.bytes == expected_fill.bytes &&
           fill.data == expected_fill.data, "fill: metadata or uncollapsed data mismatch");
        ck(stall == !fill_ready, "fill: stall_o must equal !fill_ready");
        if (expect_alias_stall) begin
          ck(stall, "release: alias fill accepted before prior slice released");
          alias_stalls++;
          if (trace_on)
            $display("T031_ALIAS %0d %0d %0d %0d", cycle, fill.fragment.block_id,
                     fill.fragment.incarnation, fill.fragment.slice_index);
        end else if (stall) begin
          staging_stalls++;
        end
        if (!stall && check_half_rel) begin
          ck(u_ingress.half_release === expect_half_rel,
             expect_half_rel ? "reader: half_release missed on final consumer handoff"
                             : "reader: shared source released before second consumer finished");
        end
      end else begin
        ck(fill.route == 4'b0000 && !stall, "split: premature fill or stall when no complete row");
      end

      // Release timing checks when explicitly monitored on VMERT edges.
      if (check_release[0]) begin
        ck(u_store0.release_fire == expect_release[0],
           expect_release[0] != 2'b00
             ? "release: store0 failed to release group when final and earlier refs settled"
             : "release: store0 released group prematurely while refs outstanding or unmatched");
      end
      if (check_release[1]) begin
        ck(u_store2.release_fire == expect_release[1],
           expect_release[1] != 2'b00
             ? "release: store2 failed to release group when final and earlier refs settled"
             : "release: store2 released group prematurely while refs outstanding or unmatched");
      end

      // Trace release edges for Python grader.
      if (trace_on) begin
        for (int g = 0; g < 2; g++) begin
          if (u_store0.release_fire[g])
            $display("T030 %0d R 0 %0d %0d", cycle, g, u_store0.block_q[g]);
          if (u_store2.release_fire[g])
            $display("T030 %0d R 2 %0d %0d", cycle, g, u_store2.block_q[g]);
        end
      end

      // Active-word write schedule check on store 0.
      if (staged[0] && (flush || cancel[pending_fill[0].ctx])) begin
        staged[0] = 1'b0;
      end else if (staged[0]) begin
        ck(u_store0.write_fire && u_store0.l_fire,
           "write: store0 stopped writing before all active words completed");
        ck(!fill_ready0, "write: store0 fill_ready asserted while staging words");
        if (watch_write_not_ready[0] && pending_word[0] < pending_min_words[0])
          ck(!mac_ready0, "write: MAC ready before final active word written");
        ck(int'(u_store0.l_word) == pending_word[0] &&
           u_store0.l_ctx == pending_fill[0].ctx &&
           u_store0.l_gen == pending_fill[0].gen &&
           u_store0.l_phase == pending_fill[0].fragment.phase &&
           u_store0.l_block == pending_fill[0].fragment.block_id &&
           u_store0.l_group == pending_fill[0].fragment.slice_index[0] &&
           u_store0.l_txn == pending_fill[0].txn &&
           u_store0.l_seq == pending_fill[0].seq &&
           u_store0.l_side == pending_fill[0].side &&
           u_store0.l_row == pending_fill[0].row_index &&
           u_store0.l_data == pending_fill[0].data[pending_word[0]*32 +: 32],
           "write: store0 staged word identity or payload mismatch");
        if (trace_on)
          $display("T030 %0d L 0 %0d %0d %0d %0d %0d %0d %08x", cycle,
                   pending_fill[0].fragment.block_id, pending_fill[0].fragment.incarnation,
                   pending_fill[0].fragment.slice_index, pending_fill[0].side,
                   pending_fill[0].row_index, pending_word[0], u_store0.l_data);
        pending_word[0]++;
        if (pending_word[0] == pending_min_words[0]) staged[0] = 1'b0;
      end else begin
        ck(!u_store0.write_fire && !u_store0.l_fire, "write: store0 spurious write_fire");
      end

      // Active-word write schedule check on store 2.
      if (staged[1] && (flush || cancel[pending_fill[1].ctx])) begin
        staged[1] = 1'b0;
      end else if (staged[1]) begin
        ck(u_store2.write_fire && u_store2.l_fire,
           "write: store2 stopped writing before all active words completed");
        ck(!fill_ready2, "write: store2 fill_ready asserted while staging words");
        if (watch_write_not_ready[1] && pending_word[1] < pending_min_words[1])
          ck(!mac_ready2, "write: MAC ready before final active word written");
        ck(int'(u_store2.l_word) == pending_word[1] &&
           u_store2.l_ctx == pending_fill[1].ctx &&
           u_store2.l_gen == pending_fill[1].gen &&
           u_store2.l_phase == pending_fill[1].fragment.phase &&
           u_store2.l_block == pending_fill[1].fragment.block_id &&
           u_store2.l_group == pending_fill[1].fragment.slice_index[0] &&
           u_store2.l_txn == pending_fill[1].txn &&
           u_store2.l_seq == pending_fill[1].seq &&
           u_store2.l_side == pending_fill[1].side &&
           u_store2.l_row == pending_fill[1].row_index &&
           u_store2.l_data == pending_fill[1].data[pending_word[1]*32 +: 32],
           "write: store2 staged word identity or payload mismatch");
        if (trace_on)
          $display("T030 %0d L 2 %0d %0d %0d %0d %0d %0d %08x", cycle,
                   pending_fill[1].fragment.block_id, pending_fill[1].fragment.incarnation,
                   pending_fill[1].fragment.slice_index, pending_fill[1].side,
                   pending_fill[1].row_index, pending_word[1], u_store2.l_data);
        pending_word[1]++;
        if (pending_word[1] == pending_min_words[1]) staged[1] = 1'b0;
      end else begin
        ck(!u_store2.write_fire && !u_store2.l_fire, "write: store2 spurious write_fire");
      end

      // Record accepted fill handoff (after checking prior cycle's staged write).
      if (expect_fill && !stall) begin
        int sidx_inst;
        if (fill.route == ROUTE0) begin
          sidx_inst = 0;
          ck(u_store0.fill_fire && !u_store2.fill_fire, "route: fill_fire mismatch on store0");
          if (watch_write_not_ready[0])
            ck(!mac_ready0, "write: MAC ready on fill_fire before active words written");
        end else begin
          sidx_inst = 1;
          ck(u_store2.fill_fire && !u_store0.fill_fire, "route: fill_fire mismatch on store2");
          if (watch_write_not_ready[1])
            ck(!mac_ready2, "write: MAC ready on fill_fire before active words written");
        end
        pending_fill[sidx_inst]      = fill;
        pending_word[sidx_inst]      = 0;
        pending_min_words[sidx_inst] = (int'(fill.bytes) + 3) / 4;
        staged[sidx_inst]            = 1'b1;
        if (trace_on)
          $display("T030 %0d F %0d %0d %0d %0d %0d %0d %0d %0d %064x", cycle,
                   (sidx_inst == 0 ? 0 : 2), fill.fragment.block_id, fill.fragment.incarnation,
                   fill.fragment.slice_index, fill.side, fill.row_index, fill.bytes,
                   u_ingress.half_release, fill.data);
      end
    end
  end

  // ---- Stimulus helpers (purely boundary pins, zero internal forcing) ----
  task automatic clear_sources(input bit c);
    for (int i = 0; i < 10; i++) sources[c][i] = '0;
  endtask

  task automatic submit_move(
    input bit c, input logic [31:0] txn_v, input logic [31:0] offset_v,
    input logic [31:0] len_v, input logic [4:0] ev_v, input bit mark_consumed
  );
    move_ctx = c; move_txn = txn_v; move_base = frame_base + offset_v;
    move_length = len_v; move_event = ev_v; offer = 1'b1;
    #1;
    ck(allow === 1'b1, "reader: legal MOVE unexpectedly blocked by allow_o");
    accepted = 1'b1;
    tick();
    accepted = 1'b0; offer = 1'b0;
    if (mark_consumed) begin
      consumed[c][ev_v] = 1'b1;
      tick();
    end
  endtask

  task automatic check_move_blocked(
    input bit c, input logic [31:0] txn_v, input logic [31:0] offset_v,
    input logic [31:0] len_v, input logic [4:0] ev_v, input string reason
  );
    move_ctx = c; move_txn = txn_v; move_base = frame_base + offset_v;
    move_length = len_v; move_event = ev_v; offer = 1'b1; accepted = 1'b0;
    #1;
    ck(allow === 1'b0, reason);
    reader_stalls++;
    tick();
    offer = 1'b0;
  endtask

  // Independent scalar and masked vector offers can refer to the same bytes.
  // Neither offer is fed back as an accepted store into the input fixture.
  task automatic offer_writes(input bit c, input logic [31:0] off, line_off, mask);
    store_gen[c] = {2{generation[c]}};
    store_addr[c][0] = frame_base + off;
    store_addr[c][1] = frame_base + line_off;
    store_mask[c][0] = 32'd3;
    store_mask[c][1] = mask;
    store_valid[c] = 2'b11;
  endtask

  task automatic probe_writes(input logic [1:0] expected, input string reason);
    #1; ck(store_hold[1] == expected && !ingress_fault, reason);
    tick(); store_valid = '0;
  endtask

  task automatic drive_beat_req(
    input bit c, input logic [15:0] g, input logic [31:0] addr_v,
    input logic [31:0] pc_v, input logic [31:0] mask_v, input logic [31:0] seq_v,
    input logic [7:0] sub_v
  );
    req_fire = 1'b1; req_ctx = c; req_gen = g; req_addr = addr_v;
    req_pc = pc_v; req_mask = mask_v; req_seq = seq_v; req_sub = sub_v;
    tick();
    req_fire = 1'b0;
  endtask

  // Drive one valid row read (automatically splits across 2 aligned 32B lines when needed).
  // Sentinel bytes (0xA5) fill unmasked lanes to prove exact byte masking & zero-padding.
  task automatic read_row(
    input bit c, input int blk, input bit side, input int global_k, input int tag_id,
    input logic [31:0] txn_v, input logic [3:0] route_v,
    input logic [31:0] pc_rel, input int nbytes, input logic [31:0] byte_off,
    input fragment_t frag_v, input bit check_rel, input bit exp_rel,
    input bit hold_alias_only
  );
    logic [255:0] row_data, line0_data, line1_data;
    logic [31:0] abs_start, line0, line1, m0, m1, my_seq;
    int off0, n0, n1;
    row_data  = make_row(generation[c], c, tag_id, side, global_k, nbytes);
    abs_start = frame_base + byte_off;
    line0     = {abs_start[31:5], 5'd0};
    off0      = int'(abs_start[4:0]);
    n0        = (off0 + nbytes <= 32) ? nbytes : (32 - off0);
    n1        = nbytes - n0;
    m0        = span_mask(off0, n0);
    m1        = (n1 > 0) ? span_mask(0, n1) : 32'd0;
    line0_data = {32{8'hA5}};
    line1_data = {32{8'h5A}};
    for (int i = 0; i < n0; i++) line0_data[(off0 + i)*8 +: 8] = row_data[i*8 +: 8];
    for (int i = 0; i < n1; i++) line1_data[i*8 +: 8]          = row_data[(n0 + i)*8 +: 8];
    seqno++;
    my_seq = seqno;

    if (n1 > 0) begin
      // First beat of split row: must NOT produce a fill or stall.
      drive_beat_req(c, generation[c], line0, text_base[c][31:0] + pc_rel, m0, my_seq, 8'd0);
      expect_fill = 1'b0; check_half_rel = 1'b0;
      rsp_valid = 1'b1; rsp_ctx = c; rsp_match = 1'b1; rsp_gen = generation[c];
      rsp_seq = my_seq; rsp_mask = m0; rsp_sub = 8'd0; rsp_data = line0_data;
      tick();
      rsp_valid = 1'b0;
      tick(); // verify held split row persists across an idle cycle
      // Second beat completes the 22B/24B split row.
      line1 = line0 + 32'd32;
      drive_beat_req(c, generation[c], line1, text_base[c][31:0] + pc_rel, m1, my_seq, 8'd1);
      rsp_valid = 1'b1; rsp_ctx = c; rsp_match = 1'b1; rsp_gen = generation[c];
      rsp_seq = my_seq; rsp_mask = m1; rsp_sub = 8'd1; rsp_data = line1_data;
    end else begin
      drive_beat_req(c, generation[c], line0, text_base[c][31:0] + pc_rel, m0, my_seq, 8'd0);
      rsp_valid = 1'b1; rsp_ctx = c; rsp_match = 1'b1; rsp_gen = generation[c];
      rsp_seq = my_seq; rsp_mask = m0; rsp_sub = 8'd0; rsp_data = line0_data;
    end

    expected_fill = '{
      route:     route_v,
      ctx:       c,
      gen:       generation[c],
      fragment:  frag_v,
      txn:       txn_v,
      seq:       my_seq,
      side:      side,
      row_index: 5'(global_k % int'(sources[c][blk].slice_k)),
      bytes:     nbytes[5:0],
      data:      row_data
    };
    expect_fill    = 1'b1;
    check_half_rel = check_rel;
    expect_half_rel = exp_rel;
    if (!hold_alias_only) begin
      #1;
      while (stall) begin
        tick();
        #1;
      end
      tick();
      rsp_valid = 1'b0; expect_fill = 1'b0; check_half_rel = 1'b0;
    end
  endtask

  task automatic finish_held_read;
    #1;
    while (stall) begin
      tick();
      #1;
    end
    tick();
    rsp_valid = 1'b0; expect_fill = 1'b0; check_half_rel = 1'b0;
  endtask

  // Drive one rejected single-beat read and require fault_o on req or rsp edge without fill.
  task automatic read_expect_fault(
    input bit c, input logic [15:0] r_gen, input logic [15:0] s_gen,
    input logic [31:0] addr_v, input logic [31:0] pc_v,
    input logic [31:0] r_mask, input logic [31:0] s_mask, input bit s_match,
    input string msg
  );
    logic [31:0] my_seq;
    seqno++;
    my_seq = seqno;
    expect_fill = 1'b0; expect_fault_any = 1'b1; saw_fault_in_op = 1'b0;
    drive_beat_req(c, r_gen, addr_v, pc_v, r_mask, my_seq, 8'd0);
    rsp_valid = 1'b1; rsp_ctx = c; rsp_match = s_match; rsp_gen = s_gen;
    rsp_seq = my_seq; rsp_mask = s_mask; rsp_sub = 8'd0; rsp_data = {32{8'hEE}};
    tick();
    ck(saw_fault_in_op, msg);
    if (s_gen != r_gen) begin
      // A wrong echo cannot discharge the live request. Return the real
      // transaction with a failed outcome before offering another read.
      rsp_gen = r_gen; rsp_match = 0;
      tick();
    end
    rsp_valid = 1'b0; expect_fault_any = 1'b0;
  endtask

  task automatic wait_store_idle_stage(input int inst_idx);
    int guard;
    guard = 0;
    while (staged[inst_idx] && guard < 12) begin
      tick();
      guard++;
    end
    ck(!staged[inst_idx], "write: staging did not finish within 8 cycles");
  endtask

  task automatic settle_mac(
    input int lane, input logic [3:0] route_v, input bit preload_v,
    input logic [63:0] tag_v, input fragment_t frag_v,
    input logic [31:0] txn_v, input int row_idx, input bit tk2_v
  );
    mac_settle[lane] = '{
      route:     route_v,
      preload:   preload_v,
      tag:       tag_v,
      fragment:  frag_v,
      txn:       txn_v,
      row_index: row_idx[4:0],
      tk2:       tk2_v
    };
    tick();
    mac_settle[lane] = '0;
  endtask

  task automatic consume_and_check(
    input int inst_idx, input logic [63:0] tag_v, input logic [2:0] tk_v,
    input logic [31:0] txn_v, input logic [511:0] exp_a, input logic [511:0] exp_b,
    input int blk, input int inc_v, input int sidx_v, input int ridx_v, input bit verify_oneshot
  );
    logic rdy, pre;
    logic [511:0] got_a, got_b;
    rs_mac[inst_idx] = 1'b1; rs_tag[inst_idx] = tag_v;
    rs_tk[inst_idx]  = tk_v; rs_txn[inst_idx] = txn_v;
    #1;
    rdy   = (inst_idx == 0) ? mac_ready0 : mac_ready2;
    pre   = (inst_idx == 0) ? preload0   : preload2;
    got_a = (inst_idx == 0) ? a0         : a2;
    got_b = (inst_idx == 0) ? b0         : b2;
    ck(rdy === 1'b1 && pre === 1'b1, "tag: authenticated ready preload MAC not offered");
    ck(got_a === exp_a && got_b === exp_b,
       "write: delivered A/B payload or TK1 upper-zero mismatch");
    consume[inst_idx] = 1'b1;
    tick();
    if (trace_on)
      $display("T030 %0d C %0d %0d %0d %0d %0d %0d %0128x %0128x", cycle,
               (inst_idx == 0 ? 0 : 2), blk, inc_v, sidx_v, ridx_v, tk_v, got_a, got_b);
    consume[inst_idx] = 1'b0;
    if (verify_oneshot) begin
      // Keep rs_mac asserted with the exact same tag: one-shot consumer must drop mac_ready_o.
      #1;
      rdy = (inst_idx == 0) ? mac_ready0 : mac_ready2;
      ck(rdy === 1'b0, "tag: consumed MAC remained ready (not one-shot)");
      tick();
    end
    rs_mac[inst_idx] = 1'b0;
  endtask

  task automatic send_commit(
    input int inst_idx, input logic [63:0] tag_v, input logic [1:0] exp_rel
  );
    commit_valid[inst_idx]   = 1'b1;
    commit_tag[inst_idx]     = tag_v;
    check_release[inst_idx]  = 1'b1;
    expect_release[inst_idx] = exp_rel;
    tick();
    commit_valid[inst_idx]   = 1'b0;
    check_release[inst_idx]  = 1'b0;
    expect_release[inst_idx] = 2'b00;
  endtask

  initial begin
    // Contract wire-width assertions.
    if ($bits(supply_t) != 1778) $fatal(1, "T030_ASSERT supply_t width %0d != 1778", $bits(supply_t));
    if ($bits(reply_t)  != 9)    $fatal(1, "T030_ASSERT reply_t width %0d != 9", $bits(reply_t));

    frame_base     = FRAME_BASE;
    text_base[0]   = TEXT_BASE0;
    text_base[1]   = TEXT_BASE1;
    generation[0]  = 16'h052c;
    generation[1]  = 16'h3141;
    mapping[0][0]  = ROUTE0; mapping[0][1] = ROUTE2;
    mapping[1][0]  = ROUTE0; mapping[1][1] = ROUTE2;
    seqno          = 32'h8000_0100;
    next_tag_seq   = 32'h0000_0400;
    clear_sources(0); clear_sources(1);
    tick();
    rst_n = 1'b1;
    tick();
    ck(!busy0 && !busy2 && ingress_busy == 2'b00, "cancel: non-zero busy after reset");

    // =========================================================================
    // PHASE 0: Non-stream bypass, ordinary VRF MOVE bypass, authenticated VRF MAC.
    // =========================================================================
    live = 2'b11; stream = 2'b00;
    phase[0] = 64'h1000_0001; phase_ordinal[0] = 6'd0;
    phase[1] = 64'h2000_0001; phase_ordinal[1] = 6'd0;
    incarnation[0][0] = 64'd1; incarnation[1][0] = 64'd1;

    // Non-stream MAC: mac_ready_o == 1, preload_o == 0.
    rs_mac[0] = 1'b1;
    rs_tag[0] = make_tag(1'b1, 4'd1, 8'd1, 32'h10, generation[1]);
    rs_tk[0]  = 3'd2; rs_txn[0] = 32'h1111_0001;
    #1;
    ck(mac_ready0 === 1'b1 && preload0 === 1'b0, "tag: nonstream MAC not ready or preload=1");
    tick();
    rs_mac[0] = 1'b0;

    // Enable stream on ctx 1 with chain 0 at A=[0,120) B=[1024,1134).
    sources[1][0] = mk_source(1'b1, 1'b0, 0, 5, 2,
      32'd0, 32'd24, 24, 32'h100, 32'h110,
      32'd1024, 32'd22, 22, 32'h120, 32'h130);
    stream = 2'b10; entry = 2'b10; tick(); entry = 2'b00;

    // Ordinary VRF MOVE outside preload ranges must not lock ingress.
    submit_move(1'b1, 32'h7000_0001, 32'd4096, 32'd256, 5'd9, 1'b1);
    ck(ingress_busy[1] === 1'b0, "reader: ordinary VRF MOVE locked ingress busy");
    // Non-preload read outside preload PCs passes silently (no fill, no fault).
    seqno++;
    drive_beat_req(1'b1, generation[1], frame_base + 32'd4096,
                   text_base[1][31:0] + 32'h700, 32'hffff_ffff, seqno, 8'd0);
    rsp_valid = 1'b1; rsp_ctx = 1'b1; rsp_match = 1'b1; rsp_gen = generation[1];
    rsp_seq = seqno; rsp_mask = 32'hffff_ffff; rsp_sub = 8'd0; rsp_data = 256'h1234;
    tick(); rsp_valid = 1'b0;

    // Unauthenticated MAC in streaming program must stall (mac_ready_o == 0).
    begin : blk_vrf_mac_check
      logic [63:0] unauth_tag, vrf_tag;
      fragment_t f0;
      f0 = mk_frag(phase[1], 64'd1, 0, 0, 1'b0, 2);
      unauth_tag = make_tag(1'b1, 4'd2, 8'd1, 32'h11, generation[1]);
      rs_mac[0] = 1'b1; rs_tag[0] = unauth_tag; rs_tk[0] = 3'd2; rs_txn[0] = 32'h2222_0001;
      #1;
      ck(mac_ready0 === 1'b0, "tag: unauthenticated MAC reported ready");
      tick();
      // Authenticated VRF MAC (preload=0): mac_ready_o == 1, preload_o == 0, one-shot after consume.
      vrf_tag = make_tag(1'b1, 4'd3, 8'd1, 32'h12, generation[1]);
      settle_mac(0, ROUTE0, 1'b0, vrf_tag, f0, 32'h2222_0002, 0, 1'b1);
      rs_tag[0] = vrf_tag; rs_txn[0] = 32'h2222_0002;
      #1;
      ck(mac_ready0 === 1'b1 && preload0 === 1'b0, "tag: authenticated VRF MAC misclassified");
      consume[0] = 1'b1; tick(); consume[0] = 1'b0;
      #1;
      ck(mac_ready0 === 1'b0, "tag: consumed VRF MAC remained ready (not one-shot)");
      rs_mac[0] = 1'b0; tick();
      send_commit(0, vrf_tag, 2'b00);
    end

    // =========================================================================
    // PHASE 1: Negative guards (unconsumed MOVE, stale gen, invalid mask on
    //          single & held split 22B row), cross-context isolation & cancel/resume.
    // =========================================================================
    // Also load a live row for ctx 0 on store 2 so we verify cancelling ctx 1 isolates ctx 0.
    sources[0][0] = mk_source(1'b1, 1'b1, 0, 2, 2,
      32'd6144, 32'd32, 32, 32'h040, 32'h050,
      32'd7168, 32'd32, 32, 32'h060, 32'h070);
    stream = 2'b11; entry = 2'b01; tick(); entry = 2'b00;
    submit_move(1'b0, 32'h6000_0001, 32'd6144, 32'd64, 5'd0, 1'b1);
    read_row(1'b0, 0, 1'b0, 0, 10, 32'h6000_0001, ROUTE2, 32'h040, 32, 32'd6144,
             mk_frag(phase[0], 64'd1, 0, 0, 1'b1, 2), 1'b0, 1'b0, 1'b0);
    wait_store_idle_stage(1);
    ck(busy2 === 1'b1 && ingress_busy[0] === 1'b1, "cancel: ctx0 setup not live");

    // Submit ctx 1 MOVEs WITHOUT marking consumed_i yet.
    submit_move(1'b1, 32'h7000_0010, 32'd0, 32'd120, 5'd0, 1'b0);
    submit_move(1'b1, 32'h7000_0011, 32'd1024, 32'd110, 5'd1, 1'b0);
    // A occupies [0,120). Both offers target the same aligned bus line.
    offer_writes(1, 118, 96, 32'hff00_0000);
    probe_writes(2'b01, "scratch: adjacency or scalar WAR");
    offer_writes(1, 120, 96, 32'h8080_0000);
    probe_writes(2'b10, "scratch: one active overlapping byte");
    offer_writes(0, 0, 0, '1);
    offer_writes(1, 0, 0, '1);
    #1; ck(store_hold[0] == 0, "scratch: used peer Frame by virtual address");
    probe_writes(2'b11, "scratch: both store ports bypassed live producer");
    placed[1] = 0;
    offer_writes(1, 256, 256, '1);
    probe_writes(2'b11, "scratch: missing physical placement");
    placed[1] = 1;
    offer_writes(1, 32'd8192, 32'd8160, '1);
    expect_fault_any = 1; #1;
    ck(ingress_fault && store_hold[1] == 2'b01, "scratch: out-of-Frame store");
    tick();
    offer_writes(1, 256, 256, '0); #1;
    ck(ingress_fault && store_hold[1] == 2'b10, "scratch: unresolved vector mask");
    tick(); store_valid = 0; expect_fault_any = 0;
    // An older, not-yet-visible store owns the bytes even when no preload
    // has matched. The pending overwrite must not create a circular wait.
    offer_writes(1, 4096, 4096, '1);
    move_ctx = 1; move_base = frame_base + 4096; move_length = 32; move_event = 9;
    offer = 1; accepted = 0; #1;
    ck(!allow && store_hold[1] == 0, "scratch: inbound overtook older store");
    move_base = frame_base + 4128; #1;
    ck(allow && !ingress_fault, "scratch: adjacent inbound did not progress");
    tick(); offer = 0; store_valid = '0;
    // Unconsumed MOVE read must fault.
    read_expect_fault(1'b1, generation[1], generation[1], frame_base,
      text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 24), 1'b1,
      "reader: unconsumed MOVE accepted");
    // Mark both consumed.
    consumed[1][0] = 1'b1; consumed[1][1] = 1'b1; tick();

    // Stale req_gen and stale rsp_gen must fault.
    read_expect_fault(1'b1, generation[1] ^ 16'h8000, generation[1] ^ 16'h8000, frame_base,
      text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 24), 1'b1,
      "reader: stale req_gen accepted");
    read_expect_fault(1'b1, generation[1], generation[1] ^ 16'h0001, frame_base,
      text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 24), 1'b1,
      "reader: stale rsp_gen accepted");

    // Invalid rsp_mask (missing requested byte) & rsp_match=0 must fault without marking row.
    read_expect_fault(1'b1, generation[1], generation[1], frame_base,
      text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 23), 1'b1,
      "reader: invalid rsp_mask accepted");
    read_expect_fault(1'b1, generation[1], generation[1], frame_base,
      text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 24), 1'b0,
      "reader: rsp_match=0 accepted");

    // Unexpected / replayed rsp_valid_i with no held request on a live streaming context must fault.
    expect_fill = 1'b0; expect_fault_any = 1'b1; saw_fault_in_op = 1'b0;
    rsp_valid = 1'b1; rsp_ctx = 1'b1; rsp_match = 1'b1; rsp_gen = generation[1];
    rsp_seq = seqno; rsp_mask = span_mask(0, 24); rsp_sub = 8'd0; rsp_data = {32{8'hCC}};
    tick(); rsp_valid = 1'b0; expect_fault_any = 1'b0;
    ck(saw_fault_in_op, "reader: unexpected replay rsp_valid without request accepted");

    // Valid read of A row 0 (proves rejected faults did not poison row 0), then held split B row 1
    // with invalid mask on beat 1!
    read_row(1'b1, 0, 1'b0, 0, 1, 32'h7000_0010, ROUTE0, 32'h100, 24, 32'd0,
             mk_frag(phase[1], 64'd1, 0, 0, 1'b0, 2), 1'b0, 1'b0, 1'b0);
    begin : blk_split_bad_mask
      logic [31:0] b1_seq;
      seqno++; b1_seq = seqno;
      // Beat 0 of B row 1 (offset 1024+22=1046 -> line 1024 bytes 22..31 = 10B) succeeds and is held.
      drive_beat_req(1'b1, generation[1], frame_base + 32'd1024,
                     text_base[1][31:0] + 32'h120, span_mask(22, 10), b1_seq, 8'd0);
      expect_fill = 1'b0;
      rsp_valid = 1'b1; rsp_ctx = 1'b1; rsp_match = 1'b1; rsp_gen = generation[1];
      rsp_seq = b1_seq; rsp_mask = span_mask(22, 10); rsp_sub = 8'd0; rsp_data = {32{8'h33}};
      tick(); rsp_valid = 1'b0;
      // Beat 1 (line 1056 bytes 0..11 = 12B) returns invalid rsp_mask missing bit 11 -> must fault.
      expect_fault_any = 1'b1; saw_fault_in_op = 1'b0;
      drive_beat_req(1'b1, generation[1], frame_base + 32'd1056,
                     text_base[1][31:0] + 32'h120, span_mask(0, 12), b1_seq, 8'd1);
      rsp_valid = 1'b1; rsp_ctx = 1'b1; rsp_match = 1'b1; rsp_gen = generation[1];
      rsp_seq = b1_seq; rsp_mask = span_mask(0, 11); rsp_sub = 8'd1; rsp_data = {32{8'h44}};
      tick(); rsp_valid = 1'b0; expect_fault_any = 1'b0;
      ck(saw_fault_in_op, "reader: split row beat1 invalid rsp_mask accepted");
    end

    // Start a second fill on store 0 AND hold beat 0 of split B row 1 in ingress, then cancel ctx 1!
    read_row(1'b1, 0, 1'b1, 0, 1, 32'h7000_0011, ROUTE0, 32'h120, 22, 32'd1024,
             mk_frag(phase[1], 64'd1, 0, 0, 1'b0, 2), 1'b0, 1'b0, 1'b0);
    seqno++;
    drive_beat_req(1'b1, generation[1], frame_base + 32'd1024,
                   text_base[1][31:0] + 32'h120, span_mask(22, 10), seqno, 8'd0);
    rsp_valid = 1'b1; rsp_ctx = 1'b1; rsp_match = 1'b1; rsp_gen = generation[1];
    rsp_seq = seqno; rsp_mask = span_mask(22, 10); rsp_sub = 8'd0; rsp_data = {32{8'h77}};
    tick(); rsp_valid = 1'b0;
    offer_writes(1, 1046, 1056, 32'h0000_0fff);
    probe_writes(2'b11, "scratch: split response lost protection");
    drive_beat_req(1'b1, generation[1], frame_base + 1056,
                   text_base[1][31:0] + 32'h120, span_mask(0, 12), seqno, 8'd1);
    // The production entry gate drops stream on cancel. A scalar store
    // already dispatched to W2 can still be waiting for its FIRST W4 grant.
    cancel = 2'b10; stream[1]=0; live[1]=0; placed[1]=0;
    tick(); cancel = 2'b00; tick();
    ck(ingress_busy[1] && !busy0 && !staged[0], "scratch: cancel dropped accepted read");
    offer_writes(1, 1046, 1120, 32'h0000_c000);
    probe_writes(2'b01, "scratch: lost canceled range or blocked adjacent bytes");
    offer_writes(1, 1134, 1056, 32'h0000_0001);
    probe_writes(2'b10, "scratch: canceled response no longer protected");
    rsp_valid = 1; rsp_ctx = 1; rsp_gen = generation[1];
    rsp_match = 0; rsp_sub = 1; rsp_mask = span_mask(0,12);
    rsp_seq = seqno ^ 32'h8000_0000;
    tick();
    ck(ingress_busy[1], "scratch: stale response discharged canceled reader");
    offer_writes(1, 1056, 1056, 32'h0000_0fff);
    rsp_seq = seqno;
    #1; ck(!stall && fill.route == 0, "scratch: canceled response produced fill");
    ck(store_hold[1] == 2'b11, "scratch: canceled bytes reused on the terminal edge");
    tick(); rsp_valid = 0;
    ck(!ingress_busy[1], "scratch: matching canceled response did not drain");
    probe_writes(2'b00, "scratch: same-owner drain blocked after isolated response");
    stream[1]=1; live[1]=1; placed[1]=1;
    offer_writes(1, 0, 0, '1);
    probe_writes(2'b11, "scratch: cancellation granted same-generation reuse");
    entry = 2'b10; tick(); entry = 0;
    offer_writes(1, 0, 0, '1);
    probe_writes(2'b11, "scratch: replayed entry resurrected canceled owner");
    // Context 0 on store 2 must remain completely intact!
    ck(busy2 === 1'b1 && ingress_busy[0] === 1'b1, "cancel: ctx1 cancel disturbed ctx0 state");
    // Cleanly cancel ctx 0 now so both stores start Phase 2 idle.
    cancel = 2'b01; tick(); cancel = 2'b00; tick();
    ck(!busy0 && !busy2 && ingress_busy == 2'b00, "cancel: ctx0 cancel left busy state");

    // =========================================================================
    // PHASE 2: Resumption after cancel — Shared A across 2 chains (slots 0 & 1),
    //          2+2+1 final TK1 with split 22B B rows (c048_tm12 layout),
    //          active-word-not-ready check, one-shot consumer, duplicate-row dedup,
    //          and shared-reader final-handoff release.
    // =========================================================================
    generation[1] ^= 16'h8000;
    arena[1]++;
    consumed       = '0;
    phase[1]       = 64'h8000_0000_7000_0001;
    phase_ordinal[1] = 6'd0;
    incarnation[1][0] = 64'd1;
    incarnation[1][1] = 64'd1;
    clear_sources(0); clear_sources(1);
    // Chain 0 (slot 0 -> ROUTE0) and Chain 1 (slot 1 -> ROUTE2) share A [0,120) (24B x 5).
    // Chain 0 B=[1024,1134) (22B x 5); Chain 1 B=[2048,2158) (22B x 5). Both k=5, slice_k=2 (2+2+1).
    sources[1][0] = mk_source(1'b1, 1'b0, 0, 5, 2,
      32'd0,    32'd24, 24, 32'h100, 32'h110,
      32'd1024, 32'd22, 22, 32'h120, 32'h130);
    sources[1][1] = mk_source(1'b1, 1'b1, 0, 5, 2,
      32'd0,    32'd24, 24, 32'h200, 32'h210,
      32'd2048, 32'd22, 22, 32'h220, 32'h230);
    stream = 2'b10; entry = 2'b10; tick(); entry = 2'b00;
    trace_on = 1'b1;

    // Submit shared A MOVE (pre-grant test: drop phase temporarily for A MOVE, then restore).
    phase[1] = 64'd0;
    submit_move(1'b1, 32'h8000_0001, 32'd0,    32'd120, 5'd0, 1'b1);
    phase[1] = 64'h8000_0000_7000_0001;
    submit_move(1'b1, 32'h8000_0002, 32'd1024, 32'd110, 5'd1, 1'b1);
    submit_move(1'b1, 32'h8000_0003, 32'd2048, 32'd110, 5'd2, 1'b1);

    // Overlapping A MOVE must be blocked while shared A is live.
    check_move_blocked(1'b1, 32'h8000_0009, 32'd0, 32'd120, 5'd8,
                       "reader: overlapping MOVE allowed while shared A active");
    offer_writes(1, 0, 0, '1);
    probe_writes(2'b11, "scratch: fresh lease lost original reader");
    offer_writes(1, 256, 256, '1);
    probe_writes(2'b00, "scratch: new owner blocked by canceled partial");

    begin : blk_phase2_221
      fragment_t c0_s0, c0_s1, c0_s2, c1_s0, c1_s1, c1_s2;
      logic [63:0] t_c0_s0, t_c0_s1, t_c0_s2, t_c1_s0, t_c1_s1, t_c1_s2;
      logic [511:0] ea, eb;
      c0_s0 = mk_frag(phase[1], 64'd1, 0, 0, 1'b0, 2);
      c0_s1 = mk_frag(phase[1], 64'd1, 1, 0, 1'b0, 2);
      c0_s2 = mk_frag(phase[1], 64'd1, 2, 0, 1'b0, 1);
      c1_s0 = mk_frag(phase[1], 64'd1, 0, 1, 1'b1, 2);
      c1_s1 = mk_frag(phase[1], 64'd1, 1, 1, 1'b1, 2);
      c1_s2 = mk_frag(phase[1], 64'd1, 2, 1, 1'b1, 1);

      // Pre-settle Chain 0 Slice 0 MAC tag so we watch active-word readiness on the last row!
      t_c0_s0 = make_tag(1'b1, 4'd1, 8'd2, next_tag_seq++, generation[1]);
      settle_mac(0, ROUTE0, 1'b1, t_c0_s0, c0_s0, 32'h9000_0000, 0, 1'b1);
      rs_mac[0] = 1'b1; rs_tag[0] = t_c0_s0; rs_tk[0] = 3'd2; rs_txn[0] = 32'h9000_0000;

      // Chain 0 Slice 0: A0 (24B single), A1 (24B split 8+16), B0 (22B single), then B1 (22B split 10+12).
      read_row(1'b1, 0, 1'b0, 0, 1, 32'h8000_0001, ROUTE0, 32'h100, 24, 32'd0,  c0_s0, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      // De-dup check: re-reading Chain 0 A row 0 must fault!
      read_expect_fault(1'b1, generation[1], generation[1], frame_base,
        text_base[1][31:0] + 32'h100, span_mask(0, 24), span_mask(0, 24), 1'b1,
        "dedup: duplicate A row 0 accepted");
      // Bad PC outside [0x100, 0x110) hitting locked A range must fault!
      read_expect_fault(1'b1, generation[1], generation[1], frame_base,
        text_base[1][31:0] + 32'h114, span_mask(0, 24), span_mask(0, 24), 1'b1,
        "reader: unauthorized PC hitting locked A range accepted");

      read_row(1'b1, 0, 1'b0, 1, 1, 32'h8000_0001, ROUTE0, 32'h104, 24, 32'd24, c0_s0, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      read_row(1'b1, 0, 1'b1, 0, 2, 32'h8000_0002, ROUTE0, 32'h120, 22, 32'd1024, c0_s0, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      #1; ck(mac_ready0 === 1'b0, "write: MAC ready before B1 filled");

      // Enable active-word premature-readiness watch on store 0 while B1 (22B = 6 active words) writes!
      watch_write_not_ready[0] = 1'b1;
      read_row(1'b1, 0, 1'b1, 1, 2, 32'h8000_0002, ROUTE0, 32'h124, 22, 32'd1046, c0_s0, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      watch_write_not_ready[0] = 1'b0;
      #1; ck(mac_ready0 === 1'b1 && preload0 === 1'b1, "write: MAC not ready after final active word");
      rs_mac[0] = 1'b0;
      // Negative tag checks on ready slice 0: wrong tk (TK1 for TK2), wrong txn, stale gen tag.
      rs_mac[0] = 1'b1; rs_tag[0] = t_c0_s0; rs_tk[0] = 3'd1; rs_txn[0] = 32'h9000_0000;
      #1; ck(mac_ready0 === 1'b0, "tag: wrong rs_tk reported ready");
      rs_tk[0] = 3'd2; rs_txn[0] = 32'h9000_9999;
      #1; ck(mac_ready0 === 1'b0, "tag: wrong rs_txn reported ready");
      rs_tag[0] = t_c0_s0 ^ {3'd0, 16'h0001, 45'd0}; rs_txn[0] = 32'h9000_0000;
      #1; ck(mac_ready0 === 1'b0, "tag: stale-generation rs_tag reported ready");
      rs_mac[0] = 1'b0; tick();

      // Fill Chain 0 Slice 1 (group 1: K=2,3) while Slice 0 (group 0) is still live.
      read_row(1'b1, 0, 1'b0, 2, 1, 32'h8000_0001, ROUTE0, 32'h100, 24, 32'd48,   c0_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 0, 1'b0, 3, 1, 32'h8000_0001, ROUTE0, 32'h104, 24, 32'd72,   c0_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 0, 1'b1, 2, 2, 32'h8000_0002, ROUTE0, 32'h120, 22, 32'd1068, c0_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 0, 1'b1, 3, 2, 32'h8000_0002, ROUTE0, 32'h124, 22, 32'd1090, c0_s1, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(0);

      // Consume Chain 0 Slice 0 (TK2) with uncollapsed 512b comparison + one-shot check!
      ea = {make_row(generation[1], 1'b1, 1, 1'b0, 1, 24), make_row(generation[1], 1'b1, 1, 1'b0, 0, 24)};
      eb = {make_row(generation[1], 1'b1, 2, 1'b1, 1, 22), make_row(generation[1], 1'b1, 2, 1'b1, 0, 22)};
      consume_and_check(0, t_c0_s0, 3'd2, 32'h9000_0000, ea, eb, 0, 1, 0, 0, 1'b1);

      // Prior group index alias: Slice 2 (slice_index=2 -> group 0) MUST stall while Slice 0
      // awaits its VMERT!
      expect_alias_stall = 1'b1;
      read_row(1'b1, 0, 1'b0, 4, 1, 32'h8000_0001, ROUTE0, 32'h100, 24, 32'd96, c0_s2, 1'b1, 1'b0, 1'b1);
      tick(); tick(); // hold stalled across multiple cycles
      // Nonmatching VMERT must not release group 0.
      send_commit(0, t_c0_s0 ^ 64'h0000_0000_0000_1000, 2'b00);
      tick();
      // Matching VMERT for Slice 0 releases group 0!
      send_commit(0, t_c0_s0, 2'b01);
      expect_alias_stall = 1'b0;
      // Held Slice 2 A row 4 now transfers! Notice Chain 0 has now read ALL 5 A rows,
      // yet Chain 1 has NOT read A -> half_release MUST be 0 (checked by expect_half_rel=0)!
      finish_held_read();
      wait_store_idle_stage(0);

      // CRITICAL t030-reader check: Chain 0 finished all 5 A rows, Chain 1 has NOT.
      // Overlapping A MOVE MUST STILL BE BLOCKED!
      check_move_blocked(1'b1, 32'h8000_000a, 32'd0, 32'd120, 5'd9,
                         "reader: shared source released before second consumer finished");
      offer_writes(1, 96, 96, 32'h00ff_ffff);
      probe_writes(2'b11, "scratch: first reader unlocked shared A");

      // Chain 0 B row 4 (22B split 8+14) IS the final consumer of Chain 0's private B MOVE -> half_release=1!
      read_row(1'b1, 0, 1'b1, 4, 2, 32'h8000_0002, ROUTE0, 32'h120, 22, 32'd1112, c0_s2, 1'b1, 1'b1, 1'b0);
      wait_store_idle_stage(0);

      // Chain 0 Slice 1 (TK2, group 1) settle, consume, commit.
      t_c0_s1 = make_tag(1'b1, 4'd2, 8'd2, next_tag_seq++, generation[1]);
      settle_mac(1, ROUTE0, 1'b1, t_c0_s1, c0_s1, 32'h9000_0000, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 1, 1'b0, 3, 24), make_row(generation[1], 1'b1, 1, 1'b0, 2, 24)};
      eb = {make_row(generation[1], 1'b1, 2, 1'b1, 3, 22), make_row(generation[1], 1'b1, 2, 1'b1, 2, 22)};
      consume_and_check(0, t_c0_s1, 3'd2, 32'h9000_0000, ea, eb, 0, 1, 1, 0, 1'b1);
      send_commit(0, t_c0_s1, 2'b10);

      // Chain 0 Slice 2 (FINAL TK1, rows=1, group 0):
      // Upper 256 bits MUST be 0; TK2 rs_tk must be rejected!
      t_c0_s2 = make_tag(1'b1, 4'd3, 8'd2, next_tag_seq++, generation[1]);
      settle_mac(2, ROUTE0, 1'b1, t_c0_s2, c0_s2, 32'h9000_0000, 0, 1'b0);
      rs_mac[0] = 1'b1; rs_tag[0] = t_c0_s2; rs_tk[0] = 3'd2; rs_txn[0] = 32'h9000_0000;
      #1; ck(mac_ready0 === 1'b0, "tag: TK2 accepted on final TK1 slice");
      rs_mac[0] = 1'b0; tick();
      ea = {256'd0, make_row(generation[1], 1'b1, 1, 1'b0, 4, 24)};
      eb = {256'd0, make_row(generation[1], 1'b1, 2, 1'b1, 4, 22)};
      consume_and_check(0, t_c0_s2, 3'd1, 32'h9000_0000, ea, eb, 0, 1, 2, 0, 1'b1);
      send_commit(0, t_c0_s2, 2'b01);
      tick();
      ck(!busy0, "release: store0 still busy after all 3 slices closed");

      // Now Chain 1 (slot 1 -> ROUTE2) reads the EXACT SAME shared A bytes (tag_id=1) and its own B (tag_id=3)!
      // Slice 0 (K=0,1 -> group 0) and Slice 1 (K=2,3 -> group 1) on store 2.
      read_row(1'b1, 1, 1'b0, 0, 1, 32'h8000_0001, ROUTE2, 32'h200, 24, 32'd0,    c1_s0, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b0, 1, 1, 32'h8000_0001, ROUTE2, 32'h204, 24, 32'd24,   c1_s0, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b1, 0, 3, 32'h8000_0003, ROUTE2, 32'h220, 22, 32'd2048, c1_s0, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b1, 1, 3, 32'h8000_0003, ROUTE2, 32'h224, 22, 32'd2070, c1_s0, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b0, 2, 1, 32'h8000_0001, ROUTE2, 32'h200, 24, 32'd48,   c1_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b0, 3, 1, 32'h8000_0001, ROUTE2, 32'h204, 24, 32'd72,   c1_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b1, 2, 3, 32'h8000_0003, ROUTE2, 32'h220, 22, 32'd2092, c1_s1, 1'b1, 1'b0, 1'b0);
      read_row(1'b1, 1, 1'b1, 3, 3, 32'h8000_0003, ROUTE2, 32'h224, 22, 32'd2114, c1_s1, 1'b1, 1'b0, 1'b0);
      wait_store_idle_stage(1);

      // Consume & commit Chain 1 Slice 0 (frees group 0 on store 2 for Slice 2).
      t_c1_s0 = make_tag(1'b1, 4'd4, 8'd2, next_tag_seq++, generation[1]);
      settle_mac(0, ROUTE2, 1'b1, t_c1_s0, c1_s0, 32'h9000_0001, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 1, 1'b0, 1, 24), make_row(generation[1], 1'b1, 1, 1'b0, 0, 24)};
      eb = {make_row(generation[1], 1'b1, 3, 1'b1, 1, 22), make_row(generation[1], 1'b1, 3, 1'b1, 0, 22)};
      consume_and_check(1, t_c1_s0, 3'd2, 32'h9000_0001, ea, eb, 1, 1, 0, 0, 1'b1);
      send_commit(1, t_c1_s0, 2'b01);

      // Still 1 unread A row left on Chain 1 -> shared A MOVE still blocked!
      check_move_blocked(1'b1, 32'h8000_000b, 32'd0, 32'd120, 5'd10,
                         "reader: shared source released before second consumer finished");

      // Final shared A row (Chain 1, K=4) MUST assert half_release=1!
      offer_writes(1, 118, 96, 32'h0080_0000);
      watch_last_reader = 1;
      read_row(1'b1, 1, 1'b0, 4, 1, 32'h8000_0001, ROUTE2, 32'h200, 24, 32'd96,   c1_s2, 1'b1, 1'b1, 1'b0);
      watch_last_reader = 0;
      #1; ck(store_hold[1] == 0, "scratch: blocked after last read handoff");
      tick(); store_valid = '0;
      $display("T033_REUSE %0d", cycle);
      // Final private B row for Chain 1 also asserts half_release=1!
      read_row(1'b1, 1, 1'b1, 4, 3, 32'h8000_0003, ROUTE2, 32'h220, 22, 32'd2136, c1_s2, 1'b1, 1'b1, 1'b0);
      wait_store_idle_stage(1);

      // Now shared A MOVE is released: re-offering an overlapping A MOVE sees allow_o == 1!
      move_ctx = 1'b1; move_txn = 32'h8000_000c; move_base = frame_base;
      move_length = 32'd120; move_event = 5'd11; offer = 1'b1; accepted = 1'b0;
      #1; ck(allow === 1'b1, "reader: shared A MOVE remained locked after final consumer handoff");
      tick(); offer = 1'b0;
      // Retired read-only views must not relock a later same-address MOVE.
      move_pc = 32'h210;
      submit_move(1, 32'h8000_000d, 0, 120, 11, 1);
      move_pc = 4;
      offer_writes(1, 0, 0, '1);
      probe_writes(2'b00, "scratch: expired source PC relocked old bytes");

      // Finish Chain 1 Slice 1 (TK2) and Slice 2 (final TK1).
      t_c1_s1 = make_tag(1'b1, 4'd5, 8'd2, next_tag_seq++, generation[1]);
      t_c1_s2 = make_tag(1'b1, 4'd6, 8'd2, next_tag_seq++, generation[1]);
      settle_mac(1, ROUTE2, 1'b1, t_c1_s1, c1_s1, 32'h9000_0001, 0, 1'b1);
      settle_mac(2, ROUTE2, 1'b1, t_c1_s2, c1_s2, 32'h9000_0001, 0, 1'b0);
      ea = {make_row(generation[1], 1'b1, 1, 1'b0, 3, 24), make_row(generation[1], 1'b1, 1, 1'b0, 2, 24)};
      eb = {make_row(generation[1], 1'b1, 3, 1'b1, 3, 22), make_row(generation[1], 1'b1, 3, 1'b1, 2, 22)};
      consume_and_check(1, t_c1_s1, 3'd2, 32'h9000_0001, ea, eb, 1, 1, 1, 0, 1'b1);
      send_commit(1, t_c1_s1, 2'b10);
      ea = {256'd0, make_row(generation[1], 1'b1, 1, 1'b0, 4, 24)};
      eb = {256'd0, make_row(generation[1], 1'b1, 3, 1'b1, 4, 22)};
      consume_and_check(1, t_c1_s2, 3'd1, 32'h9000_0001, ea, eb, 1, 1, 2, 0, 1'b1);
      send_commit(1, t_c1_s2, 2'b01);
      tick();
      ck(!busy0 && !busy2 && ingress_busy == 2'b00, "release: residual busy after Phase 2");
    end

    // =========================================================================
    // PHASE 3: Multi-step TK2 pair (k=12, slice_k=4 -> 2 TK2 steps per slice,
    //          32B rows): out-of-order VMERT with earlier tag still outstanding,
    //          delayed & replayed VMERTs, staging backpressure, and incarnation=2 reuse.
    // =========================================================================
    generation[1]     = generation[1] + 16'd1;
    arena[1]++;
    consumed          = '0;
    phase[1]          = 64'h8000_0000_7000_0002;
    phase_ordinal[1]  = 6'd1;
    incarnation[1][2] = 64'd1;
    clear_sources(1);
    sources[1][2] = mk_source(1'b1, 1'b0, 1, 12, 4,
      32'd0,    32'd32, 32, 32'h300, 32'h310,
      32'd1024, 32'd32, 32, 32'h320, 32'h330);
    entry = 2'b10; tick(); entry = 2'b00;

    submit_move(1'b1, 32'h8100_0001, 32'd0,    32'd384, 5'd3, 1'b1);
    submit_move(1'b1, 32'h8100_0002, 32'd1024, 32'd384, 5'd4, 1'b1);

    begin : blk_phase3_tk2_pair
      fragment_t s0, s1, s2, inc2_s0;
      logic [63:0] t0, t1, t2, t3, t4, t5, t_inc2_0, t_inc2_1;
      logic [511:0] ea, eb;
      s0 = mk_frag(phase[1], 64'd1, 0, 2, 1'b0, 4);
      s1 = mk_frag(phase[1], 64'd1, 1, 2, 1'b0, 4);
      s2 = mk_frag(phase[1], 64'd1, 2, 2, 1'b0, 4);

      // Fill Slice 0 (K=0..3) and Slice 1 (K=4..7) back-to-back without idle gaps to also
      // exercise staging backpressure (staging_stalls > 0).
      for (int r = 0; r < 4; r++) begin
        read_row(1'b1, 2, 1'b0, r, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(r * 32), s0, 1'b0, 1'b0, 1'b0);
        read_row(1'b1, 2, 1'b1, r, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + r * 32), s0, 1'b0, 1'b0, 1'b0);
      end
      // Watch active-word readiness on step 0 (t2, full 32B = 8 words) of Slice 1.
      t2 = make_tag(1'b1, 4'd3, 8'd3, next_tag_seq++, generation[1]);
      t3 = make_tag(1'b1, 4'd4, 8'd3, next_tag_seq++, generation[1]);
      settle_mac(0, ROUTE0, 1'b1, t2, s1, 32'h9100_0002, 0, 1'b1);
      settle_mac(1, ROUTE0, 1'b1, t3, s1, 32'h9100_0002, 2, 1'b1);
      read_row(1'b1, 2, 1'b0, 4, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(4 * 32), s1, 1'b0, 1'b0, 1'b0);
      read_row(1'b1, 2, 1'b1, 4, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + 4 * 32), s1, 1'b0, 1'b0, 1'b0);
      read_row(1'b1, 2, 1'b0, 5, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(5 * 32), s1, 1'b0, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      rs_mac[0] = 1'b1; rs_tag[0] = t2; rs_tk[0] = 3'd2; rs_txn[0] = 32'h9100_0002;
      watch_write_not_ready[0] = 1'b1;
      read_row(1'b1, 2, 1'b1, 5, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + 5 * 32), s1, 1'b0, 1'b0, 1'b0);
      wait_store_idle_stage(0);
      watch_write_not_ready[0] = 1'b0;
      #1; ck(mac_ready0 === 1'b1 && preload0 === 1'b1, "write: MAC not ready after final active word");
      rs_mac[0] = 1'b0;
      for (int r = 6; r < 8; r++) begin
        read_row(1'b1, 2, 1'b0, r, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(r * 32), s1, 1'b0, 1'b0, 1'b0);
        read_row(1'b1, 2, 1'b1, r, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + r * 32), s1, 1'b0, 1'b0, 1'b0);
      end
      wait_store_idle_stage(0);
      // Settle BOTH TK2 steps of Slice 0 (t0 = rows 0..1, t1 = rows 2..3 = final step).
      t0 = make_tag(1'b1, 4'd1, 8'd3, next_tag_seq++, generation[1]);
      t1 = make_tag(1'b1, 4'd2, 8'd3, next_tag_seq++, generation[1]);
      settle_mac(0, ROUTE0, 1'b1, t0, s0, 32'h9100_0002, 0, 1'b1);
      settle_mac(1, ROUTE0, 1'b1, t1, s0, 32'h9100_0002, 2, 1'b1);

      // Offer slice 2 on the same group before either MAC has consumed slice 0.
      // Neither an idle write port nor an empty set of returns grants reuse.
      expect_alias_stall = 1'b1;
      read_row(1'b1, 2, 1'b0, 8, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(8 * 32), s2, 1'b0, 1'b0, 1'b1);
      tick();

      // Consume BOTH TK2 steps of Slice 0 (t0 then t1). Neither has returned VMERT yet!
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 1, 32), make_row(generation[1], 1'b1, 4, 1'b0, 0, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 1, 32), make_row(generation[1], 1'b1, 5, 1'b1, 0, 32)};
      consume_and_check(0, t0, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 0, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 3, 32), make_row(generation[1], 1'b1, 4, 1'b0, 2, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 3, 32), make_row(generation[1], 1'b1, 5, 1'b1, 2, 32)};
      consume_and_check(0, t1, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 0, 2, 1'b1);

      tick();

      // 1) Nonmatching VMERT (unrelated seed tag): must NOT release.
      send_commit(0, make_tag(1'b1, 4'd15, 8'd9, 32'hdead, generation[1]), 2'b00);
      // 2) CRITICAL t030-release check: final tag t1 returns WHILE earlier tag t0 is STILL OUTSTANDING!
      //    cu_r5_slice_release_gate MUST keep release_fire == 0 and alias fill stalled!
      send_commit(0, t1, 2'b00);
      tick();
      // 3) Replayed final tag t1 while t0 still outstanding: must NOT release!
      send_commit(0, t1, 2'b00);
      tick();
      // 4) Earlier tag t0 finally returns: now final_seen && !other_refs -> group 0 RELEASES!
      send_commit(0, t0, 2'b01);
      expect_alias_stall = 1'b0;
      finish_held_read();
      wait_store_idle_stage(0);

      // Delayed/replayed t0 and t1 arriving while Slice 2 occupies group 0 must NOT release Slice 2!
      send_commit(0, t0, 2'b00);
      send_commit(0, t1, 2'b00);
      ck(busy0 === 1'b1, "release: delayed old VMERT freed reused group");

      // Finish filling Slice 2 (K=8..11) and verify final A/B handoffs release their MOVEs.
      read_row(1'b1, 2, 1'b1, 8, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + 8 * 32), s2, 1'b1, 1'b0, 1'b0);
      for (int r = 9; r < 11; r++) begin
        read_row(1'b1, 2, 1'b0, r, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(r * 32), s2, 1'b1, 1'b0, 1'b0);
        read_row(1'b1, 2, 1'b1, r, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + r * 32), s2, 1'b1, 1'b0, 1'b0);
      end
      read_row(1'b1, 2, 1'b0, 11, 4, 32'h8100_0001, ROUTE0, 32'h300, 32, 32'(11 * 32), s2, 1'b1, 1'b1, 1'b0);
      read_row(1'b1, 2, 1'b1, 11, 5, 32'h8100_0002, ROUTE0, 32'h320, 32, 32'(1024 + 11 * 32), s2, 1'b1, 1'b1, 1'b0);
      wait_store_idle_stage(0);

      // Consume & commit Slice 1 (normal in-order VMERT: t2 then t3).
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 5, 32), make_row(generation[1], 1'b1, 4, 1'b0, 4, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 5, 32), make_row(generation[1], 1'b1, 5, 1'b1, 4, 32)};
      consume_and_check(0, t2, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 1, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 7, 32), make_row(generation[1], 1'b1, 4, 1'b0, 6, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 7, 32), make_row(generation[1], 1'b1, 5, 1'b1, 6, 32)};
      consume_and_check(0, t3, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 1, 2, 1'b1);
      send_commit(0, t2, 2'b00);
      send_commit(0, t3, 2'b10);

      // Consume & commit Slice 2.
      t4 = make_tag(1'b1, 4'd5, 8'd3, next_tag_seq++, generation[1]);
      t5 = make_tag(1'b1, 4'd6, 8'd3, next_tag_seq++, generation[1]);
      settle_mac(2, ROUTE0, 1'b1, t4, s2, 32'h9100_0002, 0, 1'b1);
      settle_mac(3, ROUTE0, 1'b1, t5, s2, 32'h9100_0002, 2, 1'b1);
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 9, 32), make_row(generation[1], 1'b1, 4, 1'b0, 8, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 9, 32), make_row(generation[1], 1'b1, 5, 1'b1, 8, 32)};
      consume_and_check(0, t4, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 2, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 4, 1'b0, 11, 32), make_row(generation[1], 1'b1, 4, 1'b0, 10, 32)};
      eb = {make_row(generation[1], 1'b1, 5, 1'b1, 11, 32), make_row(generation[1], 1'b1, 5, 1'b1, 10, 32)};
      consume_and_check(0, t5, 3'd2, 32'h9100_0002, ea, eb, 2, 1, 2, 2, 1'b1);
      send_commit(0, t4, 2'b00);
      send_commit(0, t5, 2'b01);
      tick();
      ck(!busy0 && !ingress_busy[1], "release: residual busy before incarnation 2");

      // Same block_id=2, SAME phase and immutable source_t (k=12, slice_k=4), NEW incarnation=2
      // with 128B sub-range MOVEs covering rows 0..3 (proves de-dup key includes incarnation).
      incarnation[1][2] = 64'd2;
      submit_move(1'b1, 32'h8200_0001, 32'd0,    32'd128, 5'd5, 1'b1);
      submit_move(1'b1, 32'h8200_0002, 32'd1024, 32'd128, 5'd6, 1'b1);
      inc2_s0 = mk_frag(phase[1], 64'd2, 0, 2, 1'b0, 4);
      for (int r = 0; r < 4; r++) begin
        read_row(1'b1, 2, 1'b0, r, 6, 32'h8200_0001, ROUTE0, 32'h300, 32, 32'(r * 32),
                 inc2_s0, 1'b1, (r == 3), 1'b0);
        read_row(1'b1, 2, 1'b1, r, 7, 32'h8200_0002, ROUTE0, 32'h320, 32, 32'(1024 + r * 32),
                 inc2_s0, 1'b1, (r == 3), 1'b0);
      end
      wait_store_idle_stage(0);
      t_inc2_0 = make_tag(1'b1, 4'd7, 8'd4, next_tag_seq++, generation[1]);
      t_inc2_1 = make_tag(1'b1, 4'd8, 8'd4, next_tag_seq++, generation[1]);
      settle_mac(0, ROUTE0, 1'b1, t_inc2_0, inc2_s0, 32'h9200_0002, 0, 1'b1);
      settle_mac(1, ROUTE0, 1'b1, t_inc2_1, inc2_s0, 32'h9200_0002, 2, 1'b1);
      ea = {make_row(generation[1], 1'b1, 6, 1'b0, 1, 32), make_row(generation[1], 1'b1, 6, 1'b0, 0, 32)};
      eb = {make_row(generation[1], 1'b1, 7, 1'b1, 1, 32), make_row(generation[1], 1'b1, 7, 1'b1, 0, 32)};
      consume_and_check(0, t_inc2_0, 3'd2, 32'h9200_0002, ea, eb, 2, 2, 0, 0, 1'b1);
      ea = {make_row(generation[1], 1'b1, 6, 1'b0, 3, 32), make_row(generation[1], 1'b1, 6, 1'b0, 2, 32)};
      eb = {make_row(generation[1], 1'b1, 7, 1'b1, 3, 32), make_row(generation[1], 1'b1, 7, 1'b1, 2, 32)};
      consume_and_check(0, t_inc2_1, 3'd2, 32'h9200_0002, ea, eb, 2, 2, 0, 2, 1'b1);
      send_commit(0, t_inc2_0, 2'b00);
      send_commit(0, t_inc2_1, 2'b01);
      tick();
    end

    ck(!busy0 && !busy2 && ingress_busy == 2'b00 && staged == 2'b00,
       "release: residual busy or staged state at end");
    ck(alias_stalls > 0 && staging_stalls > 0 && reader_stalls > 0,
       "stall: missing required alias, staging or shared-reader backpressure");
    $display("T030_STALL alias=%0d staging=%0d reader=%0d", alias_stalls, staging_stalls, reader_stalls);
    $display("T030_PASS tb_cu_operand cycles=%0d", cycle);
    $finish;
  end
endmodule
`else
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
`endif
