// C040a C ABI UNIT top: real control endpoint, Arena/Frame, terminal/reset
// owners and physical bank invalidation. No Core, MFE execution or numeric
// result is modeled here. The test fixture supplies explicit idle-engine,
// opaque program-ready, input-phase and STOP facts after a real START. This
// library is named libcn_ctrl_endpoint_unit.so and is never a oneTile target.
`timescale 1ns/1ps
module cn_ctrl_endpoint_unit #(parameter int unsigned CONTEXT_COUNT = 2) (
  input logic clk, rst_n,
  input logic [4:0] g2t_valid,
  output logic [4:0] g2t_ready,
  input logic [24:0] g2t_words_flat,
  input logic [5439:0] g2t_frame_flat,
  output logic [4:0] t2g_valid,
  input logic [4:0] t2g_ready,
  output logic [24:0] t2g_words_flat,
  output logic [5439:0] t2g_frame_flat,
  output logic [31:0] fatal_code,
  output logic [63:0] posedge_count,
  output logic [63:0] dbg_last_g2t_word0
);
  import c033_event_pkg::*;
  import c034_reset_pkg::*;
  import c029_params_pkg::*;
  import c040_endpoint_pkg::*;
  word_t bank_profile_generation;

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
  localparam word_t TILE = 64'd0;
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */


  // ---- DUT boundary ----
  logic [1:0] g2t_valid_i, t2g_ready_i, fwd_ready_i;
  logic [9:0] g2t_words_flat_i;
  logic [2175:0] g2t_frame_flat_i;
  logic [1:0] t2g_valid_o, g2t_ready_o, fwd_valid_o;
  logic [9:0] t2g_words_flat_o, fwd_words_flat_o;
  logic [2175:0] t2g_frame_flat_o, fwd_frame_flat_o;
  logic [CONTEXT_COUNT-1:0] backend_drained_i, launch_pending_i, w6_idle_i;
  logic [CONTEXT_COUNT-1:0] w4_old_inflight_i, region_ended_i, w4_closed_i;
  logic [CONTEXT_COUNT*64-1:0] backend_drained_generation_i;
  logic task_ret_valid_i;
  owner_t task_ret_owner_i;
  logic task_ret_ready_o, task_ret_reject_o;
  logic [CONTEXT_COUNT-1:0] phase_req_valid_i, phase_req_direction_i, phase_req_ready_o;
  owner_t [CONTEXT_COUNT-1:0] phase_req_owner_i;
  logic [CONTEXT_COUNT-1:0] program_ready_i, fetch_gate_open_i;
  word_t profile_generation_i;
  logic group_poisoned_i;
  word_t reset_fault_ref_i;
  logic clear_ingress_valid_o, clear_ingress_ready_i;
  logic [4:0] drain_evidence_i;
  logic post_event_clear_i;
  logic mark_events_o, invalidate_valid_o, abandon_events_o, rebuild_valid_o;
  word_t mark_count_i;
  logic invalidate_ready_i, refs_zero_i, abandon_ready_i, rebuild_ready_i;
  logic issue_frozen_o, reset_active_o, reset_done_o, reset_failure_o, cancel_fault_o, reset_req_reject_o;
  word_t reset_ref_o, stale_cancels_o;
  logic [5:0] is_quiescent_snapshot_o;
  logic fault_abort_valid_i, fault_abort_ready_o;
  owner_t fault_abort_owner_i;
  task_status_t fault_abort_status_i;
  word_t fault_abort_ref_i;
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
    // physical retirement fact (C041): not consumed by this harness
    .ctx_retired_o(), .ctx_retired_slot_o(), .ctx_retired_generation_o(), .ctx_retired_arena_o(),
    .t2g_ctrl_kind_o(t2g_ctrl_kind_o), .t2g_evt_kind_o(t2g_evt_kind_o), .t2g_evt_rpt_o(t2g_evt_rpt_o)
  );

  // ---- the real bank, an independent dependency on the invalidation master ----
  logic [CONTEXT_COUNT-1:0] b_req, b_ready, b_reject, b_write, b_done;
  logic [CONTEXT_COUNT-1:0][63:0] b_txn, b_offer_gen, b_done_gen;
  logic [CONTEXT_COUNT-1:0][SEG_AW-1:0] b_count;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BANK_AW-1:0] b_bank;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BYTE_AW-2:0] b_addr;
  logic [CONTEXT_COUNT-1:0][BANKS-1:0][BYTE_AW-1:0] b_len;
  logic [CONTEXT_COUNT-1:0] b_wvalid, b_wready, b_rvalid, b_rready;
  logic [CONTEXT_COUNT-1:0][DBYTES*8-1:0] b_wdata, b_rdata;
  logic [CONTEXT_COUNT-1:0][DBYTES-1:0] b_ben;
  logic [CONTEXT_COUNT-1:0][63:0] b_rtxn, b_rgen, b_fin_txn, b_fin_gen;
  logic [CONTEXT_COUNT-1:0] b_fin, b_fin_ready, b_fin_ack, b_fin_reject;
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
    .active_profile_o(), .profile_generation_o(bank_profile_generation)
  );


  // The common C ABI has five links. This control-only unit accepts only
  // CTRL/EVENT; unsupported traffic never gets a fabricated acceptance.
  assign g2t_valid_i = g2t_valid[1:0];
  assign g2t_words_flat_i = g2t_words_flat[9:0];
  assign g2t_frame_flat_i = g2t_frame_flat[2175:0];
  assign g2t_ready = {3'b0, g2t_ready_o};
  assign t2g_ready_i = t2g_ready[1:0];
  assign t2g_valid = {3'b0, t2g_valid_o};
  assign t2g_words_flat = {15'b0, t2g_words_flat_o};
  assign t2g_frame_flat = {3264'b0, t2g_frame_flat_o};

  logic [1:0] owner_phase [CONTEXT_COUNT];
  logic [7:0] owner_age [CONTEXT_COUNT];
  word_t owner_generation [CONTEXT_COUNT];
  logic owner_cancelled [CONTEXT_COUNT];

  always_comb begin : unit_owner_facts
    fwd_ready_i = '0;
    program_ready_i = '1;
    fetch_gate_open_i = '1;
    profile_generation_i = bank_profile_generation;
    group_poisoned_i = 1'b0;
    reset_fault_ref_i = 64'd0;
    clear_ingress_ready_i = 1'b1;
    drain_evidence_i = '1;
    post_event_clear_i = 1'b1;
    mark_count_i = 64'd0;
    refs_zero_i = ticket_live_o == '0;
    invalidate_ready_i = refs_zero_i;
    abandon_ready_i = 1'b1;
    rebuild_ready_i = 1'b1;
    fault_abort_valid_i = 1'b0;
    fault_abort_owner_i = '0;
    fault_abort_status_i = TS_ERROR;
    fault_abort_ref_i = '0;
    launch_pending_i = '0;
    w6_idle_i = '1;
    w4_old_inflight_i = '0;
    w4_closed_i = '1;
    backend_drained_i = '0;
    backend_drained_generation_i = '0;
    region_ended_i = '0;
    phase_req_valid_i = '0;
    phase_req_direction_i = '0;
    task_ret_valid_i = 1'b0;
    task_ret_owner_i = '0;
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      inv_hold[c] = 1'b0;
      phase_req_owner_i[c] = ctx_owner_o[c];
      backend_drained_generation_i[c*64 +: 64] = ctx_owner_o[c].ctx.ctx_generation;
      if (ctx_final_committed_o[c] && owner_generation[c] == ctx_owner_o[c].ctx.ctx_generation) begin
        backend_drained_i[c] = owner_phase[c] == 2'd2 || owner_cancelled[c];
        region_ended_i[c] = backend_drained_i[c];
        if (ctx_accepted_o[c] && !ctx_cancelled_o[c] && !issue_frozen_o) begin
          phase_req_valid_i[c] = owner_phase[c] == 2'd0;
          if (!task_ret_valid_i && owner_phase[c] == 2'd1 && owner_age[c] >= 8'd8) begin
            task_ret_valid_i = 1'b1;
            task_ret_owner_i = ctx_owner_o[c];
          end
        end
      end
    end
    // No engine issues data traffic in this unit. The bank still owns and
    // performs every invalidation requested by the real Arena ledger.
    b_req = '0; b_write = '0; b_txn = '0; b_count = '0;
    b_bank = '0; b_addr = '0; b_len = '0;
    b_wvalid = '0; b_wdata = '0; b_rready = '0;
    b_fin = '0; b_fin_txn = '0; b_fin_gen = '0;
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      posedge_count <= 64'd0;
      dbg_last_g2t_word0 <= 64'd0;
      fatal_code <= 32'd0;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        owner_phase[c] <= 2'd0;
        owner_age[c] <= 8'd0;
        owner_generation[c] <= 64'd0;
        owner_cancelled[c] <= 1'b0;
      end
    end else begin
      posedge_count <= posedge_count + 64'd1;
      if (g2t_valid[0] && g2t_ready[0]) dbg_last_g2t_word0 <= g2t_frame_flat[0 +: 64];
      if (proto_error_o || owner_error_o || silent_drop_o || (|fwd_valid_o)) fatal_code <= 32'd1;
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (!ctx_final_committed_o[c] || owner_generation[c] != ctx_owner_o[c].ctx.ctx_generation) begin
          owner_phase[c] <= 2'd0;
          owner_age[c] <= 8'd0;
          owner_generation[c] <= ctx_owner_o[c].ctx.ctx_generation;
          owner_cancelled[c] <= 1'b0;
        end else begin
          if (ctx_accepted_o[c] && owner_age[c] != 8'hff) owner_age[c] <= owner_age[c] + 8'd1;
          if (ctx_cancelled_o[c]) owner_cancelled[c] <= 1'b1;
          if (phase_req_valid_i[c] && phase_req_ready_o[c]) owner_phase[c] <= 2'd1;
          if (task_ret_valid_i && task_ret_ready_o && !task_ret_reject_o &&
              task_ret_owner_i.ctx.ctx_slot == 64'(c)) owner_phase[c] <= 2'd2;
        end
      end
    end
  end
endmodule
