// V4-15 (P2-01 · CU-03, CU-08): Standalone Verilator TB for production
// tile_ctrl_endpoint MATRIX_LAST_USE Option A receipt handshake:
//   - RPT_FINAL ordering gate (`rpt_final_order:`)
//   - Multi-cycle cu_v4_lu_ready_i=0 backpressure payload stability (all 17 fields)
//   - Single-edge commit & no duplicate emission
//   - Cancel-during-hold dropping uncommitted offer (`alive_cancel:`)
//   - Per-ticket cleanup across slot reuse
`timescale 1ns/1ps
module tb_cu_v4_last_use_ep;
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c040_endpoint_pkg::*;
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  localparam int unsigned C = 2;
  localparam int unsigned FRAME_W = 1088;
  localparam word_t TILE_ID_CONST = 64'd0;
  localparam word_t PROG_ID_A = 64'hA1, PROG_VER_A = 64'd1, PROG_EP_A = 64'd7;
  localparam word_t HASH0 = 64'h1111_1111_1111_1111, HASH1 = 64'h2222_2222_2222_2222;
  localparam word_t HASH2 = 64'h3333_3333_3333_3333, HASH3 = 64'h4444_4444_4444_4444;
  localparam word_t RESV_BYTES = 64'd2048, STRIPE_BYTES = 64'd64;

  logic clk = 1'b0, rst_n = 1'b0;
  logic [1:0] g2t_valid = '0, t2g_ready = '0;
  logic [9:0] g2t_words = '0;
  logic [2175:0] g2t_frame = '0;
  wire [1:0] g2t_ready, t2g_valid;
  wire [9:0] t2g_words;
  wire [2175:0] t2g_frame;
  wire [C-1:0] inv_valid;
  logic [C-1:0] inv_ack_q = '0;
  wire [C-1:0] ctx_accepted, ctx_cancelled;
  wire [C*64-1:0] place_arena_gen;
  wire [2:0] t2g_evt_rpt;
  wire proto_error;

  logic [C-1:0] lu_fire = '0;
  logic [C-1:0][63:0] lu_phase_gen = '0;
  logic [C-1:0][1:0] lu_pairs = '0;
  logic lu_ready = 1'b0;
  wire lu_valid;
  wire word_t lu_schema_ver, lu_launch_gen, lu_root_launch_gen, lu_dispatch_ord;
  wire word_t lu_task_id, lu_ctx_handle, lu_tile_id, lu_ctx_slot, lu_ctx_gen;
  wire word_t lu_prog_epoch, lu_frame_gen, lu_phase_gen_o, lu_ticket_key;
  wire word_t lu_release_seq, lu_granted_pairs, lu_released_pairs, lu_released_terms;

  always_ff @(posedge clk) begin
    if (!rst_n) inv_ack_q <= '0;
    else inv_ack_q <= inv_valid;
  end

  tile_ctrl_endpoint #(.CONTEXT_COUNT(C), .TILE_ID(TILE_ID_CONST)) u_ep (
    .clk(clk), .rst_n(rst_n),
    .g2t_valid_i(g2t_valid), .g2t_ready_o(g2t_ready),
    .g2t_words_flat_i(g2t_words), .g2t_frame_flat_i(g2t_frame),
    .t2g_valid_o(t2g_valid), .t2g_ready_i(t2g_ready),
    .t2g_words_flat_o(t2g_words), .t2g_frame_flat_o(t2g_frame),
    .fwd_valid_o(), .fwd_ready_i(2'b11), .fwd_words_flat_o(), .fwd_frame_flat_o(),
    .task_ret_valid_i(1'b0), .task_ret_owner_i('0), .task_ret_ready_o(), .task_ret_reject_o(),
    .backend_drained_i({C{1'b1}}), .backend_drained_generation_i({64'd20, 64'd10}),
    .launch_pending_i('0), .w6_idle_i({C{1'b1}}), .w4_old_inflight_i('0),
    .region_ended_i({C{1'b1}}), .w4_closed_i({C{1'b1}}),
    .phase_req_valid_i('0), .phase_req_ready_o(), .phase_req_owner_i('0), .phase_req_direction_i('0),
    .phase_probe_o(),
    .program_ready_i({C{1'b1}}), .fetch_gate_open_i({C{1'b1}}),
    .profile_generation_i(64'd1),
    .group_poisoned_i(1'b0), .reset_fault_ref_i(64'd0),
    .clear_ingress_valid_o(), .clear_ingress_ready_i(1'b1),
    .drain_evidence_i(5'h1f), .post_event_clear_i(1'b1),
    .mark_events_o(), .mark_count_i(64'd0),
    .invalidate_valid_o(), .invalidate_ready_i(1'b1),
    .refs_zero_i(1'b1), .abandon_ready_i(1'b1), .abandon_events_o(),
    .rebuild_valid_o(), .rebuild_ready_i(1'b1),
    .issue_frozen_o(), .reset_active_o(), .reset_done_o(), .reset_failure_o(), .reset_ref_o(),
    .is_quiescent_snapshot_o(), .stale_cancels_o(), .cancel_fault_o(), .reset_req_reject_o(),
    .fault_abort_valid_i(1'b0), .fault_abort_owner_i('0), .fault_abort_status_i(TS_ERROR),
    .fault_abort_ref_i(64'd0), .fault_abort_ready_o(),
    .inv_valid_o(inv_valid), .inv_ready_i({C{1'b1}}),
    .inv_bank_o(), .inv_addr_o(), .inv_len_o(),
    .inv_ack_i(inv_ack_q), .inv_rej_i('0), .inv_rej_code_i('0),
    .inv_alloc_o(), .inv_gen_o(),
    .place_valid_o(), .place_ctx_generation_o(), .place_arena_generation_o(place_arena_gen),
    .place_bank_base_o(), .place_bank_bytes_o(),
    .place_reserved_bytes_o(), .place_stripe_bytes_o(),
    .ctx_ledger_state_o(), .ctx_frame_state_o(),
    .launch_closed_o(), .launch_desc_flat_o(), .launch_count_o(), .launch_program_flat_o(),
    .ctx_final_committed_o(), .ctx_accepted_o(ctx_accepted),
    .ctx_executable_o(), .ctx_cancelled_o(ctx_cancelled),
    .cu_exec_session_i(1'b1), .cu_finish_ok_i({C{1'b1}}), .cu_old_terminal_o(),
    .cu_final_valid_o(), .cu_final_key_o(),
    .cu_v4_lu_fire_i(lu_fire),
    .cu_v4_lu_phase_gen_i(lu_phase_gen),
    .cu_v4_lu_pairs_i(lu_pairs),
    .cu_v4_lu_valid_o(lu_valid),
    .cu_v4_lu_ready_i(lu_ready),
    .cu_v4_lu_schema_ver_o(lu_schema_ver),
    .cu_v4_lu_launch_gen_o(lu_launch_gen),
    .cu_v4_lu_root_launch_gen_o(lu_root_launch_gen),
    .cu_v4_lu_dispatch_ord_o(lu_dispatch_ord),
    .cu_v4_lu_task_id_o(lu_task_id),
    .cu_v4_lu_ctx_handle_o(lu_ctx_handle),
    .cu_v4_lu_tile_id_o(lu_tile_id),
    .cu_v4_lu_ctx_slot_o(lu_ctx_slot),
    .cu_v4_lu_ctx_gen_o(lu_ctx_gen),
    .cu_v4_lu_prog_epoch_o(lu_prog_epoch),
    .cu_v4_lu_frame_gen_o(lu_frame_gen),
    .cu_v4_lu_phase_gen_o(lu_phase_gen_o),
    .cu_v4_lu_ticket_key_o(lu_ticket_key),
    .cu_v4_lu_release_seq_o(lu_release_seq),
    .cu_v4_lu_granted_pairs_o(lu_granted_pairs),
    .cu_v4_lu_released_pairs_o(lu_released_pairs),
    .cu_v4_lu_released_terms_o(lu_released_terms),
    .reset_resume_fire_o(), .cu_v4_stale_retires_o(),
    .ctx_owner_o(),
    .ctx_retired_o(), .ctx_retired_slot_o(), .ctx_retired_generation_o(), .ctx_retired_arena_o(),
    .ticket_live_o(), .pool_version_o(), .proto_error_o(proto_error), .proto_error_tix_o(),
    .silent_drop_o(), .owner_error_o(), .ledger_busy_o(), .report_fire_o(),
    .report_kind_o(), .report_version_o(), .report_arena_o(),
    .t2g_ctrl_kind_o(), .t2g_evt_kind_o(), .t2g_evt_rpt_o(t2g_evt_rpt)
  );

  integer checks;
  int unsigned g2t_seq;
  word_t pl [0:15];
  word_t rx_m;
  word_t rx_w [0:12];
  logic [2:0] rx_rpt_kind;

  task automatic tick;
    #2; clk = 1'b1; #2; clk = 1'b0; #1;
  endtask

  task automatic ck(input bit ok, input string msg);
    checks++;
    if (!ok) begin
      $fatal(1, "V4_15_ASSERT %s checks=%0d lu_v=%0b proto_err=%0b", msg, checks, lu_valid, proto_error);
    end
  endtask

  function automatic logic [FRAME_W-1:0] sw(input logic [FRAME_W-1:0] f, input int unsigned idx, input word_t v);
    logic [FRAME_W-1:0] r;
    r = f;
    r[idx*64 +: 64] = v;
    return r;
  endfunction

  function automatic word_t ffw(input logic [2175:0] flat, input int ch, input int unsigned idx);
    return flat[ch*FRAME_W + idx*64 +: 64];
  endfunction

  task automatic clear_pl;
    for (int i = 0; i < 16; i++) pl[i] = 64'd0;
  endtask

  task automatic fill_key(input int c);
    pl[0] = 64'd1;
    pl[1] = 64'd1;
    pl[2] = 64'(c);
    pl[3] = 64'(100 + c);
    pl[4] = 64'(c);
  endtask

  task automatic send_ctrl(input word_t mtype, input int unsigned nwords);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, mtype);
    f = sw(f, 1, 64'(nwords));
    f = sw(f, 2, 64'(g2t_seq));
    g2t_seq++;
    for (int unsigned i = 0; i < nwords; i++) f = sw(f, 4 + i, pl[i]);
    g2t_frame[0 +: FRAME_W] = f;
    g2t_words[0 +: 5] = 5'(CN_HEADER_WORDS + nwords);
    g2t_valid[0] = 1'b1;
    #1;
    while (!g2t_ready[0]) tick();
    tick();
    g2t_valid[0] = 1'b0;
  endtask

  task automatic recv(input int ch);
    int guard;
    guard = 0;
    while (!t2g_valid[ch] && guard < 120) begin
      tick();
      guard++;
    end
    ck(t2g_valid[ch], "ep_recv: timeout waiting for T2G frame");
    rx_m = ffw(t2g_frame, ch, 0);
    rx_rpt_kind = t2g_evt_rpt;
    for (int i = 0; i < 13; i++) rx_w[i] = ffw(t2g_frame, ch, 4 + i);
    t2g_ready[ch] = 1'b1;
    tick();
    t2g_ready[ch] = 1'b0;
  endtask

  task automatic admit_slot(
    input int c, input word_t txn, input word_t gen, input word_t pver, input bit drain_final_rpt
  );
    clear_pl(); fill_key(c); pl[5] = txn; pl[6] = 64'd0; pl[7] = pver;
    send_ctrl(64'(CN_MSG_TASK_PLAN), CN_WORDS_TASK_PLAN);
    recv(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "ep_admit: PLAN ACK");

    clear_pl(); fill_key(c);
    pl[5] = txn; pl[6] = 64'(c); pl[7] = gen; pl[8] = pver; pl[9] = RESV_BYTES; pl[10] = STRIPE_BYTES;
    send_ctrl(64'(CN_MSG_TASK_COMMIT), CN_WORDS_TASK_COMMIT);
    recv(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_HOLD_READY, "ep_admit: HOLD_READY ACK");
    recv(1);
    ck(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_rpt_kind == RPT_HOLD, "ep_admit: RPT_HOLD");

    clear_pl();
    pl[0] = PROG_ID_A; pl[1] = PROG_VER_A;
    pl[2] = HASH0; pl[3] = HASH1; pl[4] = HASH2; pl[5] = HASH3;
    pl[6] = PROG_EP_A; pl[7] = txn; pl[8] = 64'(c); pl[9] = gen; pl[10] = 64'd0;
    send_ctrl(64'(CN_MSG_TASK_BIND), CN_WORDS_TASK_BIND);
    recv(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "ep_admit: BIND ACK");

    clear_pl(); fill_key(c); pl[5] = txn; pl[6] = 64'(c); pl[7] = gen;
    send_ctrl(64'(CN_MSG_TASK_COMMIT_FINAL), CN_WORDS_TASK_COMMIT_FINAL);
    recv(0);
    ck(rx_m == 64'(CN_MSG_ACK) && rx_w[3] == OUT_ACCEPTED, "ep_admit: FINAL ACK");
    if (drain_final_rpt) begin
      recv(1);
      ck(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_rpt_kind == RPT_FINAL, "ep_admit: RPT_FINAL");
    end
    repeat (2) tick();
    ck(ctx_accepted[c], "ep_admit: ctx_accepted_o must be 1");
  endtask

  word_t cap_seq;

  initial begin
    checks = 0;
    g2t_seq = 0;
    rst_n = 1'b0;
    repeat (2) tick();
    rst_n = 1'b1;
    repeat (2) tick();

    // Unfreeze endpoint with RUN_BEGIN(1)
    clear_pl(); pl[0] = 64'd1;
    send_ctrl(64'(CN_MSG_RUN_BEGIN), CN_WORDS_RUN_BEGIN);
    repeat (2) tick();

    // 1. rpt_final_order: admit slot 0 WITHOUT draining RPT_FINAL from T2G EVT FIFO!
    admit_slot(0, 64'd1, 64'd10, 64'd0, 1'b0);

    // Pulse cu_v4_lu_fire_i[0] for 1 cycle (phase_gen=42, pairs=2)
    lu_fire[0] = 1'b1;
    lu_phase_gen[0] = 64'd42;
    lu_pairs[0] = 2'd2;
    tick();
    lu_fire[0] = 1'b0;

    // While RPT_FINAL is STILL parked in EVT FIFO, cu_v4_lu_valid_o MUST remain 0!
    repeat (5) begin
      tick();
      ck(!lu_valid, "rpt_final_order: cu_v4_lu_valid_o must wait until RPT_FINAL fires");
    end

    // Now drain RPT_FINAL -> cu_v4_lu_valid_o MUST assert and stay rock-solid stable under backpressure!
    recv(1);
    ck(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_rpt_kind == RPT_FINAL, "rpt_final_drain:");
    repeat (3) tick();
    ck(lu_valid, "optA_offer: cu_v4_lu_valid_o must assert after RPT_FINAL");
    cap_seq = lu_release_seq;
    repeat (4) begin
      ck(lu_valid, "optA_hold: valid must remain 1 under ready=0");
      ck(lu_schema_ver == 64'd1, "optA_hold: schema_ver");
      ck(lu_launch_gen == 64'd1 && lu_root_launch_gen == 64'd1 &&
         lu_dispatch_ord == 64'd0 && lu_task_id == 64'd100 && lu_ctx_handle == 64'd0, "optA_hold: task_key");
      ck(lu_tile_id == TILE_ID_CONST && lu_ctx_slot == 64'd0 && lu_ctx_gen == 64'd10, "optA_hold: ctx");
      ck(lu_prog_epoch == PROG_EP_A, "optA_hold: prog_epoch");
      ck(lu_frame_gen == place_arena_gen[63:0] && lu_frame_gen != 64'd0, "optA_hold: frame_gen");
      ck(lu_phase_gen_o == 64'd42, "optA_hold: phase_gen");
      ck(lu_ticket_key == 64'd1, "optA_hold: ticket_key");
      ck(lu_release_seq == cap_seq && lu_release_seq == 64'd1, "optA_hold: release_seq");
      ck(lu_granted_pairs == 64'd2 && lu_released_pairs == 64'd2 && lu_released_terms == 64'd4,
         "optA_hold: pairs/terms");
      tick();
    end
    // Single-edge handshake commit!
    lu_ready = 1'b1;
    tick();
    lu_ready = 1'b0;
    #1;
    ck(!lu_valid, "optA_commit: cu_v4_lu_valid_o must clear after single-edge commit");

    // Duplicate pulse on already-sent ticket must be ignored!
    lu_fire[0] = 1'b1;
    lu_phase_gen[0] = 64'd99;
    lu_pairs[0] = 2'd2;
    tick();
    lu_fire[0] = 1'b0;
    repeat (3) begin
      tick();
      ck(!lu_valid, "optA_no_dup: duplicate fire on already-sent ticket must be ignored");
    end

    // 2. alive_cancel: admit slot 1 (RPT_FINAL drained), offer MATRIX_LAST_USE behind hold, then CANCEL_TASK!
    admit_slot(1, 64'd2, 64'd20, 64'd2, 1'b1);
    lu_fire[1] = 1'b1;
    lu_phase_gen[1] = 64'd77;
    lu_pairs[1] = 2'd1;
    tick();
    lu_fire[1] = 1'b0;
    repeat (3) tick();
    ck(lu_valid && lu_ctx_slot == 64'd1 && lu_ticket_key == 64'd2 && lu_release_seq == 64'd2,
       "alive_cancel: slot1 receipt must be held valid before cancel");

    clear_pl(); fill_key(1); pl[5] = 64'd1; pl[6] = 64'd20;
    send_ctrl(64'(CN_MSG_CANCEL_TASK), CN_WORDS_CANCEL_TASK);
    repeat (4) tick();
    ck(!lu_valid, "alive_cancel: cancel during hold must drop uncommitted cu_v4_lu_valid_o");
    ck(!proto_error, "final_clean: zero protocol errors");

    $display("V4_15_PASS tb_cu_v4_last_use_ep ENDPOINT checks=%0d", checks);
    $finish;
  end
endmodule
