// V4-07 RTL unit testbench for cu_exec_tables under CN_CU_V4_EXEC.
// Verifies 13-word header, 36..1501 word streaming, partial-prefix non-activation,
// structural validation, unwired-capability blocking (last_use, preload, source_locks,
// N=1 bank1, N=1 same-phase multi-chain), cycle-free active_o=supported_o non-leak,
// and CAM identity / revocation invariants.
`timescale 1ns/1ps
`include "cu_r5_slice.svh"
module tb_cu_v4_tables;
  import cu_r5_slice_pkg::*;
  bit clk, rst_n, setup, valid, slot;
  bit [10:0] idx, count;
  bit [63:0] data, epoch;
  bit [1:0] ready;
  wire [1:0] active, supported, stream_slots;
  wire [1:0] table_complete, table_struct_ok, table_unwired;
  wire [1:0] lu_enable;
  wire [1:0][5:0] lu_phase, sl_counts;
  wire [1:0][31:0] lu_mask;
  source_t sources[2][10];
  wire stream_ready, fault, query_valid;
  wire [13:0][63:0] action;
  wire [2:0][63:0] binding_row;
  wire [1:0][5:0] lengths, view_count;
  wire [1:0][3:0] chain_count;
  wire [7:0][63:0] operation;
  wire [5:0][63:0] view_row;
  wire [23:0][63:0] chain;
  wire operation_valid, view_valid, chain_valid, move_ok;
  bit [31:0] pc, move_offset, move_len;
  int checks;

  // Crossed CAM order: physical A (slot 0) lives in CAM 1, physical B (slot 1) in CAM 0.
  cu_exec_tables #(.INSTANCES(1)) dut(
    .clk,.rst_n,.exec_i(1'b1),.setup_fire_i(setup),.setup_pid_i(slot ? 64'd2 : 64'd1),
    .setup_ver_i(64'd7),.setup_epoch_i(64'h1_0000_0009),.setup_addr_i(slot ? 64'd4096 : 64'd0),
    .setup_hash_i(slot ? 256'd42 : 256'd41),.valid_i(valid),.ready_o(stream_ready),.slot_i(slot),
    .index_i(idx),.count_i(count),.word_i(data),.resident_i(2'b11),.ready_i(ready),.ident_valid_i(2'b11),
    .pid_i({64'd1,64'd2}),.ver_i({64'd7,64'd7}),.epoch_i({epoch,64'h1_0000_0009}),
    .addr_i({64'd0,64'd4096}),.hash_i({256'd41,256'd42}),.active_o(active),.fault_o(fault),
    .query_slot_i(slot),.query_action_i(5'd0),.action_o(action),.binding_o(binding_row),
    .action_valid_o(query_valid),.frame_o(),.stack_top_o(),.bindings_o(),.actions_o(),.pairs_o(),
    .stack_low_o(),.operations_o(lengths),.views_o(view_count),.chains_o(chain_count),
    .operation_o(operation),.operation_valid_o(operation_valid),
    .operations(),.phase_ordinal_o(),
    .query_view_i(5'd0),.view_o(view_row),.view_valid_o(view_valid),
    .query_chain_i(4'd0),.chain_o(chain),.chain_valid_o(chain_valid),
    .last_use_enable_o(lu_enable),.last_use_phase_o(lu_phase),
    .source_lock_counts_o(sl_counts),.last_use_wait_mask_o(lu_mask),
    .table_complete_o(table_complete),.table_struct_ok_o(table_struct_ok),
    .table_unwired_o(table_unwired),.supported_o(supported),
    .move_inbound_i(1'b1),.move_offset_i(move_offset),
    .move_len_i(move_len),.move_pc_i(pc),.move_view_ok_o(move_ok),
    .sources_o(sources),.stream_o(stream_slots),
    .inbound_events_o(),.outbound_events_o(),.chain_ordinal_o());

  bit m_rst_n, m_setup, m_valid, m_slot;
  bit [10:0] m_idx, m_count;
  bit [63:0] m_data;
  wire [1:0] m_active, m_supported, m_stream_slots;
  wire [1:0] m_complete, m_struct_ok, m_unwired;
  wire m_stream_ready, m_fault;
  source_t m_sources[2][10];
  cu_exec_tables #(.INSTANCES(4)) dut_m(
    .clk,.rst_n(m_rst_n),.exec_i(1'b1),.setup_fire_i(m_setup),.setup_pid_i(m_slot ? 64'd2 : 64'd1),
    .setup_ver_i(64'd7),.setup_epoch_i(64'h1_0000_0009),.setup_addr_i(m_slot ? 64'd4096 : 64'd0),
    .setup_hash_i(m_slot ? 256'd42 : 256'd41),.valid_i(m_valid),.ready_o(m_stream_ready),.slot_i(m_slot),
    .index_i(m_idx),.count_i(m_count),.word_i(m_data),.resident_i(2'b11),.ready_i(2'b11),.ident_valid_i(2'b11),
    .pid_i({64'd1,64'd2}),.ver_i({64'd7,64'd7}),.epoch_i({64'h1_0000_0009,64'h1_0000_0009}),
    .addr_i({64'd0,64'd4096}),.hash_i({256'd41,256'd42}),.active_o(m_active),.fault_o(m_fault),
    .query_slot_i(m_slot),.query_action_i(5'd0),.action_o(),.binding_o(),
    .action_valid_o(),.frame_o(),.stack_top_o(),.bindings_o(),.actions_o(),.pairs_o(),
    .stack_low_o(),.operations_o(),.views_o(),.chains_o(),
    .operation_o(),.operation_valid_o(),
    .operations(),.phase_ordinal_o(),
    .query_view_i(5'd0),.view_o(),.view_valid_o(),
    .query_chain_i(4'd0),.chain_o(),.chain_valid_o(),
    .last_use_enable_o(),.last_use_phase_o(),
    .source_lock_counts_o(),.last_use_wait_mask_o(),
    .table_complete_o(m_complete),.table_struct_ok_o(m_struct_ok),
    .table_unwired_o(m_unwired),.supported_o(m_supported),
    .move_inbound_i(1'b1),.move_offset_i(32'd0),
    .move_len_i(32'd0),.move_pc_i(32'd0),.move_view_ok_o(),
    .sources_o(m_sources),.stream_o(m_stream_slots),
    .inbound_events_o(),.outbound_events_o(),.chain_ordinal_o());

  task automatic tick; #2; clk = 1; #2; clk = 0; #1; endtask
  task automatic ck(input bit ok, input string why);
    checks++;
    if (!ok) $fatal(1, "CU_V4_TABLE_ASSERT %s count=%0d idx=%0d active=%b sup=%b comp=%b st=%b unw=%b fault=%b",
                    why, count, idx, active, supported, table_complete, table_struct_ok, table_unwired, fault);
  endtask
  task automatic arm(input bit bank);
    slot = bank; setup = 1; tick(); setup = 0;
  endtask
  task automatic restart;
    rst_n = 0; valid = 0; setup = 0; ready = 2'b11; epoch = 64'h1_0000_0009;
    tick(); rst_n = 1; arm(1'b0);
  endtask
  task automatic send_word(input int pos, input logic [63:0] word_data);
    valid = 1; idx = 11'(pos); data = word_data; #1;
    ck(stream_ready, "all words of an open V4 stream must be accepted");
    tick(); valid = 0;
  endtask

  task automatic m_arm(input bit bank);
    m_slot = bank; m_setup = 1; tick(); m_setup = 0;
  endtask
  task automatic m_restart;
    m_rst_n = 0; m_valid = 0; m_setup = 0; tick(); m_rst_n = 1; m_arm(1'b0);
  endtask
  task automatic m_send_word(input int pos, input logic [63:0] word_data);
    m_valid = 1; m_idx = 11'(pos); m_data = word_data; #1;
    ck(m_stream_ready, "multi V4 stream must accept words");
    tick(); m_valid = 0;
  endtask

  // Minimal valid V4 1-chain VRF table (112 words):
  //   header(13) + 1 binding(3) + 3 actions(42) + 3 ops(24) + 1 view(6) + 1 chain(24) + 0 locks(0) = 112.
  function automatic logic [63:0] one_chain_v4(
    input int pos,
    input logic [63:0] lu_en, lu_ph, lu_wm, bank_v, tail_v, m_v, n_v, k_v, mm_v, nm_v,
    input logic [63:0] seed_mt, seed_vt, mac_mt, mac_vt, drain_mt, drain_vt,
    input logic [63:0] chain_after_mask
  );
    int row_num, field_no;
    if (pos < 13) begin
      case (pos)
        0: return 8192; 3, 4, 7, 8: return 1; 5, 6: return 3;
        9: return lu_en; 10: return lu_ph; 11: return lu_wm;
        default: return 0;
      endcase
    end
    if (pos < 16) begin
      case (pos - 13)
        0: return 1; 2: return 256; default: return 0;
      endcase
    end
    if (pos < 58) begin
      row_num = (pos - 16) / 14; field_no = (pos - 16) % 14;
      if (field_no == 12) return 64'(row_num);
      if (row_num == 0) return field_no == 0 ? 64'd1 : (field_no == 8 ? 64'd256 : 64'd0);
      if (row_num == 1) return 64'(field_no == 2 || field_no == 9);
      if (field_no == 3) return 64'd1;
      if (field_no == 11) return bank_v;
      if (field_no == 13) return chain_after_mask;
      return 64'd0;
    end
    if (pos < 82) begin
      row_num = (pos - 58) / 8; field_no = (pos - 58) % 8;
      case (field_no)
        0: return 0;
        1, 2, 3: return 64'(field_no == 1 + row_num);
        4: return 64'(4 + row_num * 4); 5: return 64'(8 + row_num * 4);
        6: return row_num == 0 ? seed_mt : (row_num == 1 ? mac_mt : drain_mt);
        default: return row_num == 0 ? seed_vt : (row_num == 1 ? mac_vt : drain_vt);
      endcase
    end
    if (pos < 88) begin
      case (pos - 82)
        1: return 256; 3: return 4096; 4, 5: return 1; default: return 0;
      endcase
    end
    case (pos - 88)
      2: return tail_v; 3: return m_v; 4: return n_v;
      5: return k_v; 6: return mm_v; 7: return nm_v; default: return 0;
    endcase
  endfunction

  // Valid V4 1-chain preload table with 1 source lock (120 words):
  //   header(13) + 1 binding(3) + 3 actions(42) + 3 ops(24) + 1 view(6) + 1 chain(24) + 1 lock(8) = 120.
  function automatic logic [63:0] one_chain_preload_v4(input int pos);
    int row_num, field_no;
    if (pos < 13) begin
      case (pos)
        0: return 8192; 3, 4, 7, 8, 12: return 1; 5, 6: return 3;
        default: return 0;
      endcase
    end
    if (pos < 16) begin
      case (pos - 13)
        0: return 1; 2: return 1024; default: return 0;
      endcase
    end
    if (pos < 58) begin
      row_num = (pos - 16) / 14; field_no = (pos - 16) % 14;
      if (field_no == 12) return 64'(row_num);
      if (row_num == 0) return field_no == 0 ? 64'd1 : (field_no == 8 ? 64'd1024 : 64'd0);
      if (row_num == 1) return 64'(field_no == 2 || field_no == 9);
      return field_no == 3 ? 64'd1 : (field_no == 13 ? 64'd2 : 64'd0);
    end
    if (pos < 82) begin
      row_num = (pos - 58) / 8; field_no = (pos - 58) % 8;
      case (field_no)
        0: return 0;
        1, 2, 3: return 64'(field_no == 1 + row_num);
        4: return 64'(4 + row_num * 4); 5: return 64'(8 + row_num * 4);
        6: return row_num == 1 ? 16450 : 16417;
        default: return row_num == 1 ? 457 : 210;
      endcase
    end
    if (pos < 88) begin
      case (pos - 82)
        1: return 1024; 3: return 4096; 4, 5: return 1; default: return 0;
      endcase
    end
    if (pos < 112) begin
      case (pos - 88)
        0: return 0; 1: return 1; 2: return 0; 3, 4: return 16;
        5: return 32; 6, 7: return 64'hffff; 8: return 16;
        9, 10: return 0; 11, 12: return 0; 13, 14: return 32;
        15: return 16; 16: return 48; 17: return 48; 18: return 80;
        19, 20, 21, 22, 23: return 0;
        default: return 0;
      endcase
    end
    // source_locks[0]: kind=0(move), ref=0, view=0, foff=0, flen=1024, dm=1, cmask=1, ereads=64
    case (pos - 112)
      0, 1, 2, 3: return 0; 4: return 1024; 5, 6: return 1; default: return 64;
    endcase
  endfunction

  // Valid V4 2-chain same-phase VRF table (174 words):
  //   header(13) + 1 binding(3) + 4 actions(56) + 6 ops(48) + 1 view(6) + 2 chains(48) = 174.
  function automatic logic [63:0] two_chain_same_phase_v4(input int pos, input logic [63:0] pairs_v,
                                                          input logic [63:0] slot1_v, input logic [63:0] bank1_v);
    int row_num, field_no;
    if (pos < 13) begin
      case (pos)
        0: return 8192; 3: return pairs_v; 4, 7: return 1; 5: return 4; 6: return 6; 8: return 2;
        default: return 0;
      endcase
    end
    if (pos < 16) begin
      case (pos - 13)
        0: return 1; 2: return 256; default: return 0;
      endcase
    end
    if (pos < 72) begin
      row_num = (pos - 16) / 14; field_no = (pos - 16) % 14;
      if (field_no == 12) return 64'(row_num);
      if (row_num == 0) return field_no == 0 ? 64'd1 : (field_no == 8 ? 64'd256 : 64'd0);
      if (row_num == 1) return field_no == 2 ? 64'd1 : (field_no == 9 ? pairs_v : 64'd0);
      if (row_num == 2) return field_no == 3 ? 64'd1 : (field_no == 13 ? 64'd2 : 64'd0);
      if (field_no == 3) return 64'd1;
      if (field_no == 10) return slot1_v;
      if (field_no == 11) return bank1_v;
      if (field_no == 13) return 64'd2;
      return 64'd0;
    end
    if (pos < 120) begin
      row_num = (pos - 72) / 8; field_no = (pos - 72) % 8;
      case (field_no)
        0: return 64'(row_num / 3);
        1, 2, 3: return 64'(field_no == 1 + row_num % 3);
        4: return 64'(4 + row_num * 4); 5: return 64'(8 + row_num * 4);
        6: return row_num % 3 == 1 ? 16450 : 16417;
        default: return row_num % 3 == 1 ? 457 : 210;
      endcase
    end
    if (pos < 126) begin
      case (pos - 120)
        1: return 256; 3: return 4096; 4, 5: return 1; default: return 0;
      endcase
    end
    case ((pos - 126) % 24)
      3, 4: return 16; 5: return 32; 6, 7: return 64'hffff; default: return 0;
    endcase
  endfunction

  // Minimal 36-word non-matrix V4 table: header(13)+1 binding(3)+1 action(14)+0 ops+1 view(6)+0 chains+0 locks = 36.
  function automatic logic [63:0] min36_v4(input int pos);
    if (pos < 13) begin
      case (pos)
        0: return 4096; 4, 5, 7: return 1; default: return 0;
      endcase
    end
    if (pos < 16) begin
      case (pos - 13)
        0: return 1; 2: return 256; default: return 0;
      endcase
    end
    if (pos < 30) begin
      case (pos - 16)
        0: return 1; 8: return 256; default: return 0;
      endcase
    end
    case (pos - 30)
      1: return 256; 3: return 4096; 4, 5: return 1; default: return 0;
    endcase
  endfunction

  initial begin
    // 1. Minimal 36-word non-matrix V4 table: partial prefix never activates; exact final word activates.
    restart();
    count = 11'd36;
    for (int i = 0; i < 36; i++) begin
      ck(!fault && active == 2'b00 && !supported[0] && !table_complete[0] && !query_valid,
         "no V4 authority from a partial 36-word stream");
      send_word(i, min36_v4(i));
    end
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && !table_unwired[0] &&
       supported[0] && active == 2'b10 && query_valid,
       "exact final word of 36-word table activates CAM 1");

    // 2. Valid 1-chain VRF reference table on Slot A + tail c048_tm12 on Slot B.
    restart();
    count = 11'd112;
    for (int i = 0; i < 112; i++) begin
      ck(!fault && active == 2'b00 && !supported[0] && !query_valid, "partial 1-chain VRF exposed");
      send_word(i, one_chain_v4(i, 0, 0, 0, 0, 0, 16, 16, 32, 64'hffff, 64'hffff,
                                16417, 210, 16450, 457, 16417, 210, 64'd2));
    end
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && !table_unwired[0] &&
       supported == 2'b01 && active == 2'b10 && query_valid && chain_valid && chain[5] == 32,
       "valid 1-chain VRF activates slot 0 / CAM 1");
    arm(1'b1);
    count = 11'd112;
    for (int i = 0; i < 112; i++) begin
      ck(!fault && active == 2'b10 && !supported[1], "partial slot B V4 stream exposed");
      send_word(i, one_chain_v4(i, 0, 0, 0, 0, 1, 12, 11, 5, 64'h0fff, 64'h07ff,
                                12321, 210, 12322, 457, 12321, 210, 64'd2));
    end
    #1;
    ck(!fault && supported == 2'b11 && active == 2'b11 && table_complete == 2'b11 &&
       table_struct_ok == 2'b11 && table_unwired == 2'b00,
       "slot B c048_tm12 VRF activates alongside slot A");

    // 3. CAM identity mismatch + revocation (sticky, no resurrection).
    slot = 1'b0; epoch = 64'd9; #1;
    ck(active == 2'b01 && !supported[0] && !query_valid, "high 64-bit epoch mismatch revokes slot 0");
    tick(); epoch = 64'h1_0000_0009; #1;
    ck(active == 2'b01 && !supported[0] && !query_valid, "revoked V4 slot cannot resurrect");
    slot = 1'b1; ready = 2'b10; #1;
    ck(active == 2'b00 && !supported[1] && !query_valid, "ready loss clears slot B");

    // 4. Counter upper bound 1501 representable; 1502 and 35 fault; frame > 31744 faults.
    restart(); count = 11'd1501; send_word(0, 31744);
    ck(!fault && !supported[0] && active == 2'b00, "1501 words and 31744B frame accepted");
    restart(); count = 11'd1502; send_word(0, 31744);
    ck(fault && !supported[0] && active == 2'b00, "1502 words over V4 bound faults");
    restart(); count = 11'd35; send_word(0, 4096);
    ck(fault && !supported[0] && active == 2'b00, "35 words below MIN_WORDS faults");
    restart(); count = 11'd36; send_word(0, 31745);
    ck(fault && !supported[0] && active == 2'b00, "frame > 31744 faults");

    // 5. Structurally invalid table (chain does not depend on phase):
    //    table_complete=1, table_struct_ok=0, supported=0, active_o=0 (NO active_o/exec_ref leak!).
    restart();
    count = 11'd112;
    for (int i = 0; i < 112; i++)
      send_word(i, one_chain_v4(i, 0, 0, 0, 0, 0, 16, 16, 32, 64'hffff, 64'hffff,
                                16417, 210, 16450, 457, 16417, 210, 64'd0));
    #1;
    ck(!fault && table_complete[0] && !table_struct_ok[0] && !supported[0] && active == 2'b00,
       "structurally invalid V4 table must block BOTH supported_o and active_o");

    // 6. Structurally valid but UNWIRED: last_use_enable=1 -> table_struct_ok=1, table_unwired=1,
    //    supported=0, active_o=0 (NO active_o/exec_ref leak!).
    restart();
    count = 11'd112;
    for (int i = 0; i < 112; i++)
      send_word(i, one_chain_v4(i, 1, 0, 64'd4, 0, 0, 16, 16, 32, 64'hffff, 64'hffff,
                                16417, 210, 16450, 457, 16417, 210, 64'd2));
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && table_unwired[0] &&
       !supported[0] && active == 2'b00 && lu_enable[0],
       "unwired last_use must block BOTH supported_o and active_o");

    // 7. Structurally valid but UNWIRED: preload + source_lock -> table_struct_ok=1, table_unwired=1,
    //    supported=0, active_o=0.
    restart();
    count = 11'd120;
    for (int i = 0; i < 120; i++) send_word(i, one_chain_preload_v4(i));
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && table_unwired[0] &&
       !supported[0] && active == 2'b00 && sl_counts[0] == 6'd1,
       "unwired preload/source_lock must block BOTH supported_o and active_o");

    // 8. N=1 bank1 -> table_struct_ok=1, table_unwired=1, supported=0, active_o=0.
    restart();
    count = 11'd112;
    for (int i = 0; i < 112; i++)
      send_word(i, one_chain_v4(i, 0, 0, 0, 1, 0, 16, 16, 32, 64'hffff, 64'hffff,
                                16417, 210, 16450, 457, 16417, 210, 64'd2));
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && table_unwired[0] &&
       !supported[0] && active == 2'b00,
       "N=1 bank1 must be classified unwired and block active_o");

    // 9. N=1 same-phase multi-chain on bank0 -> table_struct_ok=1, table_unwired=1, supported=0, active_o=0;
    //    whereas N=4 (dut_m) accepts 2 chains in the same phase on slots 0/1!
    restart();
    count = 11'd174;
    for (int i = 0; i < 174; i++) send_word(i, two_chain_same_phase_v4(i, 1, 0, 0));
    #1;
    ck(!fault && table_complete[0] && table_struct_ok[0] && table_unwired[0] &&
       !supported[0] && active == 2'b00,
       "N=1 same-phase multi-chain must be classified unwired and block active_o");

    m_restart();
    m_count = 11'd174;
    for (int i = 0; i < 174; i++) m_send_word(i, two_chain_same_phase_v4(i, 2, 1, 1));
    #1;
    ck(!m_fault && m_complete[0] && m_struct_ok[0] && !m_unwired[0] &&
       m_supported[0] && m_active == 2'b10,
       "N=4 two-chain same-phase VRF with bank1 is supported and activates CAM 1");

    $display("V4_07_PASS tb_cu_v4_tables checks=%0d", checks);
    $finish;
  end
endmodule
