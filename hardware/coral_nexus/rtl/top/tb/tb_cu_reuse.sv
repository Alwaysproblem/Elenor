// T010: a real cancelled Task, held TASK_COMPLETION, and same-slot re-entry.
// The control link, ticket/Frame ledger, L1 holder, terminal store, owner gate
// and launch sequencer are production RTL. Core-side inputs are unit stimuli;
// no instruction execution or final-store data correctness is inferred here.
`timescale 1ns/1ps
module tb_cu_reuse
  import c029_params_pkg::*;
  import c033_event_pkg::*;
  import c040_endpoint_pkg::*;
#(parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS);
  /* verilator lint_off WIDTHEXPAND */
  `include "cn_offsets.svh"
  /* verilator lint_on WIDTHEXPAND */
  localparam int C = CONTEXT_COUNT, H = CN_HEADER_WORDS, D = 2;
  localparam int AW = $clog2(BANK_BYTES), BW = $clog2(BANK_COUNT);
  localparam word_t STRIPE = 64'd64, RESERVED = STRIPE * 64'(BANK_COUNT);
  localparam word_t PID = 64'h31, EPOCH = 64'h1_0000_0002;
  localparam logic [255:0] HASH = {64'd4,64'd3,64'd2,64'd1};
  typedef logic [16:0][63:0] frame_t;
  typedef logic [4:0][63:0] key_words_t;
  logic clk = 0, rst_n = 0, setup = 0;
  always #5 clk = ~clk;
  task automatic tick(); @(negedge clk); endtask

  function automatic owner_t owner_for(input word_t gen);
    owner_t o;
    o.ctx = '{tile_id:0, ctx_slot:0, ctx_generation:gen};
    o.task_key = '{launch_generation:1, root_launch_generation:1, dispatch_ordinal:gen,
                   task_id:64'd100 + gen, context_handle:64'h1_0000_0000 + gen};
    return o;
  endfunction
  function automatic key_words_t key_words(input owner_t o);
    return {o.task_key.context_handle, o.task_key.task_id, o.task_key.dispatch_ordinal,
            o.task_key.root_launch_generation, o.task_key.launch_generation};
  endfunction

  frame_t request, response;
  logic [4:0] req_words;
  logic [1:0] req_ready, rsp_valid;
  logic [1:0][4:0] rsp_words;
  frame_t [1:0] rsp_frames;
  assign response = rsp_frames[0];
  logic req_valid = 0, rsp_ready = 0;
  word_t seq_no = 0, pool_version, profile_gen;
  logic [C-1:0] accepted, cancelled, committed, placed, closed, program_ready, pending;
  logic [C-1:0] old_terminal, finish_ok, reuse_ok, advance, entry, launched;
  logic [C-1:0] backend_drained = '1, stop_retired = '0, visible = '0;
  logic [C-1:0][15:0] native_gen;
  word_t [C-1:0] drained_gen, place_gen, arena, reserved_bytes, stripe_bytes, desc_count;
  logic [C*BANK_COUNT*(AW+1)-1:0] bank_base, bank_bytes;
  logic [C*D*$bits(launch_desc_t)-1:0] descriptors;
  logic [C*7*64-1:0] programs;
  owner_t [C-1:0] ep_owner;
  owner_t stop_owner;
  logic stop_offer = 0, stop_ready, stop_reject;
  logic [C-1:0][1:0] ledger_state;
  logic [C-1:0] tickets;
  logic ep_error, owner_error, launch_error, silent_drop, ledger_busy, retired;
  word_t retired_slot, retired_gen, retired_arena, launches;

  // Keep one real operand read acquired through cancellation. Its data beat
  // alone is not a release: FIN must return the bank's holder generation.
  logic [C-1:0] read_req = '0, read_ready, read_rej, read_done, held;
  logic [C-1:0] fin = '0, fin_ack, fin_rej, inv, inv_ready, inv_ack, inv_rej;
  logic [C-1:0][BW-1:0] inv_bank;
  logic [C-1:0][AW-1:0] inv_addr;
  logic [C-1:0][AW:0] inv_len;
  logic [C-1:0][2:0] inv_code;
  word_t [C-1:0] read_gen, read_txn;
  logic [C-1:0][BANK_COUNT-1:0][AW-1:0] read_addr;
  logic [C-1:0][BANK_COUNT-1:0][AW:0] read_len;
  logic [C-1:0][$clog2(BANK_COUNT+1)-1:0] read_segments;
  always_comb begin
    read_addr = '0;
    read_len = '0;
    read_segments = '0;
    read_addr[0][0] = bank_base[0+:AW];
    read_len[0][0] = (AW+1)'(DATA_BYTES);
    read_segments[0] = 1;
  end
  l1_bank #(.CONTEXT_COUNT(C)) bank (
    .clk, .rstn(rst_n), .req_valid_i(read_req), .req_ready_o(read_ready),
    .req_rej_o(read_rej), .req_rej_code_o(), .req_txn_i(arena), .req_generation_o(),
    .req_write_i('0), .req_seg_count_i(read_segments), .req_bank_i('0),
    .req_addr_i(read_addr), .req_len_i(read_len), .req_done_o(read_done),
    .req_done_txn_o(read_txn), .req_done_generation_o(read_gen),
    .wdata_valid_i('0), .wdata_ready_o(), .wdata_i('0), .rdata_valid_o(),
    .rdata_ready_i('1), .rdata_txn_o(), .rdata_generation_o(), .rdata_data_o(), .rdata_ben_o(),
    .fin_valid_i(fin), .fin_txn_i(read_txn), .fin_generation_i(read_gen), .fin_ready_o(),
    .fin_ack_o(fin_ack), .fin_rej_o(fin_rej), .fin_rej_code_o(),
    .inv_valid_i(inv), .inv_ready_o(inv_ready), .inv_bank_i(inv_bank), .inv_addr_i(inv_addr),
    .inv_len_i(inv_len), .inv_ack_o(inv_ack), .inv_rej_o(inv_rej), .inv_rej_code_o(inv_code),
    .profile_set_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_set_ready_o(), .profile_ack_o(), .profile_rej_o(), .profile_rej_code_o(),
    .cp_valid_i(1'b0), .cp_write_i(1'b0), .cp_bank_i('0), .cp_addr_i('0), .cp_beats_i('0),
    .cp_wmode_i('0), .cp_wdata_valid_i('0), .cp_wdata_i('0), .cp_wben_i('0),
    .cp_rdata_ready_i('0), .cache_quiescent_i(1'b1), .cp_ready_o(), .cp_rej_o(),
    .cp_rej_code_o(), .cp_wdata_ready_o(), .cp_rdata_valid_o(), .cp_rdata_o(),
    .cp_rben_o(), .cp_done_o(), .cp_busy_o(), .active_profile_o(), .profile_generation_o(profile_gen)
  );
  always_ff @(posedge clk)
    if (!rst_n) held <= '0;
    else held <= (held & ~fin_ack) | (read_req & read_ready);

  for (genvar c = 0; c < C; c++) begin : gates
    assign drained_gen[c] = 64'(native_gen[c]);
    cu_owner_gate gate (
      .mfe_busy_i(1'b0), .lsu_busy_i(1'b0), .vec_busy_i(1'b0), .engine_busy_i(1'b0),
      .operand_busy_i(held[c]), .ledger_busy_i(1'b0), .w6_busy_i(1'b0),
      .endpoint_busy_i(old_terminal[c]), .backend_busy_i(!backend_drained[c]),
      .cancel_i(cancelled[c]), .stop_i(stop_retired[c]), .visible_i(visible[c]),
      .late_closed_o(), .drained_o(), .finish_o(finish_ok[c]), .reuse_o(reuse_ok[c])
    );
  end
  tile_ctrl_endpoint #(.CONTEXT_COUNT(C), .TICKET_ENTRIES(C), .DESC_SLOTS(D)) ep (
    .clk, .rst_n, .cu_exec_session_i(1'b1), .cu_finish_ok_i(finish_ok),
    .cu_old_terminal_o(old_terminal), .cu_final_valid_o(), .cu_final_key_o(),
    .g2t_valid_i({1'b0,req_valid}), .g2t_ready_o(req_ready),
    .g2t_words_flat_i({5'd0,req_words}), .g2t_frame_flat_i({1088'd0,request}),
    .t2g_valid_o(rsp_valid), .t2g_ready_i({1'b1,rsp_ready}),
    .t2g_words_flat_o(rsp_words), .t2g_frame_flat_o(rsp_frames),
    .fwd_valid_o(), .fwd_ready_i('0), .fwd_words_flat_o(), .fwd_frame_flat_o(),
    .task_ret_valid_i(stop_offer), .task_ret_owner_i(stop_owner),
    .task_ret_ready_o(stop_ready), .task_ret_reject_o(stop_reject),
    .backend_drained_i(backend_drained), .backend_drained_generation_i(drained_gen),
    .launch_pending_i(pending), .w6_idle_i('1), .w4_old_inflight_i('0),
    .region_ended_i('1), .w4_closed_i(~held), .phase_req_valid_i('0), .phase_req_ready_o(),
    .phase_req_owner_i('0), .phase_req_direction_i('0), .phase_probe_o(),
    .program_ready_i(program_ready), .fetch_gate_open_i(program_ready), .profile_generation_i(profile_gen),
    .group_poisoned_i(1'b0), .reset_fault_ref_i('0), .clear_ingress_valid_o(),
    .clear_ingress_ready_i(1'b1), .drain_evidence_i('1), .post_event_clear_i(1'b1),
    .mark_events_o(), .mark_count_i('0), .invalidate_valid_o(), .invalidate_ready_i(1'b1),
    .refs_zero_i(!(|tickets)), .abandon_ready_i(1'b1), .abandon_events_o(), .rebuild_valid_o(),
    .rebuild_ready_i(1'b1), .issue_frozen_o(), .reset_active_o(), .reset_done_o(),
    .reset_failure_o(), .reset_ref_o(), .is_quiescent_snapshot_o(), .stale_cancels_o(),
    .cancel_fault_o(), .reset_req_reject_o(), .fault_abort_valid_i(1'b0), .fault_abort_owner_i('0),
    .fault_abort_status_i(TS_ERROR), .fault_abort_ref_i('0), .fault_abort_ready_o(),
    .inv_valid_o(inv), .inv_ready_i(inv_ready), .inv_bank_o(inv_bank), .inv_addr_o(inv_addr),
    .inv_len_o(inv_len), .inv_ack_i(inv_ack), .inv_rej_i(inv_rej), .inv_rej_code_i(inv_code),
    .inv_alloc_o(), .inv_gen_o(), .place_valid_o(placed), .place_ctx_generation_o(place_gen),
    .place_arena_generation_o(arena), .place_bank_base_o(bank_base), .place_bank_bytes_o(bank_bytes),
    .place_reserved_bytes_o(reserved_bytes), .place_stripe_bytes_o(stripe_bytes),
    .ctx_ledger_state_o(ledger_state), .ctx_frame_state_o(), .launch_closed_o(closed),
    .launch_desc_flat_o(descriptors), .launch_count_o(desc_count), .launch_program_flat_o(programs),
    .ctx_final_committed_o(committed), .ctx_accepted_o(accepted), .ctx_executable_o(),
    .ctx_cancelled_o(cancelled), .ctx_owner_o(ep_owner), .ctx_retired_o(retired),
    .ctx_retired_slot_o(retired_slot), .ctx_retired_generation_o(retired_gen),
    .ctx_retired_arena_o(retired_arena), .ticket_live_o(tickets), .pool_version_o(pool_version),
    .proto_error_o(ep_error), .proto_error_tix_o(), .silent_drop_o(silent_drop),
    .owner_error_o(owner_error), .ledger_busy_o(ledger_busy), .report_fire_o(),
    .report_kind_o(), .report_version_o(), .report_arena_o(), .t2g_ctrl_kind_o(),
    .t2g_evt_kind_o(), .t2g_evt_rpt_o()
  );

  launch_ctl #(.CONTEXT_COUNT(C), .DESC_SLOTS(D), .EP_DESC_SLOTS(D)) launch (
    .clk, .rst_n, .cu_exec_session_i(1'b1), .cu_reuse_ok_i(reuse_ok),
    .cu_policy_active_i(2'b01), .cu_frame_bytes_i({32'd0,RESERVED[31:0]}),
    .cu_bindings_i({6'd0,6'd1}), .ep_desc_count_i(desc_count),
    .ep_ctx_accepted_i(accepted), .ep_ctx_cancelled_i(cancelled), .ep_ctx_owner_i(ep_owner),
    .ep_launch_closed_i(closed), .ep_launch_desc_flat_i(descriptors), .ep_launch_program_flat_i(programs),
    .ep_place_valid_i(placed), .ep_place_ctx_generation_i(place_gen), .ep_place_arena_generation_i(arena),
    .ep_place_bank_base_i(bank_base), .ep_place_bank_bytes_i(bank_bytes),
    .ep_place_reserved_bytes_i(reserved_bytes), .ep_place_stripe_bytes_i(stripe_bytes),
    .is_ready_i(2'b01), .is_slot_valid_i(2'b01), .ident_valid_i(2'b01), .ident_pid_i({64'd0,PID}),
    .ident_ver_i(128'd1), .ident_hash_i({256'd0,HASH}), .ident_epoch_i({64'd0,EPOCH}), .ident_addr_i('0),
    .setup_valid_i(setup), .setup_ready_i(1'b1), .setup_program_id_i(PID), .setup_version_i(64'd1),
    .setup_package_hash_i(HASH), .setup_program_epoch_i(EPOCH), .setup_slot_i('0),
    .setup_entry_pc_i(64'd64), .setup_text_base_i('0), .setup_vme_required_i(1'b0),
    .ctx_accepted_o(launched), .program_ready_o(program_ready), .launch_a0_valid_o(), .launch_a0_o(),
    .entry_start_valid_o(entry), .entry_start_pc_o(), .pending_launch_o(pending), .advance_gen_o(advance),
    .core_backend_drained_i(backend_drained), .core_ctx_generation_flat_i(native_gen),
    .core_generation_flat_o(), .native_mode_i(1'b1), .slot_policy_active_i('0),
    .slot_range_active_i('0), .slot_is_vme_i('0), .ctx_program_valid_o(), .ctx_program_id_o(),
    .ctx_program_version_o(), .ctx_program_epoch_o(), .ctx_program_slot_o(), .ctx_program_text_base_o(),
    .ctx_native_vme_o(), .ctx_native_class_o(), .ctx_slot_valid_o(), .ctx_slot_o(),
    .native_launch_held_o(), .launch_setup_ready_o(), .exec_ref_inc_o(), .exec_ref_dec_o(),
    .exec_ref_prog_id_o(), .exec_ref_epoch_o(), .placement_valid_o(), .placement_ready_i(1'b1),
    .placement_reject_i(1'b0), .placement_context_o(), .placement_o(), .bind_valid_o(),
    .bind_ready_i(1'b1), .bind_o(), .win_valid_o(), .win_ready_i(1'b1), .win_reject_i(1'b0),
    .win_context_o(), .win_generation_o(), .win_windows_o(), .alloc_valid_o(), .alloc_ready_i(1'b0),
    .alloc_reject_i(1'b0), .alloc_key_o(), .alloc_kind_o(), .alloc_producer_o(), .alloc_future_o(),
    .desc_dir_in_o(), .desc_binding_id_o(), .desc_binding_gen_o(), .desc_binding_off_o(),
    .desc_local_off_o(), .desc_bytes_o(), .wait_events_o(), .mfe_term_valid_i(1'b0),
    .mfe_term_ready_i(1'b0), .mfe_term_txn_i('0), .mfe_desc_fire_i(1'b0), .mfe_desc_txn_i('0),
    .mfe_desc_dir_in_i(1'b0), .mfe_desc_binding_id_i('0), .mfe_desc_binding_generation_i('0),
    .mfe_desc_binding_offset_i('0), .mfe_desc_local_offset_i('0), .mfe_desc_bytes_i('0),
    .comp_valid_o(), .comp_ready_i(1'b0), .comp_o(), .mfe_term_final_i('0), .mfe_term_err_i('0),
    .invariant_error_o(launch_error), .launch_count_o(launches)
  );

  int blocked, completions, invalidations;
  logic [C-1:0] last_advance;
  always_ff @(posedge clk) begin
    if (!rst_n) begin
      native_gen <= '0;
      last_advance <= '0;
      blocked <= 0;
      completions <= 0;
      invalidations <= 0;
    end else begin
      if (ep_error || launch_error || owner_error || silent_drop || |(inv_rej | read_rej | fin_rej))
        $fatal(1, "T010_ASSERT reuse owner or protocol error");
      if (|(advance & (last_advance | ~backend_drained)) || (advance & ~C'(1)) != '0)
        $fatal(1, "T010_ASSERT reuse non-serial advance");
      last_advance <= advance;
      if (advance[0]) native_gen[0] <= native_gen[0] + 16'd1;
      if (inv_ack[0]) invalidations <= invalidations + 1;
      if (rsp_valid[0] && rsp_ready && response[0] == 64'(CN_MSG_TASK_COMPLETION))
        completions <= completions + 1;
      if (accepted[0] && held[0] && read_done[0] && !fin[0] && backend_drained[0] &&
          drained_gen[0] < ep_owner[0].ctx.ctx_generation)
        blocked <= blocked + 1;
    end
  end

  task automatic send(input int kind, input owner_t o, input word_t alloc = 0);
    request = '0;
    request[0] = 64'(kind);
    request[1] = 64'(cn_msg_words(kind));
    request[2] = seq_no;
    seq_no++;
    req_words = 5'(H + cn_msg_words(kind));
    case (kind)
      CN_MSG_RUN_BEGIN: request[H+CN_OFF_RUN_BEGIN_RUN_GENERATION] = 1;
      CN_MSG_TASK_BIND_DESC: begin
        request[H+CN_OFF_TASK_BIND_DESC_TXN_ID] = o.task_key.context_handle;
        request[H+CN_OFF_TASK_BIND_DESC_CTX_GENERATION] = o.ctx.ctx_generation;
        request[H+CN_OFF_TASK_BIND_DESC_DIR_IN] = 1;
        request[H+CN_OFF_TASK_BIND_DESC_BINDING_ID] = 1;
        request[H+CN_OFF_TASK_BIND_DESC_BINDING_GENERATION] = o.ctx.ctx_generation;
        request[H+CN_OFF_TASK_BIND_DESC_BINDING_BYTES] = 64'(DATA_BYTES);
        request[H+CN_OFF_TASK_BIND_DESC_READABLE] = 1;
        request[H+CN_OFF_TASK_BIND_DESC_BYTES] = 64'(DATA_BYTES);
      end
      CN_MSG_TASK_BIND: begin
        request[H+CN_OFF_TASK_BIND_PROGRAM_ID] = PID;
        request[H+CN_OFF_TASK_BIND_VERSION] = 1;
        request[H+CN_OFF_TASK_BIND_PACKAGE_HASH+:4] = HASH;
        request[H+CN_OFF_TASK_BIND_PROGRAM_EPOCH] = EPOCH;
        request[H+CN_OFF_TASK_BIND_TXN_ID] = o.task_key.context_handle;
        request[H+CN_OFF_TASK_BIND_CTX_GENERATION] = o.ctx.ctx_generation;
        request[H+CN_OFF_TASK_BIND_DESC_COUNT] = 1;
      end
      default: begin
        request[H+:5] = key_words(o);
        case (kind)
          CN_MSG_TASK_PLAN: begin
            request[H+CN_OFF_TASK_PLAN_TXN_ID] = o.task_key.context_handle;
            request[H+CN_OFF_TASK_PLAN_POOL_VERSION] = pool_version;
          end
          CN_MSG_TASK_COMMIT, CN_MSG_TASK_COMMIT_FINAL: begin
            request[H+CN_OFF_TASK_COMMIT_TXN_ID] = o.task_key.context_handle;
            request[H+CN_OFF_TASK_COMMIT_CTX_GENERATION] = o.ctx.ctx_generation;
            if (kind == CN_MSG_TASK_COMMIT) begin
              request[H+CN_OFF_TASK_COMMIT_POOL_VERSION] = pool_version;
              request[H+CN_OFF_TASK_COMMIT_L1_RESERVED_BYTES] = RESERVED;
              request[H+CN_OFF_TASK_COMMIT_L1_STRIPE_BYTES] = STRIPE;
            end
          end
          CN_MSG_CANCEL_TASK: request[H+CN_OFF_CANCEL_TASK_CTX_GENERATION] = o.ctx.ctx_generation;
          CN_MSG_RETIRE: begin
            request[H+CN_OFF_RETIRE_CTX_GENERATION] = o.ctx.ctx_generation;
            request[H+CN_OFF_RETIRE_ARENA_ALLOC_GEN] = alloc;
          end
          default: $fatal(1, "T010_ASSERT invalid stimulus");
        endcase
      end
    endcase
    req_valid = 1;
    do @(posedge clk); while (!req_ready[0]);
    tick();
    req_valid = 0;
  endtask
  task automatic await_ctrl(input int kind);
    while (!rsp_valid[0]) tick();
    if (response[0] != 64'(kind) || response[1] != 64'(cn_msg_words(kind)) ||
        rsp_words[0] != 5'(H+cn_msg_words(kind)))
      $fatal(1, "T010_ASSERT reuse expected CTRL=%0d got=%0d", kind, response[0]);
  endtask
  task automatic consume();
    rsp_ready = 1;
    tick();
    rsp_ready = 0;
  endtask
  task automatic ack(input owner_t o, input int kind, input word_t outcome);
    await_ctrl(CN_MSG_ACK);
    if (response[H+CN_OFF_ACK_ACK_FOR_MESSAGE_TYPE] != 64'(kind) ||
        response[H+CN_OFF_ACK_TXN_ID] != o.task_key.context_handle ||
        response[H+CN_OFF_ACK_OUTCOME] != outcome ||
        (outcome == OUT_WAIT && response[H+CN_OFF_ACK_WAIT_REASON] != WHY_SLOT + 64'd1))
      $fatal(1, "T010_ASSERT reuse unexpected ACK for %0d outcome=%0d", kind, response[H+CN_OFF_ACK_OUTCOME]);
    consume();
  endtask
  task automatic acquire_frame_read(input owner_t o);
    if (!committed[0] || !placed[0] || ep_owner[0] != o || arena[0] == 0)
      $fatal(1, "T010_ASSERT reuse no committed Frame for read");
    read_req[0] = 1;
    do @(posedge clk); while (!read_ready[0]);
    tick();
    read_req[0] = 0;
    while (!read_done[0]) tick();
    if (!held[0] || read_txn[0] != arena[0] || read_gen[0] == 0)
      $fatal(1, "T010_ASSERT reuse missing L1 holder");
  endtask
  task automatic finish_frame_read();
    fin[0] = 1;
    tick();
    fin[0] = 0;
    if (!fin_ack[0]) $fatal(1, "T010_ASSERT reuse L1 FIN not accepted");
  endtask
  task automatic admit(input owner_t o, input int hold_edges);
    word_t base_gen;
    base_gen = drained_gen[0];
    send(CN_MSG_TASK_COMMIT, o);
    ack(o, CN_MSG_TASK_COMMIT, OUT_HOLD_READY);
    send(CN_MSG_TASK_BIND_DESC, o);
    send(CN_MSG_TASK_BIND, o);
    ack(o, CN_MSG_TASK_BIND, OUT_ACCEPTED);
    send(CN_MSG_TASK_COMMIT_FINAL, o);
    if (hold_edges > 0) begin
      // COMMIT owns the new Frame before the link accepts its FINAL ACK.
      // Hold a real bank operation across START. Unlike a denied HOLD,
      // this gives launch_ctl a genuine accepted, generation-behind owner.
      await_ctrl(CN_MSG_ACK);
      acquire_frame_read(o);
    end
    ack(o, CN_MSG_TASK_COMMIT_FINAL, OUT_ACCEPTED);
    while (!accepted[0]) tick();
    if (ep_owner[0] != o || old_terminal[0] || !placed[0] || arena[0] == 0)
      $fatal(1, "T010_ASSERT reuse bad admission");
    if (hold_edges > 0) begin
      repeat (hold_edges) begin
        tick();
        if (advance[0] || entry[0] || drained_gen[0] != base_gen)
          $fatal(1, "T010_ASSERT advance-early generation=%0d target=%0d holder=%0d",
                 drained_gen[0], o.ctx.ctx_generation, read_gen[0]);
        if (!accepted[0] || !backend_drained[0] || ep_owner[0] != o || old_terminal[0] ||
            !held[0] || !read_done[0] || reuse_ok[0] || read_txn[0] != arena[0])
          $fatal(1, "T010_ASSERT reuse missing advance opportunity or physical holder");
      end
      finish_frame_read();
    end
    while (!entry[0]) tick();
    if (!launched[0] || drained_gen[0] != o.ctx.ctx_generation || cancelled[0])
      $fatal(1, "T010_ASSERT reuse wrong launch generation");
    tick();
  endtask
  task automatic no_drain(input int edges);
    repeat (edges) begin
      tick();
      if (old_terminal[0] || rsp_valid[0] || retired || !accepted[0])
        $fatal(1, "T010_ASSERT reuse premature DRAIN");
    end
  endtask
  task automatic terminal(input owner_t o, input task_status_t status);
    word_t alloc;
    int prior_acks;
    alloc = arena[0];
    prior_acks = invalidations;
    await_ctrl(CN_MSG_RETIRE_READY);
    if (!old_terminal[0] || reuse_ok[0] || response[H+:5] != key_words(o) ||
        response[H+CN_OFF_RETIRE_READY_CTX_SLOT] != o.ctx.ctx_slot ||
        response[H+CN_OFF_RETIRE_READY_CTX_GENERATION] != o.ctx.ctx_generation ||
        response[H+CN_OFF_RETIRE_READY_DRAIN_EVIDENCE_SEQ] == 0)
      $fatal(1, "T010_ASSERT reuse wrong RETIRE_READY");
    consume();
    send(CN_MSG_RETIRE, o, alloc);
    tick();
    if (!retired || retired_slot != o.ctx.ctx_slot || retired_gen != o.ctx.ctx_generation ||
        retired_arena != alloc) $fatal(1, "T010_ASSERT reuse wrong physical retirement");
    while (!rsp_valid[0]) begin
      if (!old_terminal[0] || reuse_ok[0]) $fatal(1, "T010_ASSERT reuse lost retirement");
      tick();
    end
    await_ctrl(CN_MSG_TASK_COMPLETION);
    if (invalidations - prior_acks != BANK_COUNT || !old_terminal[0] || reuse_ok[0] ||
        response[H+:5] != key_words(o) || response[H+CN_OFF_TASK_COMPLETION_STATUS] != 64'(status) ||
        response[H+CN_OFF_TASK_COMPLETION_FIRST_FAULT_REF] != 0)
      $fatal(1, "T010_ASSERT reuse wrong TASK_COMPLETION");
  endtask
  task automatic clear_terminal();
    consume();
    if (!committed[0]) $fatal(1, "T010_ASSERT reuse lost completion ACK");
    while (committed[0]) begin
      if (!old_terminal[0] || reuse_ok[0] || advance[0]) $fatal(1, "T010_ASSERT reuse before ticket clear");
      tick();
    end
    if (old_terminal[0] || !reuse_ok[0] || ledger_state[0] != LC_FREE)
      $fatal(1, "T010_ASSERT reuse not reopened");
  endtask

  initial begin
    #200_000;
    $fatal(1, "T010_ASSERT reuse watchdog");
  end
  initial begin
    owner_t first, successor, stale;
    frame_t parked;
    int hold_cycles;
    if (!$value$plusargs("U4C_HOLD=%d", hold_cycles) || hold_cycles < 1)
      $fatal(1, "T010_ASSERT reuse missing positive U4C_HOLD");
    first = owner_for(1);
    successor = owner_for(3); // exercise serial catch-up across a skipped generation
    repeat (3) tick();
    rst_n = 1;
    setup = 1;
    tick();
    setup = 0;
    send(CN_MSG_RUN_BEGIN, first);
    tick();
    send(CN_MSG_TASK_PLAN, first);
    ack(first, CN_MSG_TASK_PLAN, OUT_ACCEPTED);
    admit(first, 0);
    acquire_frame_read(first);
    send(CN_MSG_CANCEL_TASK, first);
    tick();
    if (!cancelled[0]) $fatal(1, "T010_ASSERT reuse cancel not accepted");
    no_drain(hold_cycles);
    finish_frame_read();
    terminal(first, TS_RESET);
    parked = response;

    // Queue a real same-slot attempt while CTRL is stalled. Its HOLD must
    // WAIT, not displace the old owner even transiently in ticket lookup.
    send(CN_MSG_TASK_PLAN, successor);
    send(CN_MSG_TASK_COMMIT, successor);
    do begin
      tick();
      if (!old_terminal[0] || ep_owner[0] != first || !rsp_valid[0] || response != parked)
        $fatal(1, "T010_ASSERT reuse contender stole terminal");
    end while (!ledger_busy);
    while (ledger_busy) begin
      tick();
      if (!old_terminal[0] || ep_owner[0] != first) $fatal(1, "T010_ASSERT reuse lost old owner");
    end
    repeat (hold_cycles) begin
      tick();
      if (advance[0] || entry[0] || drained_gen[0] != first.ctx.ctx_generation)
        $fatal(1, "T010_ASSERT reuse advanced on denied HOLD");
      if (!rsp_valid[0] || response != parked || !old_terminal[0] || reuse_ok[0] || accepted[0])
        $fatal(1, "T010_ASSERT reuse mutated or dropped terminal");
    end
    clear_terminal();
    ack(successor, CN_MSG_TASK_PLAN, OUT_ACCEPTED);
    ack(successor, CN_MSG_TASK_COMMIT, OUT_WAIT);
    admit(successor, hold_cycles);

    // Same TaskKey, old generation: neither CANCEL nor STOP may take it.
    stale = successor;
    stale.ctx.ctx_generation = first.ctx.ctx_generation;
    send(CN_MSG_CANCEL_TASK, stale);
    tick();
    stop_owner = stale;
    stop_offer = 1;
    #1;
    if (cancelled[0] || !stop_ready || !stop_reject) $fatal(1, "T010_ASSERT reuse stale owner accepted");
    tick();
    stop_owner = successor;
    #1;
    if (!stop_ready || stop_reject) $fatal(1, "T010_ASSERT reuse exact STOP rejected");
    tick();
    stop_offer = 0;
    no_drain(hold_cycles); // helper intent, not retirement
    stop_retired[0] = 1;
    no_drain(hold_cycles); // retired, not yet visible
    visible[0] = 1;
    terminal(successor, TS_DONE);
    clear_terminal();
    if (tickets != '0 || held != '0 || old_terminal != '0 || launches != 2 ||
        completions != 2 || blocked != hold_cycles || rsp_valid[0])
      $fatal(1, "T010_ASSERT reuse unclosed lifecycle");
    $display("T010_PASS tb_cu_reuse hold=%0d launches=%0d completions=%0d generation=%0d",
             blocked, launches, completions, native_gen[0]);
    $finish;
  end
endmodule
