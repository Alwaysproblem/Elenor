// tb_ctrl_endpoint.sv — C040a: the real Tile CTRL/EVENT endpoint against its
// real owners.
//
// DUT: rtl/w1/tile_ctrl_endpoint.sv (it owns the real arena_ledger with its
// real slot_frame, the real terminal_store and the real reset_endpoint). The
// bench adds the real l1_bank as an independent dependency on the endpoint's
// exported C029 invalidation master port: a retirement clears real validity
// bits through real bank handshakes, never a tied-true ACK.
//
// Evidence scope: every Core / engine / W4 / W6 / residency / credit fact is
// driven by the bench as an explicit owner-side input. Nothing here executes
// a Core, invents program bytes or computes a result: the bench is UNIT
// evidence for the admission and retirement protocol, not a oneTile run.
//
// Observed behavior (every frame is read back from the real links):
//   HOLD/BIND never execute; FINAL starts the Task only after its ACK fired;
//   two Contexts never oversell; stale tickets compensate; BIND mismatch /
//   zero descriptors; a bind fault compensates before FINAL; RETIRE needs the
//   exact authority and publishes exactly one physical retirement of that
//   Task (ctx_retired_o), never for a stale or unmatched RETIRE; a delayed
//   bank invalidation delays TASK_COMPLETION;
//   CTRL/EVENT backpressure keeps frames stable and sequences gapless; a
//   reset DRAIN waits for an EVENT byte still on the link.
//
// One `C040A_PASS tb_ctrl_endpoint contexts=N checks=M reports=K` record per
// green run; one `C040A_RPT` line per RESOURCE_UPDATE that fired on EVENT,
// in order, for the Group-side replay test.
`timescale 1ns/1ps
module tb_ctrl_endpoint #(parameter int unsigned CONTEXT_COUNT = 2);
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c040_endpoint_pkg::*;

  localparam int unsigned BANKS = BANK_COUNT;
  localparam int unsigned SLOTS = SLOT_COUNT;
  localparam int unsigned DBYTES = DATA_BYTES;
  localparam int unsigned FRAME_W = 1088;
  localparam int unsigned BYTE_AW = $clog2(BANK_BYTES) + 1;
  localparam int unsigned CTX_AW = (CONTEXT_COUNT <= 1) ? 1 : $clog2(CONTEXT_COUNT);
  localparam int unsigned BANK_AW = (BANKS <= 1) ? 1 : $clog2(BANKS);
  localparam int unsigned SLOT_AW = (SLOTS <= 1) ? 1 : $clog2(SLOTS);
  localparam int unsigned SEG_AW = $clog2(BANKS + 1);
  localparam int unsigned DESC_W = $bits(launch_desc_t);
  localparam int unsigned DESC_SLOTS = SLOT_COUNT;
  localparam int unsigned BIND_ID_W = 7;
  localparam int unsigned TICKETS = 16;   // tile_ctrl_endpoint default
  localparam word_t TILE = 64'h0000_0100_0000_C040;   // upper bits set: full-width compare
  localparam int SPM0 = SPM_BYTES_PER_BANK[0];
  localparam int CAPACITY = SPM0 - SYSTEM_RESERVED_BYTES;   // 63488 = 992 stripes of 64
  localparam int START = ((SYSTEM_RESERVED_BYTES + 63) / 64) * 64;   // 2048
  localparam word_t RESV = 64'd2048;     // the C038 scalar layout reservation
  localparam word_t STRIPE = 64'd64;     // its stripe
  localparam word_t FULL_HOLD = (64'(CAPACITY) / STRIPE) * STRIPE * 64'(BANKS);
  localparam word_t BIG_HOLD = FULL_HOLD - RESV;
  localparam logic [3:0] FST_IDLE = 4'd0, FST_ACTIVE = 4'd7, FST_PREPARED = 4'd9;
  localparam logic [1:0] LCS_FREE = 2'd0, LCS_HELD = 2'd1, LCS_BOUND = 2'd2;
  localparam logic [DBYTES*8-1:0] WORD_A = {DBYTES{8'hA5}};
  localparam word_t PROG_A = 64'h0000_0000_0000_00A1, PROG_A_VER = 64'd1, PROG_A_EPOCH = 64'd1;
  localparam word_t PROG_B = 64'h0000_0000_0000_00B2;
  localparam word_t HASH0 = 64'h1111111111111111, HASH1 = 64'h2222222222222222,
                  HASH2 = 64'h3333333333333333, HASH3 = 64'h4444444444444444;

  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  // ---- DUT boundary ----
  logic [1:0] g2t_valid_i = '0, t2g_ready_i = '0, fwd_ready_i = '0;
  logic [9:0] g2t_words_flat_i = '0;
  logic [2175:0] g2t_frame_flat_i = '0;
  logic [1:0] t2g_valid_o, g2t_ready_o, fwd_valid_o;
  logic [9:0] t2g_words_flat_o, fwd_words_flat_o;
  logic [2175:0] t2g_frame_flat_o, fwd_frame_flat_o;
  logic [CONTEXT_COUNT-1:0] backend_drained_i = '0, launch_pending_i = '0, w6_idle_i = '0;
  logic [CONTEXT_COUNT-1:0] w4_old_inflight_i = '0, region_ended_i = '0, w4_closed_i = '0;
  logic [CONTEXT_COUNT*64-1:0] backend_drained_generation_i = '0;
  logic task_ret_valid_i = 1'b0;
  owner_t task_ret_owner_i = '0;
  logic task_ret_ready_o, task_ret_reject_o;
  logic [CONTEXT_COUNT-1:0] phase_req_valid_i = '0, phase_req_direction_i = '0, phase_req_ready_o;
  owner_t [CONTEXT_COUNT-1:0] phase_req_owner_i;
  logic [CONTEXT_COUNT-1:0] program_ready_i = '0, fetch_gate_open_i = '0;
  word_t profile_generation_i = 64'd7;
  logic group_poisoned_i = 1'b0;
  word_t reset_fault_ref_i = 64'hF000_0000_0000_0055;
  logic clear_ingress_valid_o, clear_ingress_ready_i = 1'b0;
  logic [4:0] drain_evidence_i = '1;
  logic post_event_clear_i = 1'b1;
  logic mark_events_o, invalidate_valid_o, abandon_events_o, rebuild_valid_o;
  word_t mark_count_i = 64'd3;
  logic invalidate_ready_i = 1'b0, refs_zero_i = 1'b0, abandon_ready_i = 1'b0, rebuild_ready_i = 1'b0;
  logic issue_frozen_o, reset_active_o, reset_done_o, reset_failure_o, cancel_fault_o, reset_req_reject_o;
  word_t reset_ref_o, stale_cancels_o;
  logic [5:0] is_quiescent_snapshot_o;
  logic fault_abort_valid_i = 1'b0, fault_abort_ready_o;
  owner_t fault_abort_owner_i = '0;
  task_status_t fault_abort_status_i = TS_ERROR;
  word_t fault_abort_ref_i = '0;
  logic [CONTEXT_COUNT-1:0] inv_valid_o, inv_ready_i, inv_ack_i, inv_rej_i;
  logic [CONTEXT_COUNT-1:0][3:0] inv_bank_o;
  logic [CONTEXT_COUNT-1:0][15:0] inv_addr_o;
  logic [CONTEXT_COUNT-1:0][16:0] inv_len_o;
  logic [CONTEXT_COUNT-1:0][2:0] inv_rej_code_i;
  word_t [CONTEXT_COUNT-1:0] inv_alloc_o, inv_gen_o;
  logic [CONTEXT_COUNT-1:0] place_valid_o, launch_closed_o;
  logic [CONTEXT_COUNT*64-1:0] place_ctx_generation_o, place_arena_generation_o;
  logic [CONTEXT_COUNT*BANKS*BYTE_AW-1:0] place_bank_base_o, place_bank_bytes_o;
  logic [CONTEXT_COUNT*64-1:0] place_reserved_bytes_o, place_stripe_bytes_o, launch_count_o;
  logic [CONTEXT_COUNT*2-1:0] ctx_ledger_state_o;
  logic [CONTEXT_COUNT*4-1:0] ctx_frame_state_o;
  logic [CONTEXT_COUNT*DESC_SLOTS*DESC_W-1:0] launch_desc_flat_o;
  logic [CONTEXT_COUNT*BIND_ID_W*64-1:0] launch_program_flat_o;
  logic [CONTEXT_COUNT-1:0] ctx_final_committed_o, ctx_accepted_o, ctx_executable_o, ctx_cancelled_o;
  owner_t [CONTEXT_COUNT-1:0] ctx_owner_o;
  logic [TICKETS-1:0] ticket_live_o;
  word_t pool_version_o;
  logic proto_error_o, silent_drop_o, owner_error_o, ledger_busy_o, report_fire_o;
  // physical retirement fact: one pulse per matched RETIRE, carrying that
  // Task's exact slot / Context generation / Arena generation
  logic ctx_retired_o;
  word_t ctx_retired_slot_o, ctx_retired_generation_o, ctx_retired_arena_o;
  longint unsigned retired_pulses = 0;
  word_t retired_slot = '0, retired_gen = '0, retired_arena = '0;
  logic retired_bad = 1'b0;
  logic [TIX_W-1:0] proto_error_tix_o;
  logic [2:0] report_kind_o, t2g_ctrl_kind_o, t2g_evt_kind_o, t2g_evt_rpt_o;
  word_t report_version_o, report_arena_o;

  tile_ctrl_endpoint #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .TILE_ID(TILE)
  ) dut (
    .clk(clk), .rst_n(rst_n),
    .g2t_valid_i(g2t_valid_i), .g2t_ready_o(g2t_ready_o),
    .g2t_words_flat_i(g2t_words_flat_i), .g2t_frame_flat_i(g2t_frame_flat_i),
    .t2g_valid_o(t2g_valid_o), .t2g_ready_i(t2g_ready_i),
    .t2g_words_flat_o(t2g_words_flat_o), .t2g_frame_flat_o(t2g_frame_flat_o),
    .fwd_valid_o(fwd_valid_o), .fwd_ready_i(fwd_ready_i),
    .fwd_words_flat_o(fwd_words_flat_o), .fwd_frame_flat_o(fwd_frame_flat_o),
    .task_ret_valid_i(task_ret_valid_i), .task_ret_owner_i(task_ret_owner_i),
    .task_ret_ready_o(task_ret_ready_o), .task_ret_reject_o(task_ret_reject_o),
    .backend_drained_i(backend_drained_i),
    .backend_drained_generation_i(backend_drained_generation_i),
    .launch_pending_i(launch_pending_i), .w6_idle_i(w6_idle_i),
    .w4_old_inflight_i(w4_old_inflight_i), .region_ended_i(region_ended_i),
    .w4_closed_i(w4_closed_i),
    .phase_req_valid_i(phase_req_valid_i), .phase_req_ready_o(phase_req_ready_o),
    .phase_req_owner_i(phase_req_owner_i), .phase_req_direction_i(phase_req_direction_i),
    .phase_probe_o(),
    .program_ready_i(program_ready_i), .fetch_gate_open_i(fetch_gate_open_i),
    .profile_generation_i(profile_generation_i),
    .group_poisoned_i(group_poisoned_i), .reset_fault_ref_i(reset_fault_ref_i),
    .clear_ingress_valid_o(clear_ingress_valid_o), .clear_ingress_ready_i(clear_ingress_ready_i),
    .drain_evidence_i(drain_evidence_i), .post_event_clear_i(post_event_clear_i),
    .mark_events_o(mark_events_o), .mark_count_i(mark_count_i),
    .invalidate_valid_o(invalidate_valid_o), .invalidate_ready_i(invalidate_ready_i),
    .refs_zero_i(refs_zero_i), .abandon_ready_i(abandon_ready_i),
    .abandon_events_o(abandon_events_o),
    .rebuild_valid_o(rebuild_valid_o), .rebuild_ready_i(rebuild_ready_i),
    .issue_frozen_o(issue_frozen_o), .reset_active_o(reset_active_o),
    .reset_done_o(reset_done_o), .reset_failure_o(reset_failure_o), .reset_ref_o(reset_ref_o),
    .is_quiescent_snapshot_o(is_quiescent_snapshot_o), .stale_cancels_o(stale_cancels_o),
    .cancel_fault_o(cancel_fault_o), .reset_req_reject_o(reset_req_reject_o),
    .fault_abort_valid_i(fault_abort_valid_i), .fault_abort_owner_i(fault_abort_owner_i),
    .fault_abort_status_i(fault_abort_status_i), .fault_abort_ref_i(fault_abort_ref_i),
    .fault_abort_ready_o(fault_abort_ready_o),
    .inv_valid_o(inv_valid_o), .inv_ready_i(inv_ready_i),
    .inv_bank_o(inv_bank_o), .inv_addr_o(inv_addr_o), .inv_len_o(inv_len_o),
    .inv_ack_i(inv_ack_i), .inv_rej_i(inv_rej_i), .inv_rej_code_i(inv_rej_code_i),
    .inv_alloc_o(inv_alloc_o), .inv_gen_o(inv_gen_o),
    .place_valid_o(place_valid_o),
    .place_ctx_generation_o(place_ctx_generation_o), .place_arena_generation_o(place_arena_generation_o),
    .place_bank_base_o(place_bank_base_o), .place_bank_bytes_o(place_bank_bytes_o),
    .place_reserved_bytes_o(place_reserved_bytes_o), .place_stripe_bytes_o(place_stripe_bytes_o),
    .ctx_ledger_state_o(ctx_ledger_state_o), .ctx_frame_state_o(ctx_frame_state_o),
    .launch_closed_o(launch_closed_o), .launch_desc_flat_o(launch_desc_flat_o),
    .launch_count_o(launch_count_o), .launch_program_flat_o(launch_program_flat_o),
    .ctx_final_committed_o(ctx_final_committed_o), .ctx_accepted_o(ctx_accepted_o),
    .ctx_executable_o(ctx_executable_o), .ctx_cancelled_o(ctx_cancelled_o),
    .ctx_owner_o(ctx_owner_o),
    .ticket_live_o(ticket_live_o), .pool_version_o(pool_version_o),
    .proto_error_o(proto_error_o), .proto_error_tix_o(proto_error_tix_o),
    .silent_drop_o(silent_drop_o), .owner_error_o(owner_error_o),
    .ledger_busy_o(ledger_busy_o), .report_fire_o(report_fire_o),
    .report_kind_o(report_kind_o), .report_version_o(report_version_o), .report_arena_o(report_arena_o),
    .ctx_retired_o(ctx_retired_o),
    .ctx_retired_slot_o(ctx_retired_slot_o),
    .ctx_retired_generation_o(ctx_retired_generation_o),
    .ctx_retired_arena_o(ctx_retired_arena_o),
    .t2g_ctrl_kind_o(t2g_ctrl_kind_o), .t2g_evt_kind_o(t2g_evt_kind_o), .t2g_evt_rpt_o(t2g_evt_rpt_o)
  );

  // ---- the real bank, an independent dependency on the invalidation master ----
  logic [CONTEXT_COUNT-1:0] b_req = '0, b_ready, b_reject, b_write = '0, b_done;
  logic [CONTEXT_COUNT-1:0][63:0] b_txn = '0, b_offer_gen, b_done_gen;
  logic [CONTEXT_COUNT-1:0][SEG_AW-1:0] b_count = '0;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BANK_AW-1:0] b_bank = '0;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BYTE_AW-2:0] b_addr = '0;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BYTE_AW-1:0] b_len = '0;
  logic [CONTEXT_COUNT-1:0] b_wvalid = '0, b_wready, b_rvalid, b_rready = '0;
  logic [CONTEXT_COUNT-1:0][DBYTES*8-1:0] b_wdata = '0, b_rdata;
  logic [CONTEXT_COUNT-1:0][DBYTES-1:0] b_ben;
  logic [CONTEXT_COUNT-1:0][63:0] b_rtxn, b_rgen, b_fin_txn = '0, b_fin_gen = '0;
  logic [CONTEXT_COUNT-1:0] b_fin = '0, b_fin_ready, b_fin_ack, b_fin_reject;
  logic [CONTEXT_COUNT-1:0][BANK_AW-1:0] b_inv_bank;
  logic [CONTEXT_COUNT-1:0][BYTE_AW-2:0] b_inv_addr;
  logic [CONTEXT_COUNT-1:0] bank_inv_ready, bank_inv_valid;
  logic inv_hold [CONTEXT_COUNT];       // bench gate: the bank is busy elsewhere
  for (genvar c = 0; c < CONTEXT_COUNT; c++) begin : adapt
    assign b_inv_bank[c] = BANK_AW'(inv_bank_o[c]);
    assign b_inv_addr[c] = inv_addr_o[c];
    assign bank_inv_valid[c] = inv_valid_o[c] && !inv_hold[c];
    assign inv_ready_i[c] = bank_inv_ready[c] && !inv_hold[c];
    always @(posedge clk) if (rst_n && inv_valid_o[c])
      assert (64'(inv_bank_o[c]) < 64'(BANKS) && 64'(inv_addr_o[c]) + 64'(inv_len_o[c]) <= 64'(BANK_BYTES))
        else $fatal(1, "C040A_ASSERT invalidation outside the bank geometry");
  end
  l1_bank #(.CONTEXT_COUNT(CONTEXT_COUNT)) bank (
    .clk(clk), .rstn(rst_n),
    .req_valid_i(b_req), .req_ready_o(b_ready), .req_rej_o(b_reject), .req_rej_code_o(),
    .req_txn_i(b_txn), .req_generation_o(b_offer_gen), .req_write_i(b_write),
    .req_seg_count_i(b_count), .req_bank_i(b_bank), .req_addr_i(b_addr), .req_len_i(b_len),
    .req_done_o(b_done), .req_done_txn_o(), .req_done_generation_o(b_done_gen),
    .wdata_valid_i(b_wvalid), .wdata_ready_o(b_wready), .wdata_i(b_wdata),
    .rdata_valid_o(b_rvalid), .rdata_ready_i(b_rready), .rdata_txn_o(b_rtxn),
    .rdata_generation_o(b_rgen), .rdata_data_o(b_rdata), .rdata_ben_o(b_ben),
    .fin_valid_i(b_fin), .fin_txn_i(b_fin_txn), .fin_generation_i(b_fin_gen),
    .fin_ready_o(b_fin_ready), .fin_ack_o(b_fin_ack), .fin_rej_o(b_fin_reject), .fin_rej_code_o(),
    .inv_valid_i(bank_inv_valid), .inv_ready_o(bank_inv_ready), .inv_bank_i(b_inv_bank),
    .inv_addr_i(b_inv_addr), .inv_len_i(inv_len_o), .inv_ack_o(inv_ack_i),
    .inv_rej_o(inv_rej_i), .inv_rej_code_o(inv_rej_code_i),
    .profile_set_valid_i(1'b0), .profile_index_i('0), .profile_generation_i(profile_generation_i),
    .profile_set_ready_o(), .profile_ack_o(), .profile_rej_o(), .profile_rej_code_o(),
    // No cache master in this bench: the cache data port is idle and quiescent.
    .cp_valid_i(1'b0), .cp_write_i(1'b0), .cp_bank_i('0), .cp_addr_i('0),
    .cp_beats_i('0), .cp_wmode_i(1'b0), .cp_wdata_valid_i(1'b0), .cp_wdata_i('0),
    .cp_wben_i('0), .cp_rdata_ready_i(1'b0), .cache_quiescent_i(1'b1),
    .cp_ready_o(), .cp_rej_o(), .cp_rej_code_o(), .cp_wdata_ready_o(),
    .cp_rdata_valid_o(), .cp_rdata_o(), .cp_rben_o(), .cp_done_o(), .cp_busy_o(),
    .active_profile_o(), .profile_generation_o()
  );

  // ---- bookkeeping ----
  longint unsigned cycles = 0, checks = 0, inv_acks = 0, inv_held_cycles = 0;
  longint unsigned abandon_fires = 0;
  logic [1:0] stall = '0;                      // Group-side T2G readiness control
  word_t exp_seq [1:0];
  logic held_valid [1:0];
  logic [FRAME_W-1:0] held_frame [1:0];
  logic [4:0] held_words [1:0];
  word_t rx_m, rx_seq;
  logic [2:0] rx_report_kind;
  word_t rx_w [0:12];
  word_t pl [0:15];
  int unsigned g2t_seq = 0;
  word_t k_launch, k_root, k_dispatch, k_task, k_handle;
  word_t ver;                                  // expected pool version
  word_t arena;                                // next Arena generation
  word_t slot_gen [CONTEXT_COUNT];
  int slot_key [CONTEXT_COUNT];
  word_t slot_arena [CONTEXT_COUNT];
  int unsigned rpt_n = 0;
  int rpt_kind [0:63];
  word_t rpt_slot [0:63];
  word_t rpt_gen [0:63];
  word_t rpt_ver [0:63];
  word_t rpt_ar [0:63];
  logic saw_final_accept_kind = 1'b0;
  int unsigned final_accept_fires = 0;
  logic [63:0] bank_generation [CONTEXT_COUNT];
  word_t next_bank_txn = 1;

  task automatic tick();
    @(negedge clk); #1;
  endtask
  task automatic check(input logic cond, input string label);
    checks++;
    if (cond !== 1'b1) $fatal(1, "C040A_ASSERT tb_ctrl_endpoint %s cycle=%0d", label, cycles);
  endtask
  function automatic word_t ffw(input logic [2175:0] flat, input int ch, input int unsigned idx);
    return flat[ch*FRAME_W + idx*64 +: 64];
  endfunction
  function automatic logic [FRAME_W-1:0] sw(input logic [FRAME_W-1:0] f, input int unsigned idx, input word_t v);
    logic [FRAME_W-1:0] r;
    r = f;
    r[idx*64 +: 64] = v;
    return r;
  endfunction
  function automatic string rpt_name(input logic [2:0] k);
    case (k)
      RPT_HOLD: rpt_name = "HOLD";
      RPT_FINAL: rpt_name = "FINAL";
      RPT_ROLLBACK: rpt_name = "ROLLBACK";
      RPT_STALE: rpt_name = "STALE";
      default: rpt_name = "?";
    endcase
  endfunction
  function automatic logic [BYTE_AW-1:0] bank_base(input int c, input int b);
    return place_bank_base_o[(c*BANKS + b)*BYTE_AW +: BYTE_AW];
  endfunction
  function automatic logic [BYTE_AW-1:0] bank_bytes(input int c, input int b);
    return place_bank_bytes_o[(c*BANKS + b)*BYTE_AW +: BYTE_AW];
  endfunction
  function automatic logic [1:0] lstate(input int c);
    return ctx_ledger_state_o[c*2 +: 2];
  endfunction
  function automatic logic [3:0] fstate(input int c);
    return ctx_frame_state_o[c*4 +: 4];
  endfunction
  function automatic logic [DESC_W-1:0] desc_bits(input int c, input int k);
    return launch_desc_flat_o[(c*DESC_SLOTS + k)*DESC_W +: DESC_W];
  endfunction

  // ---- physical retirement fact monitor: one pulse per matched RETIRE ----
  // The pulse is the cycle after the consuming edge, when the Task has
  // already left RUNNING; its three words are that Task's exact generations.
  always @(posedge clk) begin
    if (!rst_n) begin
      retired_pulses <= 64'd0;
      retired_bad <= 1'b0;
    end else if (ctx_retired_o) begin
      retired_pulses <= retired_pulses + 64'd1;
      retired_slot <= ctx_retired_slot_o;
      retired_gen <= ctx_retired_generation_o;
      retired_arena <= ctx_retired_arena_o;
      if (64'(ctx_retired_slot_o) >= 64'(CONTEXT_COUNT)) retired_bad <= 1'b1;
      else if (ctx_accepted_o[int'(ctx_retired_slot_o)]) retired_bad <= 1'b1;
    end
  end

  // ---- link monitor: every T2G fire is logged; a stalled frame is stable ----
  always @(posedge clk) begin
    logic [FRAME_W-1:0] f;
    if (!rst_n) begin
      exp_seq[0] = 64'd0; exp_seq[1] = 64'd0; held_valid[0] = 1'b0; held_valid[1] = 1'b0;
      rpt_n = 0; final_accept_fires = 0;
    end else begin
      cycles++;
      if (abandon_events_o) abandon_fires++;
      if (issue_frozen_o && |(phase_req_valid_i & phase_req_ready_o))
        $fatal(1, "C040A_ASSERT FREEZE accepted a new phase while registering committed work");
      for (int c = 0; c < CONTEXT_COUNT; c++) if (inv_ack_i[c]) inv_acks++;
      for (int c = 0; c < CONTEXT_COUNT; c++) if (inv_hold[c] && inv_valid_o[c]) inv_held_cycles++;
      for (int ch = 0; ch < 2; ch++) begin
        f = t2g_frame_flat_o[ch*FRAME_W +: FRAME_W];
        if (t2g_valid_o[ch]) begin
          if (t2g_ready_i[ch]) begin
            $display("C040A_FRAME channel=%0d words=%0d frame=%h",
                     ch, t2g_words_flat_o[ch*5 +: 5], f);
            if (ffw(t2g_frame_flat_o, ch, 2) !== exp_seq[ch])
              $fatal(1, "C040A_ASSERT link %0d message_seq gap: got %h expected %h cycle=%0d",
                     ch, ffw(t2g_frame_flat_o, ch, 2), exp_seq[ch], cycles);
            exp_seq[ch] = exp_seq[ch] + 64'd1;
            if (ch == 1 && ffw(t2g_frame_flat_o, 1, 0) == 64'(CN_MSG_RESOURCE_UPDATE)) begin
              rpt_kind[rpt_n] = int'(t2g_evt_rpt_o);
              rpt_slot[rpt_n] = ffw(t2g_frame_flat_o, 1, 4 + CN_OFF_RESOURCE_UPDATE_CTX_SLOT);
              rpt_gen[rpt_n] = ffw(t2g_frame_flat_o, 1, 4 + CN_OFF_RESOURCE_UPDATE_CTX_GENERATION);
              rpt_ver[rpt_n] = ffw(t2g_frame_flat_o, 1, 4 + CN_OFF_RESOURCE_UPDATE_VERSION);
              rpt_ar[rpt_n] = ffw(t2g_frame_flat_o, 1, 4 + CN_OFF_RESOURCE_UPDATE_ARENA_ALLOC_GEN);
              $display("C040A_RPT kind=%s slot=%0d gen=%0d version=%0d arena=%0d",
                       rpt_name(t2g_evt_rpt_o), rpt_slot[rpt_n], rpt_gen[rpt_n],
                       rpt_ver[rpt_n], rpt_ar[rpt_n]);
              rpt_n++;
            end
            if (ch == 0 && t2g_ctrl_kind_o == K_FINAL_ACCEPT) begin
              final_accept_fires++;
              saw_final_accept_kind = 1'b1;
            end
            held_valid[ch] = 1'b0;
          end else begin
            // stalled: payload and length must not move until the fire
            if (held_valid[ch] && (f !== held_frame[ch] || t2g_words_flat_o[ch*5 +: 5] !== held_words[ch]))
              $fatal(1, "C040A_ASSERT link %0d changed a stalled frame cycle=%0d", ch, cycles);
            held_valid[ch] = 1'b1;
            held_frame[ch] = f;
            held_words[ch] = t2g_words_flat_o[ch*5 +: 5];
          end
        end else begin
          held_valid[ch] = 1'b0;
        end
      end
      // No oversell, at every cycle: the real reservations never exceed a bank.
      for (int b = 0; b < BANKS; b++) begin
        logic [63:0] used;
        used = 64'd0;
        for (int c = 0; c < CONTEXT_COUNT; c++) used = used + 64'(bank_bytes(c, b));
        if (used > 64'(CAPACITY)) $fatal(1, "C040A_ASSERT oversell on bank %0d cycle=%0d", b, cycles);
      end
      if (proto_error_o || owner_error_o)
        $fatal(1, "C040A_ASSERT endpoint protocol/owner error tix=%0d cycle=%0d", proto_error_tix_o, cycles);
    end
  end

  // ---- frame helpers ----
  task automatic clear_pl();
    for (int i = 0; i < 16; i++) pl[i] = 64'd0;
  endtask
  task automatic send(input int ch, input word_t mtype, input int unsigned nwords,
                      input int unsigned link_words);
    logic [FRAME_W-1:0] f;
    f = '0;
    f = sw(f, 0, mtype);
    f = sw(f, 1, 64'(nwords));
    f = sw(f, 2, 64'(g2t_seq));
    g2t_seq++;
    for (int unsigned i = 0; i < nwords; i++) f = sw(f, 4 + i, pl[i]);
    tick();
    g2t_frame_flat_i[ch*FRAME_W +: FRAME_W] = f;
    g2t_words_flat_i[ch*5 +: 5] = 5'((link_words == 0) ? CN_HEADER_WORDS + nwords : link_words);
    g2t_valid_i[ch] = 1'b1;
    @(posedge clk);
    while (!g2t_ready_o[ch]) @(posedge clk);
    #1;
    g2t_valid_i[ch] = 1'b0;
  endtask
  task automatic recv(input int ch);
    while (!t2g_valid_o[ch] || stall[ch]) tick();
    rx_m = ffw(t2g_frame_flat_o, ch, 0);
    rx_seq = ffw(t2g_frame_flat_o, ch, 2);
    rx_report_kind = t2g_evt_rpt_o;
    for (int i = 0; i < 13; i++) rx_w[i] = ffw(t2g_frame_flat_o, ch, 4 + i);
    tick();
    t2g_ready_i[ch] = 1'b1;
    @(posedge clk); #1;
    t2g_ready_i[ch] = 1'b0;
  endtask
  task automatic expect_ack(input word_t txn, input int unsigned ack_for, input word_t outcome,
                            input word_t reason, input string label);
    recv(0);
    check(rx_m == 64'(CN_MSG_ACK) && rx_w[0] == txn && rx_w[1] == 64'(ack_for) &&
          rx_w[3] == outcome && rx_w[4] == ((outcome == OUT_WAIT) ? reason + 64'd1 : 64'd0),
          $sformatf("%s: ACK(txn=%h for=%0d outcome=%0d reason=%0d) got m=%h w0=%h w1=%h w3=%h w4=%h",
                    label, txn, ack_for, outcome, reason, rx_m, rx_w[0], rx_w[1], rx_w[3], rx_w[4]));
  endtask
  task automatic expect_report(input logic [2:0] kind, input int slot, input word_t gen,
                               input word_t version, input word_t arena_v, input string label);
    recv(1);
    check(rx_m == 64'(CN_MSG_RESOURCE_UPDATE) && rx_w[0] == TILE && rx_w[1] == 64'(slot) &&
          rx_w[2] == gen && rx_w[3] == version && rx_w[4] == arena_v && rx_report_kind == kind,
          $sformatf("%s: RESOURCE_UPDATE(kind=%0d slot=%0d gen=%0d version=%0d arena=%0d) got m=%h w0=%h w1=%h w2=%h w3=%h w4=%h kind=%0d",
                    label, kind, slot, gen, version, arena_v, rx_m, rx_w[0], rx_w[1], rx_w[2],
                    rx_w[3], rx_w[4], rx_report_kind));
  endtask
  task automatic no_frame(input int ch, input int n, input string label);
    for (int i = 0; i < n; i++) begin
      tick();
      check(!t2g_valid_o[ch], $sformatf("%s: unexpected frame on link %0d (m=%h)", label, ch,
                                        ffw(t2g_frame_flat_o, ch, 0)));
    end
  endtask
  task automatic wait_valid(input int ch, input int n, input string label);
    for (int i = 0; i < n && !t2g_valid_o[ch]; i++) tick();
    check(t2g_valid_o[ch], $sformatf("%s: no frame on link %0d within %0d cycles", label, ch, n));
  endtask

  // ---- key and message builders ----
  task automatic set_key(input int n);
    k_launch = 64'h0001_0000 + 64'(n);
    k_root = k_launch;
    k_dispatch = 64'h0002_0000 + 64'(n);
    k_task = 64'h0003_0000 + 64'(n);
    k_handle = 64'h0004_0000 + 64'(n);
  endtask
  task automatic fill_key();
    pl[0] = k_launch; pl[1] = k_root; pl[2] = k_dispatch; pl[3] = k_task; pl[4] = k_handle;
  endtask
  function automatic owner_t owner_of(input int slot, input word_t gen);
    owner_t o;
    o.ctx = '{tile_id: TILE, ctx_slot: 64'(slot), ctx_generation: gen};
    o.task_key = '{launch_generation: k_launch, root_launch_generation: k_root,
                   dispatch_ordinal: k_dispatch, task_id: k_task, context_handle: k_handle};
    return o;
  endfunction
  task automatic plan(input word_t txn, input word_t pver);
    clear_pl(); fill_key(); pl[5] = txn; pl[6] = 64'd0; pl[7] = pver;
    send(0, 64'(CN_MSG_TASK_PLAN), CN_WORDS_TASK_PLAN, 0);
  endtask
  task automatic commit(input word_t txn, input int slot, input word_t gen, input word_t pver,
                        input word_t reserved, input word_t stripe, input int unsigned link_words);
    clear_pl(); fill_key(); pl[5] = txn; pl[6] = 64'(slot); pl[7] = gen; pl[8] = pver;
    pl[9] = reserved; pl[10] = stripe;
    send(0, 64'(CN_MSG_TASK_COMMIT), CN_WORDS_TASK_COMMIT, link_words);
  endtask
  task automatic send_final(input word_t txn, input int slot, input word_t gen, input int unsigned link_words);
    clear_pl(); fill_key(); pl[5] = txn; pl[6] = 64'(slot); pl[7] = gen;
    send(0, 64'(CN_MSG_TASK_COMMIT_FINAL), CN_WORDS_TASK_COMMIT_FINAL, link_words);
  endtask
  task automatic rollback(input word_t txn, input int slot, input word_t gen, input int unsigned link_words);
    clear_pl(); fill_key(); pl[5] = txn; pl[6] = 64'(slot); pl[7] = gen;
    send(0, 64'(CN_MSG_TICKET_ROLLBACK), CN_WORDS_TICKET_ROLLBACK, link_words);
  endtask
  task automatic cancel(input int slot, input word_t gen);
    clear_pl(); fill_key(); pl[5] = 64'(slot); pl[6] = gen;
    send(0, 64'(CN_MSG_CANCEL_TASK), CN_WORDS_CANCEL_TASK, 0);
  endtask
  task automatic retire(input int slot, input word_t gen, input word_t arena_v, input word_t tile);
    clear_pl(); fill_key(); pl[5] = tile; pl[6] = 64'(slot); pl[7] = gen; pl[8] = arena_v;
    send(0, 64'(CN_MSG_RETIRE), CN_WORDS_RETIRE, 0);
  endtask
  task automatic desc(input word_t txn, input int slot, input word_t gen, input int idx, input int dir,
                      input word_t bid, input word_t bgen, input word_t boff, input word_t bbytes,
                      input int rd, input int wr, input word_t foff, input word_t bytes,
                      input int unsigned link_words);
    clear_pl();
    pl[0] = txn; pl[1] = 64'(slot); pl[2] = gen; pl[3] = 64'(idx); pl[4] = 64'(dir);
    pl[5] = bid; pl[6] = bgen; pl[7] = boff; pl[8] = bbytes; pl[9] = 64'(rd); pl[10] = 64'(wr);
    pl[11] = foff; pl[12] = bytes;
    send(0, 64'(CN_MSG_TASK_BIND_DESC), CN_WORDS_TASK_BIND_DESC, link_words);
  endtask
  task automatic bind_launch(input word_t txn, input int slot, input word_t gen, input word_t pid,
                      input word_t pver, input word_t epoch, input word_t count, input word_t h3,
                      input int unsigned link_words, input bit zero_hash = 1'b0);
    clear_pl();
    pl[0] = pid; pl[1] = pver; pl[2] = HASH0; pl[3] = HASH1; pl[4] = HASH2; pl[5] = h3;
    if (zero_hash) for (int i = 2; i <= 5; i++) pl[i] = 64'd0;
    pl[6] = epoch; pl[7] = txn; pl[8] = 64'(slot); pl[9] = gen; pl[10] = count;
    send(0, 64'(CN_MSG_TASK_BIND), CN_WORDS_TASK_BIND, link_words);
  endtask
  task automatic run_begin(input word_t gen);
    clear_pl(); pl[0] = gen;
    send(0, 64'(CN_MSG_RUN_BEGIN), CN_WORDS_RUN_BEGIN, 0);
  endtask
  task automatic reset_req(input word_t phase, input word_t gen);
    clear_pl(); pl[0] = phase; pl[1] = gen;
    send(0, 64'(CN_MSG_RESET_PHASE_REQ), CN_WORDS_RESET_PHASE_REQ, 0);
  endtask
  task automatic expect_reset_ack(input word_t phase, input word_t gen, input word_t marked,
                                  input logic [5:0] mask, input string label);
    recv(0);
    check(rx_m == 64'(CN_MSG_RESET_PHASE_ACK) && rx_w[0] == phase && rx_w[1] == gen &&
          rx_w[2] == marked && rx_w[3] == 64'(mask),
          $sformatf("%s: RESET_PHASE_ACK got m=%h w0=%h w1=%h w2=%h w3=%h", label, rx_m, rx_w[0],
                    rx_w[1], rx_w[2], rx_w[3]));
  endtask
  task automatic expect_terminal(input bit completion, input int slot, input word_t gen,
                                 input word_t status, input word_t fault_ref, input string label);
    recv(0);
    check(rx_m == (completion ? 64'(CN_MSG_TASK_COMPLETION) : 64'(CN_MSG_RETIRE_READY)) &&
          rx_w[0] == k_launch && rx_w[1] == k_root && rx_w[2] == k_dispatch && rx_w[3] == k_task &&
          rx_w[4] == k_handle, $sformatf("%s: terminal task key got m=%h", label, rx_m));
    if (completion)
      check(rx_w[5] == status && rx_w[6] == fault_ref,
            $sformatf("%s: TASK_COMPLETION status=%h ref=%h", label, rx_w[5], rx_w[6]));
    else
      check(rx_w[5] == 64'(slot) && rx_w[6] == gen && rx_w[7] != 64'd0,
            $sformatf("%s: RETIRE_READY slot=%h gen=%h evidence=%h", label, rx_w[5], rx_w[6], rx_w[7]));
  endtask

  // ---- owner-side facts (explicit bench stimulus, never Core execution) ----
  task automatic drained(input int c, input word_t gen);
    backend_drained_i[c] = 1'b1;
    backend_drained_generation_i[c*64 +: 64] = gen;
    w6_idle_i[c] = 1'b1;
    region_ended_i[c] = 1'b1;
    w4_old_inflight_i[c] = 1'b0;
    launch_pending_i[c] = 1'b0;
  endtask
  task automatic undrained(input int c);
    backend_drained_i[c] = 1'b0;
    w6_idle_i[c] = 1'b0;
    region_ended_i[c] = 1'b0;
    w4_closed_i[c] = 1'b0;
  endtask
  task automatic stop(input int c, input bit reject);
    tick();
    task_ret_owner_i = ctx_owner_o[c];
    task_ret_valid_i = 1'b1;
    #1;
    check(task_ret_ready_o === 1'b1, "helper STOP consumed the cycle it is offered");
    check(task_ret_reject_o === reject, "helper STOP accept/reject classification");
    @(posedge clk); #1;
    task_ret_valid_i = 1'b0;
  endtask
  task automatic phase(input int c, input logic dir);
    tick();
    phase_req_owner_i[c] = ctx_owner_o[c];
    phase_req_direction_i[c] = dir;
    phase_req_valid_i[c] = 1'b1;
    #1;
    for (int i = 0; i < 20 && !phase_req_ready_o[c]; i++) tick();
    check(phase_req_ready_o[c], "phase request accepted");
    @(posedge clk); #1;
    phase_req_valid_i[c] = 1'b0;
  endtask
  task automatic expect_phase(input logic direction, input string label);
    recv(1);
    check(rx_m == 64'(CN_MSG_PHASE_SIGNAL) && rx_w[0] == k_launch && rx_w[1] == k_root &&
          rx_w[2] == k_dispatch && rx_w[3] == k_task && rx_w[4] == k_handle && rx_w[5] == 64'(direction),
          $sformatf("%s: PHASE_SIGNAL got m=%h w0=%h w1=%h", label, rx_m, rx_w[0], rx_w[1]));
  endtask

  // ---- real bank traffic through the Context port (engine-side bytes) ----
  task automatic bank_start(input int c, input logic write_access, input int physical, bytes);
    check(bytes > 0 && (physical % DBYTES) + bytes <= DBYTES, "single-word stimulus");
    tick();
    b_txn[c] = next_bank_txn; next_bank_txn++;
    b_write[c] = write_access; b_count[c] = SEG_AW'(1);
    b_bank[c][0] = BANK_AW'(physical / BANK_BYTES);
    b_addr[c][0] = (BYTE_AW-1)'(physical % BANK_BYTES); b_len[c][0] = BYTE_AW'(bytes);
    b_req[c] = 1; #1;
    while (!b_ready[c]) begin
      check(!b_reject[c], "legal Frame-derived bank request rejected");
      tick();
    end
    bank_generation[c] = b_offer_gen[c];
    @(posedge clk); #1; b_req[c] = 0;
  endtask
  task automatic bank_finish(input int c);
    while (!b_done[c]) tick();
    check(b_done_gen[c] == bank_generation[c], "bank completion incarnation");
    tick();
    b_fin[c] = 1; b_fin_txn[c] = b_txn[c]; b_fin_gen[c] = bank_generation[c];
    @(posedge clk); #1; b_fin[c] = 0;
    check(b_fin_ack[c] && !b_fin_reject[c], "bank holder released");
  endtask
  task automatic bank_write(input int c, input int physical, bytes, input logic [DBYTES*8-1:0] value);
    bank_start(c, 1, physical, bytes);
    tick(); b_wvalid[c] = 1; b_wdata[c] = value; #1;
    check(b_wready[c], "write holder ready");
    @(posedge clk); #1; b_wvalid[c] = 0;
    bank_finish(c);
  endtask
  task automatic bank_read(input int c, input int physical, input logic [DBYTES*8-1:0] value,
                           input logic [DBYTES-1:0] validity);
    while (!b_rvalid[c]) tick();
    check(b_rtxn[c] == b_txn[c] && b_rgen[c] == bank_generation[c], "read provenance");
    check(b_ben[c] == validity, "physical byte validity after the lifecycle operation");
    for (int k = 0; k < DBYTES; k++)
      if (validity[k]) check(b_rdata[c][k*8 +: 8] == value[k*8 +: 8], "retained byte content");
    tick(); b_rready[c] = 1;
    @(posedge clk); #1; b_rready[c] = 0;
    bank_finish(c);
  endtask

  // ---- admission shorthand ----
  // HOLD_READY on CTRL and the HOLD report on EVENT, with the expected version.
  task automatic expect_hold(input word_t txn, input int slot, input word_t gen, input string label);
    ver = ver + 64'd1;
    expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_HOLD_READY, 64'd0, {label, ": HOLD_READY"});
    expect_report(RPT_HOLD, slot, gen, ver, 64'd0, {label, ": HOLD report"});
    check(pool_version_o == ver, {label, ": pool version after HOLD"});
  endtask
  task automatic expect_release(input word_t txn, input int slot, input word_t gen, input string label);
    ver = ver + 64'd1;
    expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, {label, ": COMPENSATED"});
    expect_report(RPT_ROLLBACK, slot, gen, ver, 64'd0, {label, ": release report"});
    check(pool_version_o == ver && lstate(slot) == LCS_FREE && !place_valid_o[slot],
          {label, ": real release, slot free"});
  endtask
  task automatic expect_completion(input int c, input task_status_t status, input word_t fault_ref, input string label);
    ver = ver + 64'd1;
    expect_terminal(1'b1, c, slot_gen[c], 64'(status), fault_ref, {label, ": TASK_COMPLETION"});
    for (int i = 0; i < 12 && lstate(c) != LCS_FREE; i++) tick();
    check(lstate(c) == LCS_FREE && !place_valid_o[c] && !ctx_accepted_o[c],
          {label, ": ticket closed only now, slot free"});
    check(pool_version_o == ver, {label, ": RETIRE advanced the version without a report"});
    no_frame(1, 2, {label, ": no report for a RETIRE release"});
  endtask
  // DRAIN -> RETIRE_READY -> RETIRE -> real bank invalidation -> TASK_COMPLETION.
  task automatic finish_task(input int c, input task_status_t status, input word_t fault_ref, input string label);
    longint unsigned prior_acks, prior_retired;
    expect_terminal(1'b0, c, slot_gen[c], 64'd0, 64'd0, {label, ": RETIRE_READY"});
    prior_acks = inv_acks;
    prior_retired = retired_pulses;
    retire(c, slot_gen[c], slot_arena[c], TILE);
    for (int i = 0; i < 400 && inv_acks == prior_acks; i++) tick();
    check(inv_acks > prior_acks, {label, ": the matched RETIRE started real bank invalidations"});
    check(retired_pulses == prior_retired + 64'd1 && retired_slot == 64'(c) &&
          retired_gen == slot_gen[c] && retired_arena == slot_arena[c],
          {label, ": the matched RETIRE published exactly one retirement of this Task"});
    w4_closed_i[c] = 1'b1;
    expect_completion(c, status, fault_ref, label);
    undrained(c);
    set_key(slot_key[c]);
  endtask

  launch_desc_t d;
  int n_ok;
  word_t txn;
  longint unsigned before_acks;

  initial begin
    #100_000;
    $fatal(1, "C040A_ASSERT tb_ctrl_endpoint watchdog: no progress");
  end

  initial begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      inv_hold[c] = 1'b0; slot_gen[c] = 64'd0; slot_key[c] = 0; slot_arena[c] = 64'd0;
      bank_generation[c] = 64'd0;
    end
    for (int c = 0; c < CONTEXT_COUNT; c++) phase_req_owner_i[c] = '0;
    ver = 64'd0;
    arena = 64'd0;
    repeat (3) tick();
    rst_n = 1;
    repeat (2) tick();

    // =================================================================
    // 0. cold Tile: no ticket, version 0, no epoch yet
    // =================================================================
    check(ticket_live_o == '0 && pool_version_o == 64'd0 && issue_frozen_o && ctx_accepted_o == '0,
          "cold: no ticket, version 0, frozen before the first epoch");
    check(place_bank_base_o == '0 && place_valid_o == '0, "cold: no placement");
    txn = 1001; set_key(1);
    plan(txn, 64'd0); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_WAIT, WHY_CONTROL, "pre-epoch PLAN waits");
    check(ticket_live_o == '0, "a waited PLAN left no ticket");
    run_begin(64'd5);
    no_frame(0, 3, "RUN_BEGIN never replies");
    check(!issue_frozen_o && !reset_active_o, "epoch 5 admitted: issue open");
    run_begin(64'd5); no_frame(0, 2, "RUN_BEGIN replay is not re-admitted");
    run_begin(64'd4); no_frame(0, 2, "an older generation is never re-admitted");
    // stale-epoch phase request: consumed, nothing executed, no reply
    reset_req(64'(RP_FREEZE), 64'd4); no_frame(0, 3, "stale-epoch phase request: no reply");
    check(!issue_frozen_o, "stale-epoch phase request changed nothing");

    // =================================================================
    // 1. HOLD never executes; FINAL starts the Task only after its ACK fired
    // =================================================================
    program_ready_i = '1; fetch_gate_open_i = '1;
    txn = 1010; set_key(10); slot_key[0] = 10; slot_gen[0] = 64'd0;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    check(ticket_live_o == 16'd1 && pool_version_o == ver && place_valid_o == '0,
          "PLAN took no resource");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "ctx0 hold");
    check(lstate(0) == LCS_HELD && fstate(0) == FST_IDLE && !place_valid_o[0] &&
          !ctx_accepted_o[0] && !ctx_executable_o[0] && !ctx_final_committed_o[0] &&
          !launch_closed_o[0], "HOLD: reservation only, no executable Frame, no Task");
    for (int b = 0; b < BANKS; b++)
      check(int'(bank_base(0, b)) == START && 64'(bank_bytes(0, b)) == RESV / 64'(BANKS),
            "HOLD: uniform per-bank compiler layout placed by the real ledger");
    check(place_reserved_bytes_o[0*64 +: 64] == RESV && place_stripe_bytes_o[0*64 +: 64] == STRIPE,
          "HOLD: reservation and stripe exposed");
    // launch table: input at frame 0, output at frame 1024, 32 B each
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    desc(txn, 0, slot_gen[0], 1, 0, 64'd2, 64'd6, 64'd0, 64'd32, 0, 1, 64'd1024, 64'd32, 0);
    no_frame(0, 3, "records are never ACKed alone");
    check(launch_count_o[0*64 +: 64] == 64'd2 && !launch_closed_o[0], "two records stored, table open");
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd2, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
    check(launch_closed_o[0] && fstate(0) == FST_PREPARED && lstate(0) == LCS_HELD &&
          !place_valid_o[0] && !ctx_accepted_o[0] && !ctx_executable_o[0] && pool_version_o == ver,
          "BIND: real Frame prepared, still no authorization, no version change");
    d = desc_bits(0, 0);
    check(d.dir_in && d.readable && !d.writable && d.bytes == 64'd32 && d.frame_offset == 64'd0 &&
          d.binding_id == 64'd1 && d.binding_generation == 64'd5 && d.binding_offset == 64'd0 &&
          d.binding_bytes == 64'd32, "launch record 0 exposed to the Tile top");
    d = desc_bits(0, 1);
    check(!d.dir_in && d.writable && !d.readable && d.bytes == 64'd32 && d.frame_offset == 64'd1024 &&
          d.binding_id == 64'd2, "launch record 1 exposed to the Tile top");
    check(launch_program_flat_o[(0*BIND_ID_W + 0)*64 +: 64] == PROG_A &&
          launch_program_flat_o[(0*BIND_ID_W + 2)*64 +: 64] == HASH0 &&
          launch_program_flat_o[(0*BIND_ID_W + 5)*64 +: 64] == HASH3 &&
          launch_program_flat_o[(0*BIND_ID_W + 6)*64 +: 64] == PROG_A_EPOCH,
          "bound program identity exposed");
    no_frame(0, 12, "HOLD+BIND never start a Task");
    check(!ctx_accepted_o[0] && !ctx_executable_o[0], "READY facts present: still nothing executes");
    // identical BIND replay: re-ACK only
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd2, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind replay");
    // another program rebinds nothing
    bind_launch(txn, 0, slot_gen[0], PROG_B, PROG_A_VER, PROG_A_EPOCH, 64'd2, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "rebind another program");
    check(launch_program_flat_o[(0*BIND_ID_W + 0)*64 +: 64] == PROG_A && launch_closed_o[0],
          "the accepted binding stays in force");

    // FINAL: CTRL stalled -> the ledger commits, the report leaves, the Task does not start
    stall[0] = 1'b1;
    send_final(txn, 0, slot_gen[0], 0);
    wait_valid(0, 80, "FINAL ACCEPT ACK offered");
    check(t2g_ctrl_kind_o == K_FINAL_ACCEPT && !ctx_accepted_o[0] && !ctx_executable_o[0],
          "FINAL: not started while its ACCEPT ACK has not fired");
    arena = arena + 64'd1; slot_arena[0] = arena;
    ver = ver + 64'd1;
    check(place_valid_o[0] && place_arena_generation_o[0*64 +: 64] == arena &&
          place_ctx_generation_o[0*64 +: 64] == slot_gen[0] && pool_version_o == ver &&
          ctx_final_committed_o[0] && lstate(0) == LCS_BOUND && fstate(0) == FST_ACTIVE &&
          !ledger_busy_o, "FINAL: the real ledger committed (Arena, version, Frame ACTIVE)");
    expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report carries the real Arena");
    repeat (6) tick();
    check(!ctx_accepted_o[0], "FINAL: still not started while the ACK is stalled");
    stall[0] = 1'b0;
    expect_ack(txn, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL ACK");
    for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
    check(ctx_accepted_o[0] && ctx_executable_o[0] && ctx_owner_o[0] == owner_of(0, slot_gen[0]),
          "Task started only after the ACK fired; executable with the READY facts");
    check(final_accept_fires == 1, "exactly one FINAL ACCEPT fire so far");
    program_ready_i[0] = 1'b0;
    #1;
    check(!ctx_executable_o[0] && ctx_accepted_o[0], "accepted is not executable without READY");
    program_ready_i[0] = 1'b1; fetch_gate_open_i[0] = 1'b0;
    #1;
    check(!ctx_executable_o[0] && ctx_accepted_o[0], "accepted is not executable with the gate closed");
    fetch_gate_open_i[0] = 1'b1;
    #1;
    check(ctx_executable_o[0], "executable again with both facts");
    // replayed FINAL: re-ACK only, nothing happens twice
    send_final(txn, 0, slot_gen[0], 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL replay");
    repeat (6) tick();
    check(pool_version_o == ver && place_arena_generation_o[0*64 +: 64] == arena &&
          ctx_accepted_o[0] && final_accept_fires == 1 && !t2g_valid_o[1],
          "FINAL replay: no second COMMIT, no second report, no second start");
    // phase: one accepted request is one PHASE_SIGNAL carrying the Task key
    phase(0, PHASE_INPUT_RELEASED);
    expect_phase(PHASE_INPUT_RELEASED, "input_released");
    // engine bytes in the held Frame, to be invalidated by the real retirement
    bank_write(0, START, DBYTES, WORD_A);
    // DRAIN needs the helper STOP and every owner fact, none implied by another
    stop(0, 1'b0);
    no_frame(0, 10, "STOP alone, backend not drained: no RETIRE_READY");
    backend_drained_i[0] = 1'b1;
    backend_drained_generation_i[0*64 +: 64] = slot_gen[0];
    launch_pending_i[0] = 1'b1;
    no_frame(0, 10, "launch still outstanding: no RETIRE_READY");
    launch_pending_i[0] = 1'b0; w6_idle_i[0] = 1'b0;
    no_frame(0, 10, "W6 not idle: no RETIRE_READY");
    w6_idle_i[0] = 1'b1; w4_old_inflight_i[0] = 1'b1;
    no_frame(0, 10, "old in-flight work: no RETIRE_READY");
    w4_old_inflight_i[0] = 1'b0; region_ended_i[0] = 1'b1;
    // a duplicate STOP for a Task that already holds one is rejected
    stop(0, 1'b1);
    wait_valid(0, 20, "RETIRE_READY offered but not accepted");
    retire(0, slot_gen[0], arena, TILE);
    repeat (8) tick();
    check(ctx_accepted_o[0] && lstate(0) == LCS_BOUND && inv_acks == 0 && !inv_valid_o[0] &&
          retired_pulses == 0,
          "RETIRE before the external RETIRE_READY fire cannot reclaim anything");
    expect_terminal(1'b0, 0, slot_gen[0], 64'd0, 64'd0, "RETIRE_READY once every fact holds");
    // RETIRE authority: nothing but the exact identity and Arena reclaims
    retire(0, slot_gen[0], arena + 64'd1, TILE);
    no_frame(0, 6, "RETIRE with another Arena generation");
    check(inv_acks == 0, "a wrong Arena generation invalidated nothing");
    retire(0, slot_gen[0] + 64'd1, arena, TILE);
    no_frame(0, 6, "RETIRE with another Context generation");
    retire(0, slot_gen[0], arena, TILE + 64'd1);
    no_frame(0, 6, "RETIRE with another tile id");
    check(inv_acks == 0 && ctx_accepted_o[0], "nothing but the exact RETIRE touches the Task");
    check(retired_pulses == 0, "no stale or unmatched RETIRE published a retirement");
    // the bank is busy: the matched RETIRE waits for real invalidation handshakes
    inv_hold[0] = 1'b1;
    before_acks = inv_acks;
    retire(0, slot_gen[0], arena, TILE);
    for (int i = 0; i < 20 && !inv_valid_o[0]; i++) tick();
    check(inv_valid_o[0] && inv_acks == before_acks, "the Arena invalidation is offered to the bank");
    check(retired_pulses == 1 && retired_slot == 64'd0 && retired_gen == slot_gen[0] &&
          retired_arena == arena, "the matched RETIRE published exactly its Task's retirement");
    no_frame(0, 20, "delayed bank invalidation: no TASK_COMPLETION");
    check(inv_held_cycles > 8, "the bank really was unavailable");
    inv_hold[0] = 1'b0;
    w4_closed_i[0] = 1'b0;
    for (int i = 0; i < 400 && inv_acks < before_acks + 64'(BANKS); i++) tick();
    check(inv_acks >= before_acks + 64'(BANKS), "every reserved bank cleared its validity through the bank");
    no_frame(0, 20, "W4 not closed: no TASK_COMPLETION");
    w4_closed_i[0] = 1'b1;
    expect_completion(0, TS_DONE, 64'd0, "ctx0 done");
    bank_read_expect_start: begin
      bank_start(0, 0, START, DBYTES);
      bank_read(0, START, '0, '0);
    end
    undrained(0);

    // =================================================================
    // 2. stale tickets compensate; every field is judged at full width
    // =================================================================
    txn = 1011; set_key(11);
    plan(txn, ver - 64'd1); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan on a stale pool");
    commit(txn, 0, 64'd7, ver - 64'd1, RESV, STRIPE, 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_STALE, 64'd0, "stale pool version");
    expect_report(RPT_STALE, 0, 64'd7, ver, arena, "stale report: live version, the slot's last Arena");
    check(pool_version_o == ver && !place_valid_o[0], "stale version: no reservation, no change");
    commit(txn, 0, 64'd7, ver - 64'd1, RESV, STRIPE, 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_STALE, 64'd0, "stale replay cannot allocate");
    no_frame(1, 3, "stale replay reports nothing new");
    rollback(txn, 0, 64'd7, 0); expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "stale plan compensated");
    check(ticket_live_o == '0, "compensated stale ticket is gone");

    txn = 1012; set_key(12);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, 64'd0, ver, RESV, STRIPE, 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_STALE, 64'd0, "Context generation reuse refused by the ledger");
    no_frame(1, 3, "generation stale: no report");
    rollback(txn, 0, 64'd0, 0); expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "generation-stale ticket compensated");
    // full-width rejection before narrowing
    commit_full: begin
      word_t bad_slot;
      bad_slot = 64'(CONTEXT_COUNT);
      txn = 1013; set_key(13);
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(txn, int'(bad_slot), 64'd9, ver, RESV, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "ctx_slot == CONTEXT_COUNT");
      commit(txn, int'(64'd65), 64'd9, ver, RESV, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "ctx_slot 65 does not alias slot 1");
      commit(txn, 0, 64'h1_0000_0000, ver, RESV, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "ctx_generation above 32 bits");
      commit(txn, 0, 64'd9, ver, RESV, STRIPE, CN_HEADER_WORDS + 9);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "v5-length COMMIT is not a hold");
      commit(txn, 0, 64'd9, ver, 64'd2032, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "reservation not divisible into banks");
      commit(txn, 0, 64'd9, ver, RESV, 64'd0, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "zero stripe");
      commit(txn, 0, 64'd9, ver, RESV, 64'd100, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_FAULT, 64'd0, "per-bank record not a stripe multiple");
      check(pool_version_o == ver && ticket_live_o == 16'd1 && lstate(0) == LCS_FREE,
            "rejected holds took nothing");
      rollback(txn, 0, 64'd9, 0);
      expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "rejected holds compensated");
    end
    // a hold that is rolled back really releases; an old rollback releases nothing newer
    txn = 1014; set_key(14);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, 64'd1, ver, RESV, STRIPE, 0);
    slot_gen[0] = 64'd1;
    expect_hold(txn, 0, 64'd1, "second hold");
    rollback(txn, 0, 64'd0, 0);
    expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0, "old rollback does not release the newer hold");
    check(lstate(0) == LCS_HELD && pool_version_o == ver, "the hold is intact");
    rollback(txn, 0, 64'd1, 0);
    expect_release(txn, 0, 64'd1, "real release");
    rollback(txn, 0, 64'd1, 0);
    expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_STALE, 64'd0, "rollback of a closed ticket is stale");
    // TICKET_ROLLBACK after FINAL releases nothing (checked on the next task below)

    // =================================================================
    // 3. launch binding: mismatch, zero descriptors, bind fault before FINAL
    // =================================================================
    txn = 1020; set_key(20);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, 64'd2, ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, 64'd2, "hold for a mismatching bind");
    desc(txn, 0, 64'd2, 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    bind_launch(txn, 0, 64'd2, PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd2, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "desc_count above the stored records");
    bind_launch(txn, 0, 64'd2, PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "desc_count below the stored records");
    bind_launch(txn, 0, 64'd2, 64'd0, PROG_A_VER, PROG_A_EPOCH, 64'd1, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "zero program id");
    bind_launch(txn, 0, 64'd2, PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd1, 64'd0, 0, 1'b1);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "all-zero package hash");
    bind_launch(txn, 0, 64'd2, PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd1, HASH3, CN_HEADER_WORDS + 8);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "short BIND frame");
    check(lstate(0) == LCS_HELD && !launch_closed_o[0], "refused binds changed nothing: still HELD");
    // a wrong-owner record names no ticket: it never latches an error on this hold
    desc(txn + 64'd1, 0, 64'd2, 0, 1, 64'd9, 64'd9, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    desc(txn, 0, 64'd2, 1, 1, 64'd7, 64'd9, 64'd0, 64'd32, 1, 0, 64'd64, 64'd32, CN_HEADER_WORDS + 2);
    check(launch_count_o[0*64 +: 64] == 64'd1, "wrong-owner and short records stored nothing");
    bind_launch(txn, 0, 64'd2, PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd1, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "the real bind after foreign records");
    send_final(txn + 64'd1, 0, 64'd2, 0);
    expect_ack(txn + 64'd1, CN_MSG_TASK_COMMIT_FINAL, OUT_STALE, 64'd0, "FINAL with another transaction is stale");
    rollback(txn, 0, 64'd2, 0);
    expect_release(txn, 0, 64'd2, "bound hold released before FINAL");
    check(inv_acks == before_acks + 64'(BANKS), "a pre-FINAL release invalidates nothing: nothing was executed");

    // zero descriptors still bind
    txn = 1021; set_key(21); slot_key[0] = 21; slot_gen[0] = 64'd3;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "hold without descriptors");
    send_final(txn, 0, slot_gen[0], 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0, "FINAL without any BIND fails closed");
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "zero descriptors bind");
    check(launch_closed_o[0] && launch_count_o[0*64 +: 64] == 64'd0, "closed empty launch table");
    send_final(txn, 0, slot_gen[0], 0);
    arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
    expect_ack(txn, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL after the empty bind");
    expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
    for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
    check(ctx_accepted_o[0], "empty-binding Task started");
    // the helper STOP for a foreign owner is rejected, nothing accepted
    task_ret_owner_i = '{ctx: '{tile_id: TILE, ctx_slot: 64'd0, ctx_generation: slot_gen[0] + 64'd1},
                         task_key: ctx_owner_o[0].task_key};
    task_ret_valid_i = 1'b1;
    #1; check(task_ret_ready_o && task_ret_reject_o, "STOP with a stale Context generation is rejected");
    tick(); task_ret_valid_i = 1'b0;
    no_frame(0, 6, "a rejected STOP drained nothing");
    rollback(txn, 0, slot_gen[0], 0);
    expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_FAULT, 64'd0, "rollback after FINAL releases nothing");
    check(ctx_accepted_o[0] && pool_version_o == ver, "the Task is untouched by the rollback");
    drained(0, slot_gen[0]);
    stop(0, 1'b0);
    finish_task(0, TS_DONE, 64'd0, "empty-binding task done");

    // a malformed record latches: BIND and FINAL can only fault, still pre-FINAL
    txn = 1022; set_key(22); slot_key[0] = 22; slot_gen[0] = 64'd4;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "hold for a bind fault");
    // Frame extent escapes the reservation: 2040 + 32 > 2048
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd2040, 64'd32, 0);
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "bind after an escaped Frame extent");
    send_final(txn, 0, slot_gen[0], 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0, "FINAL fails closed on the latched bind error");
    rollback(txn, 0, slot_gen[0], 0);
    expect_release(txn, 0, slot_gen[0], "bind fault compensated before FINAL");
    check(!ctx_accepted_o[0] && !ctx_final_committed_o[0], "the bind fault never started anything");

    txn = 1023; set_key(23); slot_key[0] = 23; slot_gen[0] = 64'd5;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "hold for permission / extent faults");
    // dir_in reads the external binding: readable must be set
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 0, 1, 64'd0, 64'd32, 0);
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "bind after a permission fault");
    rollback(txn, 0, slot_gen[0], 0);
    expect_release(txn, 0, slot_gen[0], "permission fault compensated");
    slot_gen[0] = 64'd6;
    txn = 1024; set_key(24);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "hold for an L2 extent fault");
    // external extent escapes its own binding: offset 16 + 32 > 32
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd16, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    // a non-boolean permission word and a zero length are not records either
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 2, 0, 64'd0, 64'd32, 0);
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd0, 0);
    check(launch_count_o[0*64 +: 64] == 64'd0, "no malformed record was stored");
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_FAULT, 64'd0, "bind after extent / boolean / length faults");
    rollback(txn, 0, slot_gen[0], 0);
    expect_release(txn, 0, slot_gen[0], "extent faults compensated");

    // =================================================================
    // 4. two Contexts never oversell (C2); a held slot is not promised twice
    // =================================================================
    slot_gen[0] = 64'd10;
    if (CONTEXT_COUNT > 1) slot_gen[CONTEXT_COUNT-1] = 64'd0;
    txn = 1030; set_key(30);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, FULL_HOLD, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "ctx0 holds the whole user SPM");
    n_ok = 0;
    for (int b = 0; b < BANKS; b++)
      if (64'(bank_bytes(0, b)) == FULL_HOLD / 64'(BANKS)) n_ok++;
    check(n_ok == BANKS, "the full capacity is really reserved per bank");
    txn = 1031; set_key(31);
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, 64'd0, ver, RESV, STRIPE, 0);
    expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_WAIT, WHY_SLOT, "the held slot is not promised twice");
    no_frame(1, 3, "WAIT_SLOT reports nothing");
    rollback(txn, 0, 64'd0, 0);
    expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "WAIT_SLOT ticket compensated");
    if (CONTEXT_COUNT > 1) begin
      slot_key[CONTEXT_COUNT-1] = 32; slot_gen[CONTEXT_COUNT-1] = 64'd0;
      txn = 1032; set_key(32);
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(txn, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], ver, RESV, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_WAIT, WHY_CAPACITY, "no capacity left for a second Context");
      check(lstate(CONTEXT_COUNT-1) == LCS_FREE && pool_version_o == ver,
            "WAIT_CAPACITY reserved nothing");
      rollback(txn, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], 0);
      expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "capacity wait compensated");
      no_frame(1, 3, "a never-held ticket releases nothing");
      txn = 1030; set_key(30);
      rollback(txn, 0, slot_gen[0], 0);
      expect_release(txn, 0, slot_gen[0], "ctx0 releases the whole SPM");
      // two Contexts share the SPM without overselling
      txn = 1034; set_key(34); slot_key[0] = 34;
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      slot_gen[0] = 64'd11;
      commit(txn, 0, slot_gen[0], ver, BIG_HOLD, STRIPE, 0);
      expect_hold(txn, 0, slot_gen[0], "ctx0 holds all but one reservation");
      txn = 1035; set_key(35);
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(txn, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], ver, RESV, STRIPE, 0);
      expect_hold(txn, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], "ctx1 holds the last reservation");
      for (int b = 0; b < BANKS; b++)
        check(64'(bank_bytes(0, b)) == BIG_HOLD / 64'(BANKS) &&
              64'(bank_bytes(CONTEXT_COUNT-1, b)) == RESV / 64'(BANKS),
              "both reservations live on every bank");
      check(place_arena_generation_o == '0, "holds never invent an Arena generation");
      txn = 1036; set_key(36);
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(txn, 0, 64'd0, ver, RESV, STRIPE, 0);
      expect_ack(txn, CN_MSG_TASK_COMMIT, OUT_WAIT, WHY_SLOT, "ctx0 slot busy for a third ticket");
      rollback(txn, 0, 64'd0, 0);
      expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "third ticket compensated");
      set_key(34); rollback(1034, 0, slot_gen[0], 0);
      expect_release(1034, 0, slot_gen[0], "ctx0 releases");
      set_key(35); rollback(1035, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], 0);
      expect_release(1035, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], "ctx1 releases");
    end else begin
      txn = 1030; set_key(30);
      rollback(txn, 0, slot_gen[0], 0);
      expect_release(txn, 0, slot_gen[0], "ctx0 releases the whole SPM");
    end
    check(ticket_live_o == '0, "all holds released");

    // =================================================================
    // 5. CTRL/EVENT backpressure: stable frames, gapless sequences, the
    //    owners keep working; G2T backpressure when the FIFOs fill
    // =================================================================
    stall[0] = 1'b1; stall[1] = 1'b1;
    slot_gen[0] = 64'd20;
    txn = 1040; set_key(40);
    plan(txn, ver);
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    // the hold completes while both links are stalled: the reply is parked, not lost
    for (int i = 0; i < 80 && lstate(0) != LCS_HELD; i++) tick();
    check(lstate(0) == LCS_HELD, "HOLD completes under link stall");
    for (int i = 0; i < 4 && ledger_busy_o; i++) tick();
    check(!ledger_busy_o, "the ledger is never held behind link backpressure");
    repeat (20) tick();
    check(t2g_valid_o[0] && t2g_valid_o[1], "HOLD_READY and its report are offered under stall");
    rollback(txn, 0, slot_gen[0], 0);
    for (int i = 0; i < 80 && lstate(0) != LCS_FREE; i++) tick();
    check(lstate(0) == LCS_FREE, "the release completes under link stall");
    // The sender must be concurrent with the receiver: a blocked send cannot
    // itself release the output link it is waiting for.
    backpressure: begin
      int plans_sent;
      plans_sent = 0;
      fork
        begin
          for (int i = 0; i < 2 * TICKETS; i++) begin
            set_key(1000 + i);
            plan(64'h2000 + 64'(i), ver);
            plans_sent++;
          end
        end
        begin
          repeat (100) tick();
          check(plans_sent < 2 * TICKETS && t2g_valid_o[0] && !g2t_ready_o[0],
                "CTRL FIFO full: producer blocked by G2T backpressure");
          repeat (4) tick();
          check(ffw(t2g_frame_flat_o, 0, 0) == 64'(CN_MSG_ACK), "stalled head retained");
          stall[1] = 1'b0;
          expect_report(RPT_HOLD, 0, slot_gen[0], ver + 64'd1, 64'd0, "held report");
          expect_report(RPT_ROLLBACK, 0, slot_gen[0], ver + 64'd2, 64'd0, "released report");
          ver = ver + 64'd2;
          check(pool_version_o == ver, "version after hold + release under stall");
          stall[0] = 1'b0;
          expect_ack(1040, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "initial PLAN after stall");
          expect_ack(1040, CN_MSG_TASK_COMMIT, OUT_HOLD_READY, 64'd0, "HOLD_READY after stall");
          expect_ack(1040, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "release after stall");
          for (int i = 0; i < 2 * TICKETS; i++)
            expect_ack(64'h2000 + 64'(i), CN_MSG_TASK_PLAN,
                       (i < TICKETS) ? OUT_ACCEPTED : OUT_WAIT,
                       (i < TICKETS) ? 64'd0 : WHY_CONTROL, "PLAN replies in order");
        end
      join
    end
    no_frame(0, 2, "no frame was duplicated");
    for (int i = 0; i < TICKETS; i++) begin
      txn = 64'h2000 + 64'(i); set_key(1000 + i);
      rollback(txn, 0, 64'd0, 0);
      expect_ack(txn, CN_MSG_TICKET_ROLLBACK, OUT_COMPENSATED, 64'd0, "table-full tickets closed");
    end
    check(ticket_live_o == '0, "ticket table empty again");
    set_key(40);

    // =================================================================
    // 6. cancel, external fault abort, the shared abort writer
    // =================================================================
    admit_two: begin
      word_t t0;
      slot_key[0] = 50; slot_gen[0] = 64'd30;
      set_key(50); t0 = 1050;
      plan(t0, ver); expect_ack(t0, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(t0, 0, slot_gen[0], ver, RESV, STRIPE, 0);
      expect_hold(t0, 0, slot_gen[0], "hold");
      // a pre-FINAL cancel finds no live Task: nothing is promoted
      cancel(0, slot_gen[0]);
      no_frame(0, 4, "pre-FINAL cancel: no terminal, no promotion");
      bind_launch(t0, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
      expect_ack(t0, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
      send_final(t0, 0, slot_gen[0], 0);
      arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL");
      expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
      for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
      check(ctx_accepted_o[0] && ctx_executable_o[0], "task running before the cancel");
      cancel(0, slot_gen[0]);
      for (int i = 0; i < 4 && !ctx_cancelled_o[0]; i++) tick();
      check(ctx_cancelled_o[0] && !ctx_executable_o[0], "CANCEL_TASK stops new issue");
      // a STOP offered right behind the cancel: consumed, rejected, nothing double-owned
      stop(0, 1'b1);
      drained(0, slot_gen[0]);
      finish_task(0, TS_RESET, 64'd0, "cancelled task ends RESET");
      // a foreign abort (no started Task has this owner) is consumed as a no-effect event
      fault_abort_owner_i = ctx_owner_o[0];
      fault_abort_valid_i = 1'b1;
      #1; check(fault_abort_ready_o, "abort input ready when idle");
      @(posedge clk); #1; fault_abort_valid_i = 1'b0;
      check(ticket_live_o == '0, "a foreign abort changed nothing");
    end

    // =================================================================
    // 7. reset segment with live Tasks and an EVENT byte still owed
    // =================================================================
    reset_segment: begin
      word_t t0, t1;
      int unsigned last;
      slot_key[0] = 60; slot_gen[0] = 64'd40;
      set_key(60); t0 = 1060;
      plan(t0, ver); expect_ack(t0, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(t0, 0, slot_gen[0], ver, RESV, STRIPE, 0);
      expect_hold(t0, 0, slot_gen[0], "hold");
      bind_launch(t0, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
      expect_ack(t0, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
      send_final(t0, 0, slot_gen[0], 0);
      arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL");
      expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
      if (CONTEXT_COUNT > 1) begin
        slot_key[CONTEXT_COUNT-1] = 61; slot_gen[CONTEXT_COUNT-1] = 64'd2;
        set_key(61); t1 = 1061;
        plan(t1, ver); expect_ack(t1, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
        commit(t1, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], ver, RESV, STRIPE, 0);
        expect_hold(t1, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], "hold");
        bind_launch(t1, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
        expect_ack(t1, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
        send_final(t1, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], 0);
        arena = arena + 64'd1; slot_arena[CONTEXT_COUNT-1] = arena; ver = ver + 64'd1;
        expect_report(RPT_FINAL, CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1], ver, arena, "FINAL report");
      end
      for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
      check(ctx_accepted_o[0], "Context 0 live before reset");
      if (CONTEXT_COUNT > 1)
        check(!ctx_accepted_o[CONTEXT_COUNT-1], "late FINAL ACK still owns Context 1 admission");
      set_key(60);
      // a phase byte stays on the stalled EVENT link: DRAIN must wait for it
      stall[1] = 1'b1;
      phase(0, PHASE_OUTPUT_READY);
      for (int i = 0; i < 6 && !t2g_valid_o[1]; i++) tick();
      check(t2g_valid_o[1] && ffw(t2g_frame_flat_o, 1, 0) == 64'(CN_MSG_PHASE_SIGNAL),
            "PHASE_SIGNAL offered, not yet accepted");
      // FREEZE: admission waits, tickets are never dropped
      reset_req(64'(RP_FREEZE), 64'd5);
      if (CONTEXT_COUNT > 1) begin
        for (int i = 0; i < 40 && !issue_frozen_o; i++) tick();
        check(issue_frozen_o && !ctx_accepted_o[CONTEXT_COUNT-1], "FREEZE precedes the late ACK");
        phase_req_owner_i[0] = ctx_owner_o[0];
        phase_req_valid_i[0] = 1'b1;
        expect_ack(t1, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "late FINAL ACK under FREEZE");
        for (int i = 0; i < 10 && !ctx_accepted_o[CONTEXT_COUNT-1]; i++) tick();
        check(ctx_accepted_o[CONTEXT_COUNT-1] && !ctx_executable_o[CONTEXT_COUNT-1],
              "committed work registers for cancellation without executing under FREEZE");
        check(!phase_req_ready_o[0], "late START opens no new phase ingress");
        phase_req_valid_i[0] = 1'b0;
      end
      expect_reset_ack(64'(RP_FREEZE), 64'd5, 64'd0, 6'h00, "FREEZE ack");
      check(issue_frozen_o && reset_active_o && reset_failure_o && reset_ref_o == reset_fault_ref_i,
            "freeze latched with the retained fault reference");
      txn = 1062; set_key(62);
      plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_WAIT, WHY_CONTROL, "PLAN waits under freeze");
      check(ticket_live_o != '0 && ctx_accepted_o[0], "freeze dropped no ticket");
      // CANCEL_UNISSUED: one real ingress-clear handshake, then the sweep
      reset_req(64'(RP_CANCEL), 64'd5);
      for (int i = 0; i < 6 && !clear_ingress_valid_o; i++) tick();
      check(clear_ingress_valid_o && !t2g_valid_o[0], "ingress clear requested, no ACK yet");
      repeat (4) tick();
      check(clear_ingress_valid_o && !t2g_valid_o[0], "ingress clear waits for the real owner");
      clear_ingress_ready_i = 1'b1;
      for (int i = 0; i < 6 && !ctx_cancelled_o[0]; i++) tick();
      check(ctx_cancelled_o[0] && !ctx_executable_o[0], "the sweep aborted the live Task");
      expect_reset_ack(64'(RP_CANCEL), 64'd5, 64'd0, 6'h00, "CANCEL_UNISSUED ack");
      clear_ingress_ready_i = 1'b0;
      for (int c = 0; c < CONTEXT_COUNT; c++)
        for (int i = 0; i < 6 && !ctx_cancelled_o[c]; i++) tick();
      check(&ctx_cancelled_o, "every live Task carries the reset failure");
      // DRAIN: the owed EVENT byte holds it; POST_EVENT owed holds it too
      post_event_clear_i = 1'b0;
      reset_req(64'(RP_DRAIN), 64'd5);
      no_frame(0, 6, "DRAIN waits: phase byte and POST_EVENT still owed");
      post_event_clear_i = 1'b1;
      no_frame(0, 6, "DRAIN waits for the phase byte on the link");
      set_key(60);
      stall[1] = 1'b0;
      expect_phase(PHASE_OUTPUT_READY, "output_ready after the stall");
      expect_reset_ack(64'(RP_DRAIN), 64'd5, 64'd0, 6'h3f, "DRAIN ack with full evidence");
      // Future stages refuse; acknowledged stages replay their saved ACK.
      reset_req(64'(RP_RESUME), 64'd5);
      no_frame(0, 3, "future phase: no reply");
      reset_req(64'(RP_FREEZE), 64'd5);
      expect_reset_ack(64'(RP_FREEZE), 64'd5, 64'd0, 6'h00, "cached FREEZE receipt replay");
      // MARK carries the committed count
      reset_req(64'(RP_MARK), 64'd5);
      expect_reset_ack(64'(RP_MARK), 64'd5, 64'd3, 6'h00, "MARK ack");
      // INVALIDATE waits for references and the abandon owner
      reset_req(64'(RP_INVALIDATE), 64'd5);
      no_frame(0, 4, "INVALIDATE waits for zero references");
      refs_zero_i = 1'b1;
      no_frame(0, 4, "INVALIDATE waits for the abandon owner");
      abandon_ready_i = 1'b1; invalidate_ready_i = 1'b1;
      #1;
      check(abandon_events_o, "authorized abandon is offered at the accepting edge");
      expect_reset_ack(64'(RP_INVALIDATE), 64'd5, 64'd0, 6'h00, "INVALIDATE ack");
      check(abandon_fires == 1, "the abandon owner consumed exactly one handshake");
      // REBUILD waits for the credit owner
      reset_req(64'(RP_REBUILD), 64'd5);
      no_frame(0, 4, "REBUILD waits for the credit owner");
      rebuild_ready_i = 1'b1;
      expect_reset_ack(64'(RP_REBUILD), 64'd5, 64'd0, 6'h00, "REBUILD ack");
      // RESUME: freeze released at the ACK
      reset_req(64'(RP_RESUME), 64'd5);
      expect_reset_ack(64'(RP_RESUME), 64'd5, 64'd0, 6'h00, "RESUME ack");
      check(!issue_frozen_o && !reset_active_o && reset_done_o && !reset_failure_o,
            "resume: issue open, reset done");
      // the swept Tasks close as RESET terminals through the full chain
      drained(0, slot_gen[0]);
      set_key(60);
      finish_task(0, TS_RESET, reset_fault_ref_i, "swept ctx0");
      if (CONTEXT_COUNT > 1) begin
        set_key(61);
        drained(CONTEXT_COUNT-1, slot_gen[CONTEXT_COUNT-1]);
        finish_task(CONTEXT_COUNT-1, TS_RESET, reset_fault_ref_i, "swept ctx1");
      end
      // a new epoch needs every ticket closed and no EVENT byte owed
      run_begin(64'd6);
      no_frame(0, 2, "RUN_BEGIN never replies");
      check(!issue_frozen_o, "epoch 6 admitted after the reset");
    end

    // =================================================================
    // 8. external fault abort through the shared writer: ERROR terminal
    // =================================================================
    fault_abort: begin
      word_t t0;
      slot_key[0] = 70; slot_gen[0] = 64'd50;
      set_key(70); t0 = 1070;
      plan(t0, ver); expect_ack(t0, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(t0, 0, slot_gen[0], ver, RESV, STRIPE, 0);
      expect_hold(t0, 0, slot_gen[0], "hold");
      bind_launch(t0, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
      expect_ack(t0, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
      send_final(t0, 0, slot_gen[0], 0);
      arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL");
      expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
      for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
      check(ctx_accepted_o[0], "task running before the fault");
      // the reset endpoint's cancel owns the abort writer this cycle: the
      // external fault is held one turn, then delivered
      cancel(0, slot_gen[0]);
      tick();
      fault_abort_owner_i = ctx_owner_o[0];
      fault_abort_status_i = TS_ERROR;
      fault_abort_ref_i = 64'hDEAD_0000_0000_BEEF;
      fault_abort_valid_i = 1'b1;
      #1; check(fault_abort_ready_o, "external fault accepted behind the cancel");
      @(posedge clk); #1; fault_abort_valid_i = 1'b0;
      for (int i = 0; i < 4 && !ctx_cancelled_o[0]; i++) tick();
      check(ctx_cancelled_o[0], "the cancel latched first (first failure wins)");
      drained(0, slot_gen[0]);
      finish_task(0, TS_RESET, 64'd0, "first failure wins over the later fault");
      // a clean external fault on a fresh Task ends ERROR with its reference
      slot_key[0] = 71; slot_gen[0] = 64'd51;
      set_key(71); t0 = 1071;
      plan(t0, ver); expect_ack(t0, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(t0, 0, slot_gen[0], ver, RESV, STRIPE, 0);
      expect_hold(t0, 0, slot_gen[0], "hold");
      bind_launch(t0, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd0, HASH3, 0);
      expect_ack(t0, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind");
      send_final(t0, 0, slot_gen[0], 0);
      arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "FINAL");
      expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
      for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
      fault_abort_owner_i = ctx_owner_o[0];
      fault_abort_status_i = TS_ERROR;
      fault_abort_ref_i = 64'h0000_0000_0000_1234;
      fault_abort_valid_i = 1'b1;
      #1; check(fault_abort_ready_o, "external fault accepted");
      @(posedge clk); #1; fault_abort_valid_i = 1'b0;
      for (int i = 0; i < 4 && !ctx_cancelled_o[0]; i++) tick();
      check(ctx_cancelled_o[0] && !ctx_executable_o[0], "the fault stopped the Task");
      drained(0, slot_gen[0]);
      finish_task(0, TS_ERROR, 64'h1234, "faulted task ends ERROR with its reference");
    end

    // =================================================================
    // 9. frames the endpoint does not own are passed through, not decoded
    // =================================================================
    passthrough: begin
      logic [FRAME_W-1:0] f;
      logic prior_drop;
      prior_drop = silent_drop_o;
      clear_pl(); pl[0] = 64'd1; pl[1] = 64'd0; pl[2] = 64'd9;   // GATE_NOTIFY l1 open
      f = '0;
      f = sw(f, 0, 64'(CN_MSG_GATE_NOTIFY)); f = sw(f, 1, 64'(CN_WORDS_GATE_NOTIFY));
      f = sw(f, 2, 64'(g2t_seq)); g2t_seq++;
      f = sw(f, 4, pl[0]); f = sw(f, 5, pl[1]); f = sw(f, 6, pl[2]);
      tick();
      g2t_frame_flat_i[0*FRAME_W +: FRAME_W] = f;
      g2t_words_flat_i[0*5 +: 5] = 5'(CN_HEADER_WORDS + CN_WORDS_GATE_NOTIFY);
      g2t_valid_i[0] = 1'b1;
      @(posedge clk); #1; g2t_valid_i[0] = 1'b0;
      #1;
      check(fwd_valid_o[0] && fwd_frame_flat_o[0*FRAME_W +: FRAME_W] == f &&
            fwd_words_flat_o[0*5 +: 5] == 5'(CN_HEADER_WORDS + CN_WORDS_GATE_NOTIFY) && !g2t_ready_o[0],
            "GATE_NOTIFY is handed to the Tile top and holds the link until taken");
      repeat (3) tick();
      check(fwd_valid_o[0] && !g2t_ready_o[0], "the passthrough keeps backpressure");
      no_frame(0, 1, "an unowned CTRL frame is never answered");
      fwd_ready_i[0] = 1'b1;
      @(posedge clk); #1;
      fwd_ready_i[0] = 1'b0;
      check(!fwd_valid_o[0] && g2t_ready_o[0], "passthrough consumed: the link is free again");
      // EVENT G2T carries only unowned frames (EVENT_NOTIFY)
      clear_pl(); pl[0] = TILE; pl[1] = 64'd0; pl[2] = 64'd3;
      f = '0;
      f = sw(f, 0, 64'(CN_MSG_EVENT_NOTIFY)); f = sw(f, 1, 64'(CN_WORDS_EVENT_NOTIFY));
      f = sw(f, 2, 64'(g2t_seq)); g2t_seq++;
      f = sw(f, 4, pl[0]); f = sw(f, 5, pl[1]); f = sw(f, 6, pl[2]);
      tick();
      g2t_frame_flat_i[1*FRAME_W +: FRAME_W] = f;
      g2t_words_flat_i[1*5 +: 5] = 5'(CN_HEADER_WORDS + CN_WORDS_EVENT_NOTIFY);
      g2t_valid_i[1] = 1'b1;
      @(posedge clk); #1; g2t_valid_i[1] = 1'b0;
      #1;
      check(fwd_valid_o[1] && fwd_frame_flat_o[1*FRAME_W +: FRAME_W] == f, "EVENT_NOTIFY passed through");
      fwd_ready_i[1] = 1'b1;
      @(posedge clk); #1;
      check(!fwd_valid_o[1], "EVENT passthrough consumed");
      fwd_ready_i[1] = 1'b0;
      check(silent_drop_o == prior_drop && !proto_error_o, "passthrough adds no protocol error");
    end

    // =================================================================
    // 10. malformed owned frames: named or dropped, never a smaller message
    // =================================================================
    malformed: begin
      word_t t0;
      slot_key[0] = 80; slot_gen[0] = 64'd60;
      set_key(80); t0 = 1080;
      plan(t0, ver); expect_ack(t0, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
      commit(t0, 0, slot_gen[0], ver, RESV, STRIPE, 0);
      expect_hold(t0, 0, slot_gen[0], "hold");
      // a record whose owner tuple was not on the link names no ticket
      desc(t0, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, CN_HEADER_WORDS + 2);
      no_frame(0, 3, "unnamed short record has no fabricated acknowledgement");
      check(silent_drop_o && launch_count_o[0*64 +: 64] == 64'd0 && lstate(0) == LCS_HELD,
            "short record dropped: no ticket selected, no error latched");
      desc(t0, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
      bind_launch(t0, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd1, HASH3, 0);
      expect_ack(t0, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "bind after the dropped record");
      send_final(t0, 0, slot_gen[0], CN_HEADER_WORDS + 6);
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_FAULT, 64'd0, "short FINAL faults, authorizes nothing");
      check(!ctx_final_committed_o[0] && !place_valid_o[0], "the short FINAL committed nothing");
      send_final(t0, 0, slot_gen[0], 0);
      arena = arena + 64'd1; slot_arena[0] = arena; ver = ver + 64'd1;
      expect_ack(t0, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED, 64'd0, "the real FINAL");
      expect_report(RPT_FINAL, 0, slot_gen[0], ver, arena, "FINAL report");
      for (int i = 0; i < 10 && !ctx_accepted_o[0]; i++) tick();
      drained(0, slot_gen[0]);
      stop(0, 1'b0);
      finish_task(0, TS_DONE, 64'd0, "task after the malformed frames");
    end

    // C049: 3 -> 2 same-slot reuse. The exported launch table is exactly the
    // current Task's dense record set; a previous Task's third record is
    // never re-exported to the launch capture, binding install or event
    // allocation.
    txn = 1025; set_key(25); slot_key[0] = 25; slot_gen[0] = slot_gen[0] + 64'd1;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, 64'd3072, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "3-record hold");
    // slot_frame: every arena offset is a multiple of stripe*BANKS (1024)
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    desc(txn, 0, slot_gen[0], 1, 0, 64'd2, 64'd6, 64'd0, 64'd32, 0, 1, 64'd1024, 64'd32, 0);
    desc(txn, 0, slot_gen[0], 2, 1, 64'd3, 64'd7, 64'd0, 64'd32, 1, 0, 64'd2048, 64'd32, 0);
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd3, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "3-record bind");
    check(launch_closed_o[0] && launch_count_o[0*64 +: 64] == 64'd3,
          "3-record table closed");
    d = desc_bits(0, 2);
    check(d.bytes == 64'd32 && d.binding_id == 64'd3,
          "3-record table exposes record 2");
    // pre-FINAL release returns the slot; the records stay physically stored
    rollback(txn, 0, slot_gen[0], 0);
    expect_release(txn, 0, slot_gen[0], "3-record hold released before FINAL");
    // reuse the same slot with TWO records
    slot_gen[0] = slot_gen[0] + 64'd1;
    txn = 1026; set_key(26); slot_key[0] = 26;
    plan(txn, ver); expect_ack(txn, CN_MSG_TASK_PLAN, OUT_ACCEPTED, 64'd0, "plan");
    commit(txn, 0, slot_gen[0], ver, RESV, STRIPE, 0);
    expect_hold(txn, 0, slot_gen[0], "2-record reuse hold");
    check(launch_count_o[0*64 +: 64] == 64'd0 && desc_bits(0, 2) == '0,
          "reuse: no stale record exported before any new record");
    desc(txn, 0, slot_gen[0], 0, 1, 64'd1, 64'd5, 64'd0, 64'd32, 1, 0, 64'd0, 64'd32, 0);
    desc(txn, 0, slot_gen[0], 1, 0, 64'd2, 64'd6, 64'd0, 64'd32, 0, 1, 64'd1024, 64'd32, 0);
    bind_launch(txn, 0, slot_gen[0], PROG_A, PROG_A_VER, PROG_A_EPOCH, 64'd2, HASH3, 0);
    expect_ack(txn, CN_MSG_TASK_BIND, OUT_ACCEPTED, 64'd0, "2-record reuse bind");
    check(launch_closed_o[0] && launch_count_o[0*64 +: 64] == 64'd2 &&
          desc_bits(0, 2) == '0,
          "2-record reuse table closed with no stale third record");
    rollback(txn, 0, slot_gen[0], 0);
    expect_release(txn, 0, slot_gen[0], "2-record reuse hold released");

    check(!proto_error_o && !owner_error_o, "no endpoint or owner error in the whole run");
    check(rpt_n >= 12, "the report sequence was captured");
    check(!retired_bad, "a retirement pulse never coincided with a RUNNING Task");
    $display("C040A_PASS tb_ctrl_endpoint contexts=%0d checks=%0d reports=%0d",
             CONTEXT_COUNT, checks, rpt_n);
    $finish;
  end
endmodule
