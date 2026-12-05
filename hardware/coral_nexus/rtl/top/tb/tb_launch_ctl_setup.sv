// tb_launch_ctl_setup.sv - directed unit test of launch_ctl's owner-safe
// sharing of the four setup presenters, of its single exec_ref pulse pair and
// of its reuse-edge Core advance (C041 prerequisites "launch_ctl shared setup
// ports without owner check" and "same Context relaunch").
//
// The REAL launch_ctl drives two real, differing Contexts through the
// lifecycle setup while the REAL install_service guards the exec_ref pair (it
// raises FC_STREAM_PROTOCOL_ERROR on inc+dec in one cycle and on a dec without
// a reference). The four setup consumers are exact handshake models of their
// real ports, and every install is logged with its full payload:
//   * mfe_l1_port placement: ready iff the port is idle; an install offered
//     without an idle port is refused with a registered reject pulse;
//   * lsu_mslot windows: always-ready install, registered reject pulse one
//     cycle after a refused install (forced here for one Context);
//   * event_table allocation: ready == fire (full is a plain stall), reject
//     is a level while the refused offer stands;
//   * mfe_top binding table: ready is a level, an offer is held until it.
// A Context's launch is accepted only if ITS OWN endpoint data is completely
// installed (placement, window 0 incl. the Frame CPU base, binding entries
// with their owner fields, event keys), so a lost or overwritten offer, a
// foreign consumed handshake or a stolen owner can never pass unnoticed. The
// Core side of the reuse edge is modelled as the patched SCore behaves: the
// per-Context generation steps ONLY on advanceGen, the pulse is refused
// (asserted) unless that Context is drained, and the generation must equal
// the endpoint's Context generation at every entry.
//
// Scenarios (each from reset; the dual ones need CONTEXT_COUNT = 2):
//   S1 dual_setup_race    both Contexts admitted on one edge, distinct
//                         programs, placement port busy, bind/alloc
//                         backpressure; shared binding key (7,3) under two
//                         owners; same-key permission merge; same id under
//                         another generation; simultaneous close of both.
//   S2 warm_start_edge    both Contexts bound to ONE program (shared
//                         read-only code), both warm on one edge.
//   S3 start_vs_retire    a start competing with a retire on one edge with
//                         distinct identities; the retiring Context's
//                         endpoint data changes while its dec is owed.
//   S4 cancel_withdraw    cancel of a contender, of an owner holding a
//                         stalled bind offer, and of a Context whose
//                         placement waits for a busy port.
//   S5 owner_exact_reject window / allocation / placement refuses consumed by
//                         the owner only.
//   S6 relaunch           the C040 single-Task lifecycle (runs at C=1 too) and
//                         the same-Context relaunch: one drained-gated Core
//                         advance per launched task, the next launch held
//                         until it, a0 == window 0 base == Frame CPU base.
`timescale 1ns/1ps
module tb_launch_ctl_setup
  import c029_params_pkg::*;
  import c031_lsu_pkg::*;
  import c032_mfe_pkg::*;
  import c033_event_pkg::*;
  import c040_endpoint_pkg::*;
#(
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS,
  localparam int unsigned DESC_SLOTS    = 4,
  localparam int unsigned EP_DESC_SLOTS = 4,
  localparam int unsigned WINDOW_COUNT  = 4,
  localparam int unsigned PROG_SLOTS    = 3,
  localparam int unsigned SETUP_SLOTS   = 4,
  localparam int unsigned PROG_WORDS    = 7,   // launch_ctl BIND_ID_W default
  localparam int unsigned PROG_SLOT_W   = (PROG_SLOTS <= 1) ? 1 : $clog2(PROG_SLOTS),
  // the trusted setup slot word is the pre-linked BYTE address of the
  // program slot (install_service: setup_slot_i == setup_text_base_i, the
  // slot-aligned SRAM write offset), never a slot index
  localparam int unsigned SLOT_BYTES    = 4096,
  localparam int unsigned BYTE_AW       = $clog2(BANK_BYTES) + 1,
  localparam int unsigned DESC_W        = $bits(launch_desc_t),
  localparam int unsigned BIND_ENTRIES  = 8,
  localparam int unsigned FRONTIER      = 8,
  localparam int unsigned LOG_MAX       = 32,
  localparam int unsigned REFLIVE_MAX   = 8,
  localparam bit          DUAL          = (CONTEXT_COUNT > 1),
  localparam int          PEER          = (CONTEXT_COUNT > 1) ? 1 : 0,
  // pinned upstream rules/linker.bzl dtcm_origin_default (slot_a.ld DTCM)
  localparam logic [31:0] FRAME_CPU_BASE = 32'h0001_0000,
  localparam word_t       TILE_ID       = 64'h0000_0000_C041_0001
);
  logic clk = 1'b0, rst_n = 1'b0;
  always #5 clk = ~clk;

  // ------------------------------------------------------------------
  // DUT boundary
  // ------------------------------------------------------------------
  logic [CONTEXT_COUNT-1:0] ep_accepted, ep_cancelled, ep_closed, ep_place_valid;
  c033_event_pkg::owner_t [CONTEXT_COUNT-1:0] ep_owner;
  logic [CONTEXT_COUNT*EP_DESC_SLOTS*DESC_W-1:0] ep_desc_flat;
  launch_desc_t             ep_desc [CONTEXT_COUNT][EP_DESC_SLOTS];
  logic [63:0] ep_prog [CONTEXT_COUNT][PROG_WORDS];
  logic [CONTEXT_COUNT*PROG_WORDS*64-1:0] ep_prog_flat;
  logic [CONTEXT_COUNT*64-1:0] ep_ctx_gen, ep_arena_gen, ep_reserved, ep_stripe;
  logic [CONTEXT_COUNT*BANK_COUNT*BYTE_AW-1:0] ep_base, ep_bbytes;
  logic [63:0]              epg_ctxgen [CONTEXT_COUNT];
  logic [63:0]              epg_arena  [CONTEXT_COUNT];
  logic [63:0]              epg_res    [CONTEXT_COUNT];
  logic [63:0]              epg_stripe [CONTEXT_COUNT];
  logic [BYTE_AW-1:0]       epg_base   [CONTEXT_COUNT][BANK_COUNT];

  logic [PROG_SLOTS-1:0]  is_ready, is_slot_valid, ident_valid;
  logic [PROG_SLOTS*64-1:0]   ident_pid, ident_ver, ident_epoch;
  logic [PROG_SLOTS*256-1:0]  ident_hash;
  logic         setup_valid, setup_ready;
  logic [63:0]  setup_pid, setup_ver, setup_epoch, setup_slot, setup_entry;
  logic [255:0] setup_hash;
  logic         setup_vme_required;
  // the install identity's slot byte ADDRESS (install_service reports the
  // residency address; launch_ctl joins identity AND address)
  logic [PROG_SLOTS*64-1:0] ident_addr;
  // C048 native-gate facts presented per program slot
  logic                           native_mode;
  logic [PROG_SLOTS-1:0]          slot_pol_active, slot_rng_active, slot_is_vme;
  logic [CONTEXT_COUNT-1:0]       ctx_native_vme, ctx_native_class, ctx_slot_valid;
  logic [CONTEXT_COUNT-1:0]       native_launch_held;
  logic [CONTEXT_COUNT-1:0][PROG_SLOT_W-1:0] ctx_slot;
  logic [CONTEXT_COUNT-1:0]       lc_ctx_program_valid, lc_setup_ready;
  logic [CONTEXT_COUNT*64-1:0]    lc_ctx_program_id, lc_ctx_program_version;
  logic [CONTEXT_COUNT*32-1:0]    lc_ctx_program_epoch;
  logic [CONTEXT_COUNT*64-1:0]    lc_ctx_program_slot, lc_ctx_program_text_base;

  logic [CONTEXT_COUNT-1:0] ctx_accepted, program_ready, a0_valid, entry_valid;
  logic [31:0]              a0_data;
  logic [CONTEXT_COUNT*32-1:0] entry_pc_flat;
  logic [CONTEXT_COUNT-1:0] pending_launch, advance_gen, core_drained;
  logic [CONTEXT_COUNT*16-1:0] core_gen_flat;
  logic         exec_inc, exec_dec;
  logic [7:0]   exec_pid;
  logic [31:0]  exec_epoch;

  logic         placement_valid, placement_ready, placement_reject;
  logic [31:0]  placement_ctx;
  mfe_frame_t   placement_frame;
  logic         bind_valid, bind_ready;
  mfe_binding_t bind_data;
  logic         win_valid, win_ready, win_reject;
  logic [31:0]  win_ctx;
  logic [15:0]  win_gen;
  window_t      win_data [WINDOW_COUNT];
  logic         alloc_valid, alloc_ready, alloc_reject;
  event_key_t   alloc_key;
  logic [1:0]   alloc_kind;
  word_t        alloc_producer, alloc_future;
  logic [31:0]  d_dir [CONTEXT_COUNT][DESC_SLOTS];
  logic [31:0]  d_bid [CONTEXT_COUNT][DESC_SLOTS];
  logic [31:0]  d_bgen [CONTEXT_COUNT][DESC_SLOTS];
  logic [31:0]  d_boff [CONTEXT_COUNT][DESC_SLOTS];
  logic [31:0]  d_loff [CONTEXT_COUNT][DESC_SLOTS];
  logic [31:0]  d_bytes [CONTEXT_COUNT][DESC_SLOTS];
  event_key_t   d_wev [CONTEXT_COUNT][DESC_SLOTS];
  logic         comp_valid;
  c033_event_pkg::completion_t comp;
  logic         inv_err;
  logic [63:0]  launch_count;

  // Core-side model of the patched SCore: per-Context generation steps ONLY
  // on advanceGen, and only while that Context is drained.

  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ep_ctx_gen[c*64 +: 64]     = epg_ctxgen[c];
      ep_arena_gen[c*64 +: 64]   = epg_arena[c];
      ep_reserved[c*64 +: 64]    = epg_res[c];
      ep_stripe[c*64 +: 64]      = epg_stripe[c];
      for (int b = 0; b < BANK_COUNT; b++) begin
        ep_base[(c*BANK_COUNT + b)*BYTE_AW +: BYTE_AW]   = epg_base[c][b];
        ep_bbytes[(c*BANK_COUNT + b)*BYTE_AW +: BYTE_AW] = {BYTE_AW{1'b0}};
      end
      for (int k = 0; k < EP_DESC_SLOTS; k++) begin
        ep_desc_flat[(c*EP_DESC_SLOTS + k)*DESC_W +: DESC_W] = ep_desc[c][k];
      end
      for (int w = 0; w < PROG_WORDS; w++) begin
        ep_prog_flat[(c*PROG_WORDS + w)*64 +: 64] = ep_prog[c][w];
      end
    end
  end

  launch_ctl #(
    .CONTEXT_COUNT(CONTEXT_COUNT), .DESC_SLOTS(DESC_SLOTS), .EP_DESC_SLOTS(EP_DESC_SLOTS),
    .WINDOW_COUNT(WINDOW_COUNT), .PROG_SLOTS(PROG_SLOTS), .SETUP_SLOTS(SETUP_SLOTS),
    .SLOT_BYTES(4096), .TILE_ID(TILE_ID)
  ) dut (
    .clk, .rst_n,
    .ep_ctx_accepted_i(ep_accepted), .ep_ctx_cancelled_i(ep_cancelled),
    .ep_launch_closed_i(ep_closed), .ep_ctx_owner_i(ep_owner),
    .ep_launch_desc_flat_i(ep_desc_flat), .ep_launch_program_flat_i(ep_prog_flat),
    .ep_place_valid_i(ep_place_valid),
    .ep_place_ctx_generation_i(ep_ctx_gen), .ep_place_arena_generation_i(ep_arena_gen),
    .ep_place_bank_base_i(ep_base), .ep_place_bank_bytes_i(ep_bbytes),
    .ep_place_reserved_bytes_i(ep_reserved), .ep_place_stripe_bytes_i(ep_stripe),
    .is_ready_i(is_ready), .is_slot_valid_i(is_slot_valid),
    .ident_valid_i(ident_valid), .ident_pid_i(ident_pid), .ident_ver_i(ident_ver),
    .ident_hash_i(ident_hash), .ident_epoch_i(ident_epoch),
    .setup_valid_i(setup_valid), .setup_ready_i(setup_ready),
    .setup_program_id_i(setup_pid), .setup_version_i(setup_ver),
    .setup_package_hash_i(setup_hash), .setup_program_epoch_i(setup_epoch),
    .setup_slot_i(setup_slot), .setup_entry_pc_i(setup_entry),
    .setup_vme_required_i(setup_vme_required),
    .setup_text_base_i(setup_slot),
    .ident_addr_i(ident_addr),
    .native_mode_i(native_mode),
    .slot_policy_active_i(slot_pol_active), .slot_range_active_i(slot_rng_active),
    .slot_is_vme_i(slot_is_vme),
    .ctx_program_valid_o(lc_ctx_program_valid),
    .ctx_program_id_o(lc_ctx_program_id), .ctx_program_version_o(lc_ctx_program_version),
    .ctx_program_epoch_o(lc_ctx_program_epoch),
    .ctx_program_slot_o(lc_ctx_program_slot), .ctx_program_text_base_o(lc_ctx_program_text_base),
    .ctx_native_vme_o(ctx_native_vme), .ctx_native_class_o(ctx_native_class),
    .ctx_slot_valid_o(ctx_slot_valid), .ctx_slot_o(ctx_slot),
    .native_launch_held_o(native_launch_held),
    .launch_setup_ready_o(lc_setup_ready),
    .ctx_accepted_o(ctx_accepted), .program_ready_o(program_ready),
    .launch_a0_valid_o(a0_valid), .launch_a0_o(a0_data),
    .entry_start_valid_o(entry_valid), .entry_start_pc_o(entry_pc_flat),
    .pending_launch_o(pending_launch), .advance_gen_o(advance_gen),
    .core_backend_drained_i(core_drained), .core_ctx_generation_flat_i(core_gen_flat),
    .core_generation_flat_o(),
    .exec_ref_inc_o(exec_inc), .exec_ref_dec_o(exec_dec),
    .exec_ref_prog_id_o(exec_pid), .exec_ref_epoch_o(exec_epoch),
    .placement_valid_o(placement_valid), .placement_ready_i(placement_ready),
    .placement_reject_i(placement_reject),
    .placement_context_o(placement_ctx), .placement_o(placement_frame),
    .bind_valid_o(bind_valid), .bind_ready_i(bind_ready), .bind_o(bind_data),
    .win_valid_o(win_valid), .win_ready_i(win_ready), .win_reject_i(win_reject),
    .win_context_o(win_ctx), .win_generation_o(win_gen), .win_windows_o(win_data),
    .alloc_valid_o(alloc_valid), .alloc_ready_i(alloc_ready), .alloc_reject_i(alloc_reject),
    .alloc_key_o(alloc_key), .alloc_kind_o(alloc_kind),
    .alloc_producer_o(alloc_producer), .alloc_future_o(alloc_future),
    .desc_dir_in_o(d_dir), .desc_binding_id_o(d_bid), .desc_binding_gen_o(d_bgen),
    .desc_binding_off_o(d_boff), .desc_local_off_o(d_loff), .desc_bytes_o(d_bytes),
    .wait_events_o(d_wev),
    .mfe_term_valid_i(1'b0), .mfe_term_ready_i(1'b0), .mfe_term_txn_i(32'd0),
    .mfe_desc_fire_i(1'b0), .mfe_desc_txn_i(32'd0), .mfe_desc_dir_in_i(1'b0),
    .mfe_desc_binding_id_i(32'd0), .mfe_desc_binding_generation_i(32'd0),
    .mfe_desc_binding_offset_i(32'd0), .mfe_desc_local_offset_i(32'd0),
    .mfe_desc_bytes_i(32'd0),
    .comp_valid_o(comp_valid), .comp_ready_i(1'b0), .comp_o(comp),
    .mfe_term_final_i(2'd0), .mfe_term_err_i(4'd0),
    .invariant_error_o(inv_err), .launch_count_o(launch_count)
  );

  // the REAL exec_ref guard (its only stimulus here is the pulse pair)
  logic        is_fault;
  logic [63:0] is_fault_code;
  install_service u_is (
    .clk, .rst_n,
    .setup_valid_i(1'b0), .setup_ready_o(),
    .setup_program_id_i(64'd0), .setup_version_i(64'd0), .setup_package_hash_i(256'd0),
    .setup_program_epoch_i(64'd0), .setup_slot_i(64'd0), .setup_text_base_i(64'd0),
    .setup_text_len_i(64'd0), .setup_text_digest_i(256'd0),
    .g2t_valid_i(1'b0), .g2t_ready_o(), .g2t_word_i(64'd0),
    .t2g_valid_o(), .t2g_ready_i(1'b0), .t2g_word_o(),
    .ack_handle_valid_o(), .ack_handle_o(),
    .ins_valid_o(), .ins_ready_i(1'b0), .ins_addr_o(), .ins_data_o(), .ins_be_o(),
    .ins_prog_id_o(), .ins_epoch_o(), .ins_rsp_valid_i(1'b0), .ins_rsp_ready_o(),
    .ins_rsp_code_i(3'd0), .ins_rsp_prog_id_i(8'd0), .ins_rsp_epoch_i(32'd0),
    .exec_ref_inc_i(exec_inc), .exec_ref_dec_i(exec_dec),
    .exec_ref_prog_id_i(exec_pid), .exec_ref_epoch_i(exec_epoch),
    .fetch_addr_i(32'd0), .fetch_allow_o(),
    .state_o(), .resident_o(), .ready_o(), .slot_valid_o(),
    .fault_o(is_fault), .fault_seen_o(), .fault_code_o(is_fault_code),
    .read_req_count_o(), .resp_bytes_o(), .ins_beats_o(), .install_count_o(),
    .warm_hit_count_o(), .inv_count_o()
  );

  // ------------------------------------------------------------------
  // placement peer (mfe_l1_port): ready iff the port is idle, a refused
  // install pulses a registered reject one cycle later, frames are installed
  // per Context
  // ------------------------------------------------------------------
  logic        pp_idle;
  logic        pp_reject;
  logic        pp_installed [CONTEXT_COUNT];
  mfe_frame_t  pp_frame [CONTEXT_COUNT];
  int          pp_count [CONTEXT_COUNT];
  assign placement_ready = pp_idle;
  assign placement_reject = pp_reject;
  always @(posedge clk) begin
    pp_reject <= 1'b0;
    for (int c = 0; c < CONTEXT_COUNT; c++)
      if (!rst_n || !ep_accepted[c]) begin
        pp_installed[c] <= 1'b0;
        pp_count[c] <= 0;
      end
    if (rst_n && placement_valid) begin
      if (!pp_idle || (placement_ctx >= 32'(CONTEXT_COUNT)) ||
          (placement_frame.valid && (placement_frame.stripe_bytes == 32'd0))) begin
        pp_reject <= 1'b1;
      end else begin
        pp_frame[placement_ctx]     <= placement_frame;
        pp_installed[placement_ctx] <= 1'b1;
        pp_count[placement_ctx]     <= pp_count[placement_ctx] + 1;
      end
    end
  end

  // ------------------------------------------------------------------
  // binding-table peer (mfe_top): ready is a level (held offers wait); an
  // exact re-presentation of a live entry is idempotent; the same key under
  // the same owner with other size/permissions is a fail-closed conflict
  // ------------------------------------------------------------------
  logic         bp_stall;
  logic         bp_installed [BIND_ENTRIES];
  mfe_binding_t bp_entry [BIND_ENTRIES];
  int           bp_free;
  logic         bp_conflict, bp_exact;
  int           bp_n;
  mfe_binding_t bp_log [LOG_MAX];
  int           bp_idem;
  always_comb begin
    bp_free    = -1;
    bp_conflict = 1'b0;
    bp_exact   = 1'b0;
    for (int j = 0; j < BIND_ENTRIES; j++) begin
      if (!bp_installed[j] && (bp_free < 0)) bp_free = j;
      if (bp_installed[j] && (bp_entry[j].id == bind_data.id) &&
          (bp_entry[j].generation == bind_data.generation)) begin
        if ((bp_entry[j].ctx_slot == bind_data.ctx_slot) &&
            (bp_entry[j].ctx_generation == bind_data.ctx_generation) &&
            (bp_entry[j].arena_generation == bind_data.arena_generation)) begin
          if ((bp_entry[j].size == bind_data.size) &&
              (bp_entry[j].readable == bind_data.readable) &&
              (bp_entry[j].writable == bind_data.writable)) bp_exact = 1'b1;
          else bp_conflict = 1'b1;
        end else if (bp_entry[j].ctx_slot == bind_data.ctx_slot) begin
          // same slot, same key, another generation: a refused replay
          bp_conflict = 1'b1;
        end
      end
    end
  end
  assign bind_ready = !bp_stall && !bp_conflict;
  always @(posedge clk) begin
    for (int j = 0; j < BIND_ENTRIES; j++)
      if (!rst_n || (bp_installed[j] && !ep_accepted[int'(bp_entry[j].ctx_slot)]))
        bp_installed[j] <= 1'b0;
    if (rst_n && bind_valid && bind_ready) begin
      if (bp_exact) begin
        bp_idem <= bp_idem + 1;
      end else if (bp_free >= 0) begin
        bp_installed[bp_free] <= 1'b1;
        bp_entry[bp_free]     <= bind_data;
        if (bp_n < LOG_MAX) begin
          bp_log[bp_n] <= bind_data;
          bp_n <= bp_n + 1;
        end
      end
    end
  end

  // ------------------------------------------------------------------
  // window peer (lsu_mslot): always-ready install, registered reject pulse
  // one cycle after a refused install (forced per Context here)
  // ------------------------------------------------------------------
  logic [CONTEXT_COUNT-1:0] wp_force_reject;
  logic        wp_reject;
  logic        wp_installed [CONTEXT_COUNT];
  window_t     wp_win [CONTEXT_COUNT][WINDOW_COUNT];
  int          wp_count [CONTEXT_COUNT];
  int          wp_cx;
  assign win_ready = 1'b1;
  assign win_reject = wp_reject;
  always_comb wp_cx = (win_ctx < 32'(CONTEXT_COUNT)) ? int'(win_ctx) : 0;
  always @(posedge clk) begin
    wp_reject <= 1'b0;
    for (int c = 0; c < CONTEXT_COUNT; c++)
      if (!rst_n || !ep_accepted[c]) begin
        wp_installed[c] <= 1'b0;
        wp_count[c] <= 0;
      end
    if (rst_n && win_valid) begin
      if ((win_ctx >= 32'(CONTEXT_COUNT)) || wp_force_reject[wp_cx] ||
          (win_data[0].size == 32'd0) || (win_data[0].stripe_bytes == 32'd0)) begin
        wp_reject <= 1'b1;
      end else begin
        for (int w = 0; w < WINDOW_COUNT; w++) wp_win[wp_cx][w] <= win_data[w];
        wp_installed[wp_cx] <= 1'b1;
        wp_count[wp_cx]     <= wp_count[wp_cx] + 1;
      end
    end
  end

  // ------------------------------------------------------------------
  // event_table peer: ready == fire (full is a plain stall); reject is a
  // level while the refused offer stands (route / live duplicate name)
  // ------------------------------------------------------------------
  logic                    ap_stall;
  logic [CONTEXT_COUNT-1:0] ap_force_dup;
  logic                    ap_installed [CONTEXT_COUNT][FRONTIER];
  event_key_t              ap_key [CONTEXT_COUNT][FRONTIER];
  int                      ap_count [CONTEXT_COUNT];
  int                      ap_n;
  event_key_t              ap_log [LOG_MAX];
  logic                    ap_route_ok, ap_dup, ap_free_ok;
  int                      ap_bank, ap_free;
  always_comb begin
    ap_route_ok = (alloc_key.ctx.tile_id == TILE_ID) &&
                  (alloc_key.ctx.ctx_slot < 64'(CONTEXT_COUNT));
    ap_bank  = (alloc_key.ctx.ctx_slot < 64'(CONTEXT_COUNT)) ? int'(alloc_key.ctx.ctx_slot) : 0;
    ap_dup   = ap_force_dup[ap_bank];
    ap_free  = -1;
    ap_free_ok = 1'b0;
    for (int f = FRONTIER - 1; f >= 0; f--) begin
      if (ap_installed[ap_bank][f] &&
          (ap_key[ap_bank][f].local_event_id == alloc_key.local_event_id)) ap_dup = 1'b1;
      if (!ap_installed[ap_bank][f]) begin
        ap_free_ok = 1'b1;
        ap_free    = f;
      end
    end
  end
  assign alloc_ready  = alloc_valid && ap_route_ok && !ap_dup && ap_free_ok && !ap_stall;
  assign alloc_reject = alloc_valid && (!ap_route_ok || ap_dup);
  always @(posedge clk) begin
    for (int c = 0; c < CONTEXT_COUNT; c++)
      if (!rst_n || !ep_accepted[c]) begin
        for (int f = 0; f < FRONTIER; f++) ap_installed[c][f] <= 1'b0;
        ap_count[c] <= 0;
      end
    if (rst_n && alloc_valid && alloc_ready) begin
      ap_installed[ap_bank][ap_free] <= 1'b1;
      ap_key[ap_bank][ap_free]       <= alloc_key;
      ap_count[ap_bank]              <= ap_count[ap_bank] + 1;
      if (ap_n < LOG_MAX) begin
        ap_log[ap_n] <= alloc_key;
        ap_n <= ap_n + 1;
      end
    end
  end

  // ------------------------------------------------------------------
  // Core-side model of the patched SCore: the per-Context generation steps
  // ONLY on advanceGen, and the Core asserts on a pulse with live obligations
  // (modeled as a bench failure). core_drained is the scenario's drained view.
  // ------------------------------------------------------------------
  int unsigned core_gen [CONTEXT_COUNT];
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) core_gen_flat[c*16 +: 16] = 16'(core_gen[c]);
  end

  // ------------------------------------------------------------------
  // endpoint model of the Contexts (the DUT inputs are driven from it)
  // ------------------------------------------------------------------
  logic [63:0]  m_gen    [CONTEXT_COUNT];
  logic [63:0]  m_arena  [CONTEXT_COUNT];
  logic [63:0]  m_res    [CONTEXT_COUNT];
  logic [63:0]  m_stripe [CONTEXT_COUNT];
  logic [31:0]  m_base   [CONTEXT_COUNT][BANK_COUNT];
  logic [7:0]   m_pid    [CONTEXT_COUNT];
  logic [63:0]  m_ver    [CONTEXT_COUNT];
  logic [255:0] m_hash   [CONTEXT_COUNT];
  logic [31:0]  m_epoch  [CONTEXT_COUNT];
  logic [31:0]  m_entry  [CONTEXT_COUNT];
  launch_desc_t m_desc   [CONTEXT_COUNT][EP_DESC_SLOTS];
  // program slots: installed identity, readiness, trusted setup entry
  bit           s_used  [PROG_SLOTS];
  bit           s_ready [PROG_SLOTS];
  logic [7:0]   s_pid   [PROG_SLOTS];
  logic [63:0]  s_ver   [PROG_SLOTS];
  logic [255:0] s_hash  [PROG_SLOTS];
  logic [31:0]  s_epoch [PROG_SLOTS];
  logic [63:0]  s_addr  [PROG_SLOTS];
  // this context's program was ATTACH-authenticated as VME (setup beat fact)
  bit           m_vme   [CONTEXT_COUNT];

  int  errors = 0;
  int  checks = 0;

  task automatic chk(input bit cond, input string msg);
    checks++;
    if (!cond) begin
      errors++;
      $display("FAIL: %s (t=%0t)", msg, $time);
    end
  endtask

  task automatic fail_now(input string msg);
    $fatal(1, "C041L_ASSERT tb_launch_ctl_setup: %s (t=%0t)", msg, $time);
  endtask

  task automatic fail_if_errors(input string where);
    if (errors != 0) fail_now($sformatf("%s: %0d failed checks", where, errors));
  endtask

  task automatic wait_cycles(input int n);
    repeat (n) @(negedge clk);
  endtask

  // ---- independent re-derivation of what the DUT must install ----
  // entry k of context c presents a binding iff it is live and the lowest
  // live entry of its exact (binding_id, binding_generation) key
  function automatic bit tb_bind_installs(input int c, input int k);
    bit r;
    r = (m_desc[c][k].bytes != 64'd0);
    for (int j = 0; j < k; j++) begin
      if ((m_desc[c][j].bytes != 64'd0) &&
          (m_desc[c][j].binding_id == m_desc[c][k].binding_id) &&
          (m_desc[c][j].binding_generation == m_desc[c][k].binding_generation)) r = 1'b0;
    end
    return r;
  endfunction

  function automatic bit tb_same_key(input int c, input int j, input int k);
    return (m_desc[c][j].bytes != 64'd0) && (m_desc[c][k].bytes != 64'd0) &&
           (m_desc[c][j].binding_id == m_desc[c][k].binding_id) &&
           (m_desc[c][j].binding_generation == m_desc[c][k].binding_generation);
  endfunction

  function automatic int exp_bind_n(input int c);
    int n;
    n = 0;
    for (int k = 0; k < DESC_SLOTS; k++) begin
      if (tb_bind_installs(c, k)) n++;
    end
    return n;
  endfunction

  function automatic int exp_events(input int c);
    int n;
    n = 0;
    for (int k = 0; k < DESC_SLOTS; k++) begin
      if (m_desc[c][k].bytes != 64'd0) n++;
    end
    return n;
  endfunction

  function automatic mfe_binding_t exp_bind(input int c, input int k);
    mfe_binding_t b;
    logic [31:0]  ext;
    b = '0;
    b.id         = m_desc[c][k].binding_id[31:0];
    b.generation = m_desc[c][k].binding_generation[31:0];
    for (int j = 0; j < DESC_SLOTS; j++) begin
      if (tb_same_key(c, j, k)) begin
        ext = m_desc[c][j].binding_offset[31:0] + m_desc[c][j].bytes[31:0];
        if (ext > b.size) b.size = ext;
        b.readable = b.readable | m_desc[c][j].dir_in;
        b.writable = b.writable | ~m_desc[c][j].dir_in;
      end
    end
    b.ctx_slot        = 32'(c);
    b.ctx_generation  = {16'd0, m_gen[c][15:0]};
    b.arena_generation = m_arena[c][31:0];
    return b;
  endfunction

  function automatic event_key_t exp_key(input int c, input int k);
    event_key_t e;
    e = '0;
    e.ctx.tile_id        = TILE_ID;
    e.ctx.ctx_slot       = 64'(c);
    e.ctx.ctx_generation = m_gen[c];
    e.local_event_id     = 64'(k) + 64'd1;
    e.event_generation   = m_gen[c];
    e.seq                = 64'(k) + 64'd1;
    e.scope              = 2'd0;
    return e;
  endfunction

  function automatic mfe_frame_t exp_frame(input int c);
    mfe_frame_t f;
    f = '0;
    f.valid           = 1'b1;
    f.ctx_generation  = m_gen[c];
    f.arena_generation = m_arena[c];
    f.reserved_bytes  = m_res[c][31:0];
    f.stripe_bytes    = m_stripe[c][31:0];
    for (int b = 0; b < BANK_COUNT; b++) f.spm_base[b] = m_base[c][b];
    return f;
  endfunction

  function automatic window_t exp_win0(input int c);
    window_t w;
    w = '0;
    w.valid            = 1'b1;
    w.readable         = 1'b1;
    w.writable         = 1'b1;
    w.base             = FRAME_CPU_BASE;
    w.size             = m_res[c][31:0];
    w.spm_base         = m_base[c][0];
    w.stripe_bytes     = m_stripe[c][31:0];
    w.arena_generation = m_arena[c][31:0];
    return w;
  endfunction

  // ---- model edits (take effect at the next apply_*; NBA at negedge) ----
  task automatic set_ctx(input int c, input logic [63:0] gen, input logic [63:0] arena,
                         input logic [63:0] res, input logic [63:0] stripe);
    m_gen[c]    = gen;
    m_arena[c]  = arena;
    m_res[c]    = res;
    m_stripe[c] = stripe;
    // distinct per-Context bank bases inside the real placement geometry:
    // ep_place_bank_base_i slices BYTE_AW (17) bits per bank, so a base at
    // or beyond 0x20000 can never survive the wire — the in-bank Context
    // stride 0x2000 keeps every bank offset representable and disjoint
    // (bank b of Context c at c*0x2000 + b*0x100, worst 0x2000+0xF00 < 0x10000)
    for (int b = 0; b < BANK_COUNT; b++) m_base[c][b] = 32'(c) * 32'h0000_2000 + 32'(b) * 32'h100;
  endtask

  task automatic set_desc(input int c, input int k, input bit dir_in, input logic [63:0] id,
                          input logic [63:0] gen, input logic [63:0] boff,
                          input logic [63:0] bytes, input logic [63:0] foff);
    m_desc[c][k]           = '0;
    m_desc[c][k].dir_in            = dir_in;
    m_desc[c][k].binding_id        = id;
    m_desc[c][k].binding_generation = gen;
    m_desc[c][k].binding_offset    = boff;
    m_desc[c][k].bytes             = bytes;
    m_desc[c][k].frame_offset      = foff;
    m_desc[c][k].binding_bytes     = 64'h1000;
    m_desc[c][k].readable          = dir_in;
    m_desc[c][k].writable          = ~dir_in;
  endtask

  task automatic clear_descs(input int c);
    for (int k = 0; k < EP_DESC_SLOTS; k++) m_desc[c][k] = '0;
  endtask

  // ---- drives (NBA at the negedge the scenario is in) ----
  task automatic apply_endpoint();
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      ep_owner[c].ctx.tile_id                <= TILE_ID;
      ep_owner[c].ctx.ctx_slot               <= 64'(c);
      ep_owner[c].ctx.ctx_generation         <= m_gen[c];
      ep_owner[c].task_key.launch_generation <= m_gen[c];
      ep_owner[c].task_key.task_id           <= 64'd441;
      epg_ctxgen[c] <= m_gen[c];
      epg_arena[c]  <= m_arena[c];
      epg_res[c]    <= m_res[c];
      epg_stripe[c] <= m_stripe[c];
      for (int b = 0; b < BANK_COUNT; b++) epg_base[c][b] <= m_base[c][b][BYTE_AW-1:0];
      for (int k = 0; k < EP_DESC_SLOTS; k++) ep_desc[c][k] <= m_desc[c][k];
      ep_prog[c][0] <= {56'd0, m_pid[c]};
      ep_prog[c][1] <= m_ver[c];
      ep_prog[c][2] <= m_hash[c][63:0];
      ep_prog[c][3] <= m_hash[c][127:64];
      ep_prog[c][4] <= m_hash[c][191:128];
      ep_prog[c][5] <= m_hash[c][255:192];
      ep_prog[c][6] <= {32'd0, m_epoch[c]};
    end
  endtask

  task automatic apply_slots();
    for (int s = 0; s < PROG_SLOTS; s++) begin
      is_ready[s]              <= s_used[s] && s_ready[s];
      is_slot_valid[s]         <= s_used[s];
      ident_valid[s]           <= s_used[s] && s_ready[s];
      ident_pid[s*64 +: 64]    <= {56'd0, s_pid[s]};
      ident_ver[s*64 +: 64]    <= s_ver[s];
      ident_hash[s*256 +: 256] <= s_hash[s];
      ident_epoch[s*64 +: 64]  <= {32'd0, s_epoch[s]};
      ident_addr[s*64 +: 64]   <= s_addr[s];
    end
  endtask

  // one trusted setup beat (accepted by install_service in the same cycle);
  // vme_req rides it as the attach-authenticated class fact
  task automatic setup_beat(input logic [7:0] pid, input logic [63:0] ver, input logic [255:0] hash,
                            input logic [31:0] epoch, input logic [63:0] slot, input logic [31:0] entry,
                            input bit vme_req = 1'b0);
    setup_valid <= 1'b1;
    setup_ready <= 1'b1;
    setup_pid   <= {56'd0, pid};
    setup_ver   <= ver;
    setup_hash  <= hash;
    setup_epoch <= {32'd0, epoch};
    setup_slot  <= slot;
    setup_entry <= {32'd0, entry};
    setup_vme_required <= vme_req;
    @(negedge clk);
    setup_valid <= 1'b0;
    setup_ready <= 1'b0;
    setup_vme_required <= 1'b0;
  endtask


  // program of context c lives in slot s (its identity is installed there;
  // ready gates its ident_valid/is_ready) and its trusted setup beat is sent.
  // The endpoint program record epoch (m_epoch) is the SAME epoch the slot
  // identity carries: ident_match compares ep_prog[c][6] against the slot's
  // ident_epoch, so an endpoint record without it never matches. vme=1 marks
  // the beat attach-authenticated as VME (setup_vme_required_i).
  task automatic set_prog(input int c, input int s, input logic [7:0] pid,
                          input logic [31:0] epoch, input logic [31:0] entry, input bit ready,
                          input bit vme = 1'b0);
    m_pid[c]   = pid;
    m_ver[c]   = 64'h3;
    m_hash[c]  = (256'(pid) << 200) | 256'hA5;
    m_epoch[c] = epoch;
    m_entry[c] = entry;
    m_vme[c]   = vme;
    s_used[s]  = 1'b1;
    s_ready[s] = ready;
    s_pid[s]   = pid;
    s_ver[s]   = 64'h3;
    s_hash[s]  = m_hash[c];
    s_epoch[s] = epoch;
    s_addr[s]  = 64'(s) * 64'(SLOT_BYTES);
    setup_beat(pid, 64'h3, m_hash[c], epoch, 64'(s) * 64'(SLOT_BYTES), entry, vme);
  endtask

  task automatic set_slot_ready(input int s, input bit ready);
    s_ready[s] = ready;
    apply_slots();
  endtask

  // ------------------------------------------------------------------
  // Core-side model of the generation step + the cycle counter
  // ------------------------------------------------------------------
  always @(posedge clk) begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      if (rst_n && advance_gen[c]) begin
        if (!core_drained[c]) begin
          fail_now($sformatf("Core assert: advanceGen on Context %0d with live obligations", c));
        end
        core_gen[c] <= core_gen[c] + 1;
      end
    end
  end

  // ------------------------------------------------------------------
  // bookkeeping at the consuming clock edge
  // ------------------------------------------------------------------
  int  entry_n     [CONTEXT_COUNT];
  time entry_cycle [CONTEXT_COUNT];
  int  adv_n       [CONTEXT_COUNT];
  bit  adv_prev    [CONTEXT_COUNT];
  bit  launched_once [CONTEXT_COUNT];
  bit  exp_used [CONTEXT_COUNT][DESC_SLOTS];   // expected binding installs seen
  bit  ev_used  [CONTEXT_COUNT][DESC_SLOTS];   // expected event allocations seen
  int  inc_n, dec_n;
  int  stall_bind_cycles, stall_alloc_cycles, bind_withdraws, alloc_withdraws;
  int  pp_reject_n, wp_reject_n;
  // exec_ref reference model (install_service's rule, counted per identity)
  logic [7:0]  rm_pid [REFLIVE_MAX];
  logic [31:0] rm_ep  [REFLIVE_MAX];
  int          rm_cnt [REFLIVE_MAX];
  // outstanding launches: inc seen, dec not yet seen
  logic [7:0]  ol_pid  [REFLIVE_MAX];
  logic [31:0] ol_ep   [REFLIVE_MAX];
  int          ol_ctx  [REFLIVE_MAX];
  bit          ol_live [REFLIVE_MAX];
  // the offers that were held under backpressure in the previous cycle
  mfe_binding_t pb;
  bit           pb_v;
  event_key_t   pa;
  bit           pa_v;

  task automatic rm_inc(input logic [7:0] pid, input logic [31:0] ep, output bit ok);
    int h;
    int f;
    h = -1;
    f = -1;
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      if ((h < 0) && (rm_cnt[i] != 0) && (rm_pid[i] == pid) && (rm_ep[i] == ep)) h = i;
      if ((f < 0) && (rm_cnt[i] == 0)) f = i;
    end
    ok = 1'b1;
    if (h >= 0) rm_cnt[h] = rm_cnt[h] + 1;
    else if (f >= 0) begin
      rm_cnt[f] = 1; rm_pid[f] = pid; rm_ep[f] = ep;
    end else ok = 1'b0;
  endtask

  task automatic rm_dec(input logic [7:0] pid, input logic [31:0] ep, output bit ok);
    int h;
    h = -1;
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      if ((h < 0) && (rm_cnt[i] != 0) && (rm_pid[i] == pid) && (rm_ep[i] == ep)) h = i;
    end
    ok = (h >= 0);
    if (ok) rm_cnt[h] = rm_cnt[h] - 1;
  endtask

  task automatic ol_push(input int c, input logic [7:0] pid, input logic [31:0] ep);
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      if (!ol_live[i]) begin
        ol_live[i] = 1'b1; ol_ctx[i] = c; ol_pid[i] = pid; ol_ep[i] = ep;
        i = REFLIVE_MAX;
      end
    end
  endtask

  task automatic ol_pop(input logic [7:0] pid, input logic [31:0] ep, output bit ok);
    ok = 1'b0;
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      if (!ok && ol_live[i] && (ol_pid[i] == pid) && (ol_ep[i] == ep)) begin
        ol_live[i] = 1'b0;
        ok = 1'b1;
      end
    end
  endtask

  // ------------------------------------------------------------------
  // Observe the same pre-NBA values as the peers accepting the handshakes.
  // ------------------------------------------------------------------
  always @(posedge clk) begin : mon
    int nent;
    int ec;
    int bc;
    int k;
    int kc;
    int j;
    bit ok;
    nent = 0;
    ec   = 0;
    if (rst_n) begin
      // ---- every offer is exactly the named Context's own data ----
      if (placement_valid) begin
        if (placement_ctx >= 32'(CONTEXT_COUNT)) begin
          fail_now("placement offered for a Context out of range");
        end else if (placement_frame !== exp_frame(int'(placement_ctx))) begin
          fail_now($sformatf("placement offered for Context %0d is not its own endpoint placement",
                             int'(placement_ctx)));
        end
        if (!pp_idle) fail_now("placement offered into a busy mfe_l1_port (it refuses such offers)");
      end
      if (win_valid) begin
        if (win_ctx >= 32'(CONTEXT_COUNT)) begin
          fail_now("window offered for a Context out of range");
        end else begin
          k = int'(win_ctx);
          if ((win_data[0] !== exp_win0(k)) || (win_gen !== m_gen[k][15:0]) ||
              (win_data[0].base !== FRAME_CPU_BASE)) begin
            fail_now($sformatf("window 0 offered for Context %0d is not its own (base a0 mismatch?)", k));
          end
          for (int w = 1; w < WINDOW_COUNT; w++) begin
            if (win_data[w] !== '0) fail_now("windows 1.. must be offered invalid");
          end
        end
      end
      if (bind_valid && bind_ready) begin
        if (bind_data.ctx_slot >= 32'(CONTEXT_COUNT)) begin
          fail_now("binding install names a Context out of range");
        end else begin
          bc = int'(bind_data.ctx_slot);
          ok = 1'b0;
          j  = 0;
          while (!ok && (j < DESC_SLOTS)) begin
            if (tb_bind_installs(bc, j) && !exp_used[bc][j] && (bind_data === exp_bind(bc, j))) begin
              exp_used[bc][j] = 1'b1;
              ok = 1'b1;
            end
            j++;
          end
          if (!ok) begin
            fail_now($sformatf(
              "binding install of Context %0d is not one of its own expected entries (overwritten, foreign or mis-keyed payload)",
              bc));
          end
        end
      end
      if (alloc_valid && alloc_ready) begin
        if (alloc_key.ctx.ctx_slot >= 64'(CONTEXT_COUNT)) begin
          fail_now("allocation names a Context out of range");
        end else begin
          bc = int'(alloc_key.ctx.ctx_slot);
          k  = int'(alloc_key.local_event_id) - 1;
          kc = ((k >= 0) && (k < DESC_SLOTS)) ? k : 0;
          if ((k < 0) || (k >= DESC_SLOTS) || (m_desc[bc][kc].bytes == 64'd0) || ev_used[bc][kc] ||
              (alloc_key !== exp_key(bc, kc)) || (alloc_kind !== 2'd1) ||
              (alloc_producer !== 64'h1_0000_0007) || (alloc_future !== 64'd1)) begin
            fail_now($sformatf("allocation of Context %0d is not the key of its own descriptor %0d", bc, kc));
          end
          ev_used[bc][kc] = 1'b1;
        end
      end

      // ---- the exec_ref pulse pair against entryStart ----
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (entry_valid[c]) begin
          nent++;
          ec = c;
        end
      end
      if (exec_inc && exec_dec) fail_now("exec_ref inc and dec in one cycle (install_service faults)");
      if (nent > 1) fail_now("two entryStart pulses in one cycle");
      if (nent == 1) begin
        if (!exec_inc) begin
          fail_now("entryStart without its exec_ref inc (the reference grant was bypassed)");
        end else if ((exec_pid !== m_pid[ec]) || (exec_epoch !== m_epoch[ec])) begin
          fail_now("the inc identity is not the launching Context's program");
        end
        if (!pp_installed[ec] || (pp_count[ec] != 1) || !wp_installed[ec] || (wp_count[ec] != 1)) begin
          fail_now($sformatf("Context %0d entry before its own placement/window were installed exactly once", ec));
        end
        for (j = 0; j < DESC_SLOTS; j++) begin
          if (tb_bind_installs(ec, j) && !exp_used[ec][j]) begin
            fail_now($sformatf("Context %0d entry before its own binding for descriptor %0d was installed", ec, j));
          end
          if ((m_desc[ec][j].bytes != 64'd0) && !ev_used[ec][j] && !m_vme[ec]) begin
            fail_now($sformatf("Context %0d entry before its own event for descriptor %0d was allocated", ec, j));
          end
        end
        if (!a0_valid[ec] || (a0_data !== FRAME_CPU_BASE) || (wp_win[ec][0].base !== a0_data)) begin
          fail_now("launch a0 must equal window 0 base, both the Frame CPU base");
        end
        if (entry_pc_flat[ec*32 +: 32] !== m_entry[ec]) begin
          fail_now("the entryStart PC is not the trusted setup entry");
        end
        if (core_gen[ec] != int'(m_gen[ec][15:0])) begin
          fail_now($sformatf("Context %0d launched with native generation %0d != endpoint generation %0d",
                             ec, core_gen[ec], m_gen[ec][15:0]));
        end
        entry_n[ec]++;
        entry_cycle[ec] = $time;
        launched_once[ec] = 1'b1;
        ol_push(ec, exec_pid, exec_epoch);
        inc_n++;
      end else if (exec_inc) begin
        fail_now("exec_ref inc without exactly one entryStart");
      end
      if (exec_dec) begin
        rm_dec(exec_pid, exec_epoch, ok);
        if (!ok) fail_now("exec_ref dec without a live reference");
        ol_pop(exec_pid, exec_epoch, ok);
        if (!ok) begin
          fail_now("exec_ref dec whose identity matches no outstanding launch (a lost or renamed dec)");
        end
        dec_n++;
      end
      if (exec_inc) begin
        rm_inc(exec_pid, exec_epoch, ok);
        if (!ok) fail_now("reference table full");
      end
      if (is_fault) fail_now($sformatf("the real install_service raised fault %h", is_fault_code));

      // ---- reuse-edge pulses ----
      for (int c = 0; c < CONTEXT_COUNT; c++) begin
        if (advance_gen[c]) begin
          if (adv_prev[c]) fail_now($sformatf("advanceGen of Context %0d is longer than one cycle", c));
          if (!core_drained[c]) fail_now($sformatf("advanceGen of Context %0d while not drained", c));
          if (!ep_accepted[c]) fail_now($sformatf("advanceGen of Context %0d without an accepted owner", c));
          if (core_gen[c] >= int'(m_gen[c][15:0])) begin
            fail_now($sformatf("advanceGen of Context %0d although the native generation is not behind its target", c));
          end
          adv_n[c]++;
        end
        adv_prev[c] = advance_gen[c];
      end

      // ---- refuses and offers held under backpressure ----
      if (pp_reject) pp_reject_n++;
      if (wp_reject) wp_reject_n++;
      if (pb_v) begin
        if (bind_valid && (bind_data !== pb)) begin
          fail_now("a bind offer held under backpressure changed its payload (competing writer)");
        end
        if (!bind_valid) bind_withdraws++;
        else if (!bind_ready) stall_bind_cycles++;
      end
      pb   = bind_data;
      pb_v = bind_valid && !bind_ready;
      if (pa_v) begin
        if (alloc_valid && (alloc_key !== pa)) begin
          fail_now("an allocation offer held under backpressure changed its payload (competing writer)");
        end
        if (!alloc_valid) alloc_withdraws++;
        else if (!alloc_ready) stall_alloc_cycles++;
      end
      pa   = alloc_key;
      pa_v = alloc_valid && !alloc_ready && !alloc_reject;
    end else begin
      for (int c = 0; c < CONTEXT_COUNT; c++) adv_prev[c] = 1'b0;
      pb_v = 1'b0;
      pa_v = 1'b0;
    end
  end

  // ------------------------------------------------------------------
  // scenario helpers (every drive is an NBA at the negedge the scenario is in)
  // ------------------------------------------------------------------
  // monitor-shared consumption state is cleared with NBAs: a clear landing
  // at the same negedge the monitor consumes an install keeps the monitor's
  // pre-update read deterministic instead of racing a blocking write
  task automatic clear_expect(input int c);
    for (int k = 0; k < DESC_SLOTS; k++) begin
      exp_used[c][k] <= 1'b0;
      ev_used[c][k]  <= 1'b0;
    end
  endtask

  task automatic reset_all();
    rst_n           <= 1'b0;
    ep_accepted     <= '0;
    native_mode      <= 1'b0;
    slot_pol_active  <= '0;
    slot_rng_active  <= '0;
    slot_is_vme      <= '0;
    ep_cancelled    <= '0;
    ep_closed       <= '0;
    ep_place_valid  <= '0;
    setup_valid     <= 1'b0;
    setup_ready     <= 1'b0;
    core_drained    <= '1;
    bp_stall        <= 1'b0;
    ap_stall        <= 1'b0;
    wp_force_reject <= '0;
    ap_force_dup    <= '0;
    pp_idle         <= 1'b1;
    wait_cycles(3);
    // rst_n was low across posedges: every register is reset and the
    // monitors are silent, so the bench state is cleared in place
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      pp_frame[c]      = '0;
      for (int w = 0; w < WINDOW_COUNT; w++) wp_win[c][w] = '0;
      for (int f = 0; f < FRONTIER; f++) begin
        ap_key[c][f]       = '0;
      end
      entry_n[c]       = 0;
      adv_n[c]         = 0;
      adv_prev[c]      = 1'b0;
      launched_once[c] = 1'b0;
      core_gen[c]      = 0;
      set_ctx(c, 64'd0, 64'd0, 64'd0, 64'd0);
      clear_descs(c);
      clear_expect(c);
      m_pid[c]   = '0;
      m_ver[c]   = '0;
      m_hash[c]  = '0;
      m_epoch[c] = '0;
      m_vme[c]  = 1'b0;
      m_entry[c] = '0;
    end
    for (int j = 0; j < BIND_ENTRIES; j++) begin
      bp_entry[j]     = '0;
    end
    for (int i = 0; i < LOG_MAX; i++) begin
      bp_log[i] = '0;
      ap_log[i] = '0;
    end
    bp_n    = 0;
    bp_idem = 0;
    ap_n    = 0;
    for (int s = 0; s < PROG_SLOTS; s++) begin
      s_used[s]  = 1'b0;
      s_addr[s]  = 64'(s) * 64'(SLOT_BYTES);
      s_ready[s] = 1'b0;
      s_pid[s]   = '0;
      s_ver[s]   = '0;
      s_hash[s]  = '0;
      s_epoch[s] = '0;
    end
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      rm_cnt[i]  = 0;
      rm_pid[i]  = '0;
      rm_ep[i]   = '0;
      ol_live[i] = 1'b0;
      ol_ctx[i]  = 0;
    end
    inc_n = 0;
    dec_n = 0;
    stall_bind_cycles = 0;
    stall_alloc_cycles = 0;
    bind_withdraws     = 0;
    alloc_withdraws    = 0;
    pp_reject_n = 0;
    wp_reject_n = 0;
    pb   = '0;
    pa   = '0;
    pb_v = 1'b0;
    pa_v = 1'b0;
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    rst_n <= 1'b1;
    wait_cycles(2);
  endtask

  // the endpoint admits Context c (final committed, launch table closed,
  // Frame valid, RUNNING)
  task automatic admit(input int c);
    ep_accepted[c]    <= 1'b1;
    ep_closed[c]      <= 1'b1;
    ep_place_valid[c] <= 1'b1;
  endtask

  // the endpoint drops Context c before any launch (a compensated ticket):
  // the setup steps it already performed drain/reset with the dead Context,
  // exactly as a retired slot's entries do, so the next ticket of the slot
  // starts from clean peer state and clean expectations
  task automatic cancel_prelaunch(input int c);
    ep_accepted[c]    <= 1'b0;
    ep_closed[c]      <= 1'b0;
    ep_place_valid[c] <= 1'b0;
    clear_expect(c);
  endtask

  // the launched Task of c retires: the endpoint releases that slot's
  // bindings and events (matched RETIRE) and its acceptance falls; the next
  // Task of the slot starts from clean expectations
  task automatic close_ctx(input int c);
    cancel_prelaunch(c);
  endtask

  task automatic wait_entry(input int c, input int n, input int maxc);
    int w;
    w = 0;
    while ((entry_n[c] < n) && (w < maxc)) begin
      @(negedge clk);
      w++;
    end
    chk(entry_n[c] == n,
        $sformatf("Context %0d reached launch %0d within %0d cycles (entry_n=%0d)", c, n, maxc, entry_n[c]));
    fail_if_errors($sformatf("wait_entry(%0d,%0d)", c, n));
  endtask

  task automatic wait_allocs(input int c, input int maxc);
    int w;
    w = 0;
    while ((ap_count[c] < exp_events(c)) && (w < maxc)) begin
      @(negedge clk);
      w++;
    end
    chk(ap_count[c] == exp_events(c),
        $sformatf("Context %0d allocated all its %0d events within %0d cycles (got %0d)",
                  c, exp_events(c), maxc, ap_count[c]));
    fail_if_errors($sformatf("wait_allocs(%0d)", c));
  endtask

  // after a launch: everything installed for c is exactly its own model
  task automatic check_ctx(input int c);
    chk(launched_once[c], $sformatf("Context %0d launched", c));
    chk(ctx_accepted[c], $sformatf("Context %0d ctx_accepted follows the launch", c));
    chk(pp_installed[c] && (pp_count[c] == 1) && (pp_frame[c] === exp_frame(c)),
        $sformatf("Context %0d placement installed once, exactly its endpoint Frame", c));
    chk(wp_installed[c] && (wp_count[c] == 1) && (wp_win[c][0] === exp_win0(c)),
        $sformatf("Context %0d window 0 installed once, base = Frame CPU base", c));
    for (int w = 1; w < WINDOW_COUNT; w++) begin
      chk(wp_win[c][w] === '0, $sformatf("Context %0d window %0d installed invalid", c, w));
    end
    for (int k = 0; k < DESC_SLOTS; k++) begin
      chk((d_dir[c][k] == {31'd0, m_desc[c][k].dir_in}) &&
          (d_bid[c][k] == m_desc[c][k].binding_id[31:0]) &&
          (d_bgen[c][k] == m_desc[c][k].binding_generation[31:0]) &&
          (d_boff[c][k] == m_desc[c][k].binding_offset[31:0]) &&
          (d_loff[c][k] == m_desc[c][k].frame_offset[31:0]) &&
          (d_bytes[c][k] == m_desc[c][k].bytes[31:0]),
          $sformatf("Context %0d captured descriptor %0d exactly", c, k));
      if ((m_desc[c][k].bytes != 64'd0) && !m_vme[c]) begin
        chk(d_wev[c][k] === exp_key(c, k),
            $sformatf("Context %0d wait_events[%0d] is its own allocation key", c, k));
      end
      if (tb_bind_installs(c, k)) begin
        chk(exp_used[c][k], $sformatf("Context %0d binding of descriptor %0d installed", c, k));
      end
    end
  endtask

  // end of a lifecycle set: every reference was released exactly once
  task automatic check_refs_clear(input string where);
    for (int i = 0; i < REFLIVE_MAX; i++) begin
      chk(rm_cnt[i] == 0, $sformatf("%s: reference count of %h/%h is back to zero", where, rm_pid[i], rm_ep[i]));
      chk(!ol_live[i], $sformatf("%s: every launch observed exactly one matching dec", where));
    end
    chk(inc_n == dec_n, $sformatf("%s: %0d incs and %0d decs", where, inc_n, dec_n));
    fail_if_errors(where);
  endtask

  task automatic scenario_done(input string name);
    fail_if_errors($sformatf("scenario %s", name));
    $display("C041L_DONE %s checks=%0d", name, checks);
  endtask

  // the two Contexts of the dual scenarios: distinct Frames, distinct
  // programs, both ready
  task automatic setup_pair(input logic [63:0] pid0, input logic [31:0] ep0, input logic [31:0] en0,
                            input logic [63:0] pid1, input logic [31:0] ep1, input logic [31:0] en1);
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, pid0[7:0], ep0, en0, 1'b1);
    if (DUAL) begin
      set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
      clear_descs(PEER);
      set_desc(PEER, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
      set_prog(PEER, 1, pid1[7:0], ep1, en1, 1'b1);
    end
    apply_endpoint();
    apply_slots();
  endtask

  // ------------------------------------------------------------------
  // S6: single Task, same-Context relaunch, compensated-not-run gap, delayed
  //     drain, fail-closed generation targets (every Context count)
  // ------------------------------------------------------------------
  task automatic s6_relaunch();
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    // same binding key as descriptor 0 under a nonzero binding offset: the
    // ONE install must merge both permissions and the larger extent
    // (64+128 = 192), never install twice
    set_desc(0, 1, 1'b0, 64'd3, 64'd2, 64'd64, 64'd128, 64'd128);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_entry(0, 1, 60);
    check_ctx(0);
    chk((launch_count == 64'd1) && (inc_n == 1) && (dec_n == 0),
        "S6: one launch, one inc at its entry, no dec yet");
    chk(adv_n[0] == 0, "S6: the first Task at generation 0 needs no advance");
    chk(bp_n == 1, "S6: one binding for the two same-key descriptors");
    // the Core runs, then drains before the close (the retire path)
    core_drained[0] <= 1'b0;
    wait_cycles(3);
    core_drained[0] <= 1'b1;
    wait_cycles(1);
    close_ctx(0);
    // the endpoint slot already shows its next ticket's identity while the
    // retired Task's dec is still owed: the dec keeps the launched identity
    m_pid[0]   = 8'h99;
    m_epoch[0] = 32'h999;
    apply_endpoint();
    wait_cycles(3);
    chk(dec_n == 1, "S6: the first Task's dec was emitted once after its close");
    chk(adv_n[0] == 0, "S6: no advance while no next Task requires it");
    // relaunch with a delayed drain: the next ticket is accepted while the
    // Core still reports obligations of the slot
    set_ctx(0, 64'd1, 64'hA1, 64'd2048, 64'd32);
    clear_descs(0);
    set_desc(0, 0, 1'b0, 64'd5, 64'd2, 64'd16, 64'd32, 64'd8);
    set_prog(0, 1, 8'h11, 32'h101, 32'h3000, 1'b1);
    apply_endpoint();
    apply_slots();
    core_drained[0] <= 1'b0;
    wait_cycles(1);
    admit(0);
    wait_allocs(0, 80);
    wait_cycles(6);
    chk((entry_n[0] == 1) && (adv_n[0] == 0),
        "S6: no launch and no advance while the slot is not drained");
    core_drained[0] <= 1'b1;
    wait_entry(0, 2, 20);
    chk(adv_n[0] == 1, "S6: exactly one drained-gated advance for the one-step gap");
    check_ctx(0);
    chk(launch_count == 64'd2, "S6: two launches counted");
    core_drained[0] <= 1'b0;
    wait_cycles(2);
    core_drained[0] <= 1'b1;
    wait_cycles(1);
    close_ctx(0);
    wait_cycles(3);
    check_refs_clear("S6 relaunch");
    // compensated-not-run gap: the endpoint's generation skipped a ticket
    // that never ran; nothing is advanced until an accepted Task needs it
    set_ctx(0, 64'd3, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(2);
    chk(adv_n[0] == 1, "S6: no advance for a skipped generation nobody accepted");
    admit(0);
    wait_entry(0, 3, 40);
    chk(adv_n[0] == 3, "S6: the accepted target two steps ahead took exactly two more pulses");
    check_ctx(0);
    core_drained[0] <= 1'b0;
    wait_cycles(2);
    core_drained[0] <= 1'b1;
    wait_cycles(1);
    close_ctx(0);
    wait_cycles(3);
    check_refs_clear("S6 gap");
    // fail closed: a target outside the native width never launches
    set_ctx(0, 64'h1_0000, 64'hA0, 64'd4096, 64'd64);
    apply_endpoint();
    wait_cycles(1);
    admit(0);
    wait_cycles(30);
    chk(inv_err && (entry_n[0] == 3) && (adv_n[0] == 3),
        "S6: nonrepresentable target -> invariant, no launch, no advance");
    scenario_done("S6_relaunch");
    // fail closed: a target behind the native generation
    reset_all();
    set_ctx(0, 64'd2, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_entry(0, 1, 40);
    chk(adv_n[0] == 2, "S6: a target two steps ahead of a fresh Core takes two pulses");
    check_ctx(0);
    close_ctx(0);
    wait_cycles(3);
    set_ctx(0, 64'd1, 64'hA0, 64'd4096, 64'd64);
    apply_endpoint();
    wait_cycles(1);
    admit(0);
    wait_cycles(30);
    chk(inv_err && (entry_n[0] == 1) && (adv_n[0] == 2),
        "S6: backward target -> invariant, no launch, no advance");
    scenario_done("S6_fail_closed_backward");
  endtask

  // ------------------------------------------------------------------
  // S5: a refuse is consumed by its owner only (every Context count)
  // ------------------------------------------------------------------
  task automatic s5_owner_exact_reject();
    reset_all();
    // window refuse of the refused owner: reported, never installed
    setup_pair(64'h10, 32'h100, 32'h2000, 64'h11, 32'h101, 32'h3000);
    if (DUAL) wp_force_reject[PEER] <= 1'b1;
    else wp_force_reject[0] <= 1'b1;
    wait_cycles(1);
    admit(0);
    if (DUAL) admit(PEER);
    wait_cycles(60);
    chk(inv_err, "S5: a refused window install is reported as an invariant");
    if (DUAL) begin
      chk(wp_count[PEER] == 0, "S5: the refused window was not installed");
      chk((entry_n[PEER] == 0) && !ctx_accepted[PEER],
          "S5: the Context whose window was refused never launches");
      check_ctx(0);
      chk(wp_count[0] == 1, "S5: the other owner's window is unaffected by the refusal");
    end else begin
      chk((wp_count[0] == 0) && (entry_n[0] == 0) && !ctx_accepted[0],
          "S5: the refused window was not installed and its Context never launches");
    end
    scenario_done("S5a_window_reject");

    reset_all();
    // allocation refuse (a level while the refused offer stands) of the
    // FIRST Context: it never installs, the other owner still progresses
    setup_pair(64'h10, 32'h100, 32'h2000, 64'h11, 32'h101, 32'h3000);
    ap_force_dup[0] <= 1'b1;
    wait_cycles(1);
    admit(0);
    if (DUAL) admit(PEER);
    wait_cycles(60);
    chk(inv_err, "S5: a refused allocation is reported as an invariant");
    chk(ap_count[0] == 0, "S5: the refused allocation never installed");
    if (DUAL) begin
      check_ctx(PEER);
      chk(ap_count[PEER] == exp_events(PEER),
          "S5: the other owner's allocations are unaffected by the refusal");
    end
    ap_force_dup[0] <= 1'b0;
    wait_allocs(0, 40);
    wait_entry(0, 1, 40);
    check_ctx(0);
    close_ctx(0);
    if (DUAL) close_ctx(PEER);
    wait_cycles(5);
    check_refs_clear("S5b");
    scenario_done("S5b_alloc_reject");

    reset_all();
    // placement refuse (mfe_l1_port refuses a zero stripe): one registered
    // reject pulse, reported, never installed; the other owner unaffected
    setup_pair(64'h10, 32'h100, 32'h2000, 64'h11, 32'h101, 32'h3000);
    if (DUAL) m_stripe[PEER] = 64'd0;
    else m_stripe[0] = 64'd0;
    apply_endpoint();
    wait_cycles(1);
    admit(0);
    if (DUAL) admit(PEER);
    wait_cycles(60);
    if (DUAL) begin
      chk(inv_err && (pp_reject_n == 1) && (pp_count[PEER] == 0),
          "S5: the refused placement pulsed reject once, was reported, never installed");
      chk((entry_n[PEER] == 0) && !ctx_accepted[PEER],
          "S5: the Context whose placement was refused never launches");
      check_ctx(0);
    end else begin
      chk(inv_err && (pp_reject_n == 1) && (pp_count[0] == 0) && (entry_n[0] == 0) && !ctx_accepted[0],
          "S5: the refused placement pulsed reject once, was reported, never installed, no launch");
    end
    scenario_done("S5c_placement_reject");
  endtask

  // ------------------------------------------------------------------
  // S1: both Contexts admitted on one edge, distinct programs, a busy
  //     placement port, bind/alloc backpressure, simultaneous retire (dual)
  // ------------------------------------------------------------------
  task automatic s1_dual_setup_race();
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd7, 64'd3, 64'd0, 64'd64, 64'd0);
    set_desc(0, 1, 1'b0, 64'd7, 64'd3, 64'd32, 64'd64, 64'd1024);
    set_desc(0, 2, 1'b1, 64'd7, 64'd4, 64'd0, 64'd16, 64'd2048);
    set_desc(0, 3, 1'b1, 64'd9, 64'd3, 64'd0, 64'd0, 64'd0);
    set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
    clear_descs(PEER);
    set_desc(PEER, 0, 1'b1, 64'd7, 64'd3, 64'd0, 64'd64, 64'd0);
    set_desc(PEER, 1, 1'b0, 64'd9, 64'd3, 64'd16, 64'd32, 64'd16);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    set_prog(PEER, 1, 8'h11, 32'h101, 32'h3000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    // one edge: both admitted while the placement port is busy with other
    // work and the binding table / event frontier apply backpressure
    pp_idle  <= 1'b0;
    bp_stall <= 1'b1;
    ap_stall <= 1'b1;
    admit(0);
    admit(PEER);
    wait_cycles(3);
    pp_idle <= 1'b1;
    for (int i = 0; i < 32 && stall_bind_cycles < 3; i++) @(negedge clk);
    bp_stall <= 1'b0;
    for (int i = 0; i < 32 && stall_alloc_cycles < 2; i++) @(negedge clk);
    ap_stall <= 1'b0;
    wait_entry(0, 1, 80);
    wait_entry(PEER, 1, 80);
    wait_cycles(2);
    check_ctx(0);
    check_ctx(PEER);
    chk(launch_count == 64'd2, "S1: two launches counted");
    chk((stall_bind_cycles >= 3) && (stall_alloc_cycles >= 2),
        "S1: offers were really held under backpressure");
    chk((pp_reject_n == 0) && (wp_reject_n == 0) && !inv_err,
        "S1: no refuse and no invariant in the green flow");
    chk((bp_n == exp_bind_n(0) + exp_bind_n(PEER)) && (bp_idem == 0) &&
        (bind_withdraws == 0) && (alloc_withdraws == 0),
        "S1: every expected binding installed exactly once, nothing withdrawn");
    chk((exp_bind_n(0) == 2) && (exp_bind_n(PEER) == 2) && (exp_events(0) == 3) &&
        (exp_events(PEER) == 2), "S1: the model carries the intended tables");
    chk(entry_cycle[PEER] != entry_cycle[0], "S1: one launch grant per cycle");
    // both retire on one edge: two decs over successive cycles, own identities
    close_ctx(0);
    close_ctx(PEER);
    wait_cycles(5);
    chk((dec_n == 2) && (inc_n == 2), "S1: both decs emitted after the simultaneous close");
    check_refs_clear("S1");
    scenario_done("S1_dual_setup_race");
  endtask

  // ------------------------------------------------------------------
  // S2: both Contexts bound to ONE program, both warm on one edge (dual)
  // ------------------------------------------------------------------
  task automatic s2_warm_start_edge();
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
    clear_descs(PEER);
    set_desc(PEER, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    // ONE program for both (shared read-only code), not ready yet
    set_prog(0, 0, 8'h20, 32'h200, 32'h4000, 1'b0);
    set_prog(PEER, 0, 8'h20, 32'h200, 32'h4000, 1'b0);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    admit(PEER);
    wait_allocs(0, 80);
    wait_allocs(PEER, 80);
    wait_cycles(4);
    chk((entry_n[0] == 0) && (entry_n[PEER] == 0), "S2: no launch before the shared program is ready");
    // the identity becomes ready on ONE edge: two warm start candidates
    set_slot_ready(0, 1'b1);
    wait_entry(0, 1, 20);
    wait_entry(PEER, 1, 20);
    chk(entry_cycle[PEER] == (entry_cycle[0] + 10),
        "S2: the two warm starts launch on consecutive cycles, lowest-indexed first");
    chk((inc_n == 2) && (dec_n == 0), "S2: two incs, one per launch");
    check_ctx(0);
    check_ctx(PEER);
    // both retire on one edge: two decs of the SAME identity, one per cycle
    close_ctx(0);
    close_ctx(PEER);
    wait_cycles(5);
    chk(dec_n == 2, "S2: both decs of the shared identity emitted");
    check_refs_clear("S2");
    scenario_done("S2_warm_start_edge");
  endtask

  // ------------------------------------------------------------------
  // S3: a start competing with a retire on one edge, distinct identities
  //     and ages; the retiring slot's endpoint data changes meanwhile (dual)
  // ------------------------------------------------------------------
  task automatic s3_start_vs_retire();
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
    clear_descs(PEER);
    set_desc(PEER, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(PEER, 1, 8'h11, 32'h101, 32'h3000, 1'b0);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    admit(PEER);
    // the older Task runs; the younger one is warm but its program is not ready
    wait_entry(0, 1, 60);
    wait_allocs(PEER, 80);
    wait_cycles(4);
    chk(entry_n[PEER] == 0, "S3: the younger Context waits for its program");
    core_drained[0] <= 1'b0;
    wait_cycles(2);
    // ONE edge: the older Task's drain completes and it retires while the
    // younger program becomes ready (a start competing with a retire)
    core_drained[0] <= 1'b1;
    close_ctx(0);
    set_slot_ready(1, 1'b1);
    // the endpoint slot already shows the retired Context's NEXT ticket
    // (other program, generation 1) while its dec is still owed
    set_ctx(0, 64'd1, 64'hA1, 64'd2048, 64'd32);
    clear_descs(0);
    set_desc(0, 0, 1'b0, 64'd5, 64'd2, 64'd16, 64'd32, 64'd8);
    set_prog(0, 2, 8'h12, 32'h102, 32'h5000, 1'b0);
    apply_endpoint();
    wait_entry(PEER, 1, 20);
    wait_cycles(2);
    chk(dec_n == 1, "S3: the retire's dec followed on its own cycle, after the inc");
    check_ctx(PEER);
    chk(adv_n[0] == 0, "S3: no advance for the retired slot until a next Task is accepted");
    // the retired slot is re-admitted: one catch-up advance, then its launch
    set_slot_ready(2, 1'b1);
    admit(0);
    wait_entry(0, 2, 40);
    chk(adv_n[0] == 1, "S3: exactly one advance for the re-admitted slot");
    check_ctx(0);
    close_ctx(0);
    close_ctx(PEER);
    wait_cycles(5);
    check_refs_clear("S3");
    scenario_done("S3_start_vs_retire");
  endtask

  // ------------------------------------------------------------------
  // S4: cancel of a contender, of an owner holding a stalled offer, and of
  //     a Context whose placement waits for a busy port
  // ------------------------------------------------------------------
  task automatic s4_cancel_withdraw();
    // A: a cancelled CONTENDER never takes the presenter it waits for
    reset_all();
    setup_pair(64'h10, 32'h100, 32'h2000, 64'h11, 32'h101, 32'h3000);
    wait_cycles(1);
    bp_stall <= 1'b1;
    admit(0);
    admit(PEER);
    wait_cycles(5);
    chk(bind_valid && !bind_ready, "S4: Context 0 holds a bind offer under backpressure");
    cancel_prelaunch(PEER);
    wait_cycles(2);
    bp_stall <= 1'b0;
    wait_entry(0, 1, 60);
    chk((entry_n[PEER] == 0) && (inc_n == 1), "S4: the cancelled contender never launched");
    check_ctx(0);
    // the slot comes back with a new generation and other keys: its own data
    set_ctx(PEER, 64'd1, 64'hB1, 64'd2048, 64'd32);
    clear_descs(PEER);
    set_desc(PEER, 0, 1'b1, 64'd21, 64'd7, 64'd0, 64'd64, 64'd0);
    set_prog(PEER, 2, 8'h31, 32'h301, 32'h6000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    chk(adv_n[PEER] == 0, "S4: no advance while the compensated slot has no accepted Task");
    admit(PEER);
    wait_entry(PEER, 1, 40);
    chk(adv_n[PEER] == 1, "S4: the compensated generation is caught up when its next Task is accepted");
    check_ctx(PEER);
    close_ctx(0);
    close_ctx(PEER);
    wait_cycles(5);
    check_refs_clear("S4a");
    scenario_done("S4a_cancel_contender");

    // B: a cancelled OWNER withdraws its stalled offer; nothing stale survives
    reset_all();
    set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
    clear_descs(PEER);
    set_desc(PEER, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(PEER, 1, 8'h11, 32'h101, 32'h3000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    bp_stall <= 1'b1;
    admit(PEER);
    wait_cycles(6);
    chk(bind_valid && !bind_ready, "S4: the owner holds its bind offer under backpressure");
    cancel_prelaunch(PEER);
    wait_cycles(1);
    chk(!bind_valid, "S4: the cancelled owner's offer was withdrawn within a cycle");
    chk(bind_withdraws == 1, "S4: exactly that offer was withdrawn");
    // the other Context takes the port; the stale payload never installs
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    apply_endpoint();
    apply_slots();
    bp_stall <= 1'b0;
    wait_cycles(1);
    admit(0);
    wait_entry(0, 1, 60);
    check_ctx(0);
    chk((entry_n[PEER] == 0) && (bp_n == exp_bind_n(0)) && (bind_withdraws == 1),
        "S4: only the live Context's bindings were installed, nothing else withdrawn");
    close_ctx(0);
    wait_cycles(4);
    check_refs_clear("S4b");
    scenario_done("S4b_cancel_owner");

    // C: a Context whose placement waits for a busy port is cancelled; the
    // held (invisible) offer must not surface later (every Context count)
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h10, 32'h100, 32'h2000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    pp_idle <= 1'b0;
    admit(0);
    wait_cycles(5);
    chk((placement_valid == 1'b0) && (pp_count[0] == 0) && (pp_reject_n == 0),
        "S4: nothing is offered into a busy placement port");
    cancel_prelaunch(0);
    wait_cycles(2);
    pp_idle <= 1'b1;
    wait_cycles(3);
    chk(pp_count[0] == 0, "S4: the cancelled placement never surfaced once the port went idle");
    // re-admitted with a new generation: exactly its own placement installs
    set_ctx(0, 64'd1, 64'hA1, 64'd2048, 64'd32);
    clear_descs(0);
    set_desc(0, 0, 1'b0, 64'd5, 64'd2, 64'd16, 64'd32, 64'd8);
    set_prog(0, 1, 8'h11, 32'h101, 32'h3000, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_entry(0, 1, 40);
    chk((pp_count[0] == 1) && (adv_n[0] == 1),
        "S4: the re-admitted Context installed exactly its own placement after one catch-up advance");
    check_ctx(0);
    close_ctx(0);
    wait_cycles(4);
    check_refs_clear("S4c");
    scenario_done("S4c_cancel_placement_wait");
  endtask

  // ------------------------------------------------------------------
  // S7: trusted setup mirror capacity — an exact replay of an already
  //     mirrored setup beat never consumes another row, so a second distinct
  //     program still fits and enters at its own trusted PC; a conflicting
  //     replay (same identity, other slot address) is the fail-closed
  //     invariant (every Context count)
  // ------------------------------------------------------------------
  task automatic s7_mirror_capacity();
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h40, 32'h400, 32'h0010, 1'b1);
    apply_endpoint();
    apply_slots();
    // exact replays of the same accepted setup beat beyond the mirror depth:
    // each is a no-op, never a fresh row, so the mirror keeps room for the
    // second distinct program
    for (int r = 0; r < SETUP_SLOTS + 1; r++) begin
      setup_beat(8'h40, 64'h3, m_hash[0], 32'h400, 64'd0, 32'h0010);
    end
    wait_cycles(1);
    chk(!inv_err, "S7: an exact replay is a no-op, never an invariant");
    admit(0);
    wait_entry(0, 1, 60);
    check_ctx(0);
    chk(entry_pc_flat[31:0] == 32'h0010, "S7: Context 0 entered at program A's trusted PC");
    if (DUAL) begin
      // the second distinct program still fits beside A and enters at ITS
      // own trusted PC — only possible when the replays consumed no rows
      set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
      clear_descs(PEER);
      set_desc(PEER, 0, 1'b1, 64'd4, 64'd2, 64'd0, 64'd64, 64'd0);
      set_prog(PEER, 1, 8'h41, 32'h401, 32'h1010, 1'b1);
      apply_endpoint();
      apply_slots();
      wait_cycles(1);
      admit(PEER);
      wait_entry(PEER, 1, 60);
      check_ctx(PEER);
      chk(entry_pc_flat[PEER*32 +: 32] == 32'h1010,
          "S7: the second program entered at its own trusted PC (replays consumed no mirror rows)");
      close_ctx(0);
      close_ctx(PEER);
      wait_cycles(5);
      check_refs_clear("S7");
    end else begin
      // one Context: the second program is its relaunch at the next
      // generation, entering at ITS own trusted PC
      close_ctx(0);
      wait_cycles(4);
      set_ctx(0, 64'd1, 64'hA1, 64'd2048, 64'd32);
      clear_descs(0);
      set_desc(0, 0, 1'b0, 64'd4, 64'd2, 64'd16, 64'd32, 64'd8);
      set_prog(0, 1, 8'h41, 32'h401, 32'h1010, 1'b1);
      apply_endpoint();
      apply_slots();
      wait_cycles(1);
      admit(0);
      wait_entry(0, 2, 60);
      check_ctx(0);
      chk(entry_pc_flat[31:0] == 32'h1010,
          "S7: the relaunch entered at the second program's own trusted PC (replays consumed no rows)");
      close_ctx(0);
      wait_cycles(4);
      check_refs_clear("S7");
    end
    scenario_done("S7_mirror_capacity");

    // a replay that conflicts with the mirrored trusted facts (same program
    // identity, other slot byte address) is the fail-closed invariant
    reset_all();
    set_prog(0, 0, 8'h40, 32'h400, 32'h0010, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    chk(!inv_err, "S7: clean setup before the conflicting replay");
    setup_beat(8'h40, 64'h3, m_hash[0], 32'h400, 64'(SLOT_BYTES), 32'h0010);
    wait_cycles(2);
    chk(inv_err, "S7: a conflicting replay (same identity, other slot address) is reported invariant");
    scenario_done("S7_conflicting_replay");
  endtask

  // ------------------------------------------------------------------
  // S8: C048 native launch gate — attach identity vs policy/range joins,
  //     hold-not-fault with a self-recovering late activation, the mover's
  //     class qualification held low while any table is missing, definite
  //     bidirectional class conflicts, same-library scalar pass-through and
  //     trusted-placement fail-closed (every Context count)
  // ------------------------------------------------------------------
  task automatic s8_native_gate();
    // S8a: ATTACHED with NO policy word at all (no first word, nothing
    // staged): held — no entry, no ctx_accepted, no helper events, no
    // invariant — and the mover qualification stays low. A late activation
    // releases both by itself.
    reset_all();
    native_mode <= 1'b1;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h20, 32'h200, 32'h8000, 1'b1, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_cycles(80);
    chk((entry_n[0] == 0) && !ctx_accepted[0] && (ap_count[0] == 0),
        "S8a: an attached-VME launch with no policy at all never enters and allocates no helper events");
    chk(native_launch_held[0] && !ctx_native_class[0] && !inv_err,
        "S8a: the hold is reported, the mover class stays low, and it is not an invariant");
    // the policy lands with the VME class while the sealed range table is
    // STILL missing — the exact half the original dead gate let escape
    // (policy_active=1, class=VME, range=0): the launch must HOLD, take no
    // exec reference, keep the mover unqualified and stay non-fatal
    slot_pol_active <= 3'b001;
    slot_is_vme     <= 3'b001;
    wait_cycles(30);
    chk((entry_n[0] == 0) && !ctx_accepted[0] && (inc_n == 0) && (dec_n == 0),
        "S8a: policy/class live with the range table missing never enters and never takes an exec reference");
    chk(native_launch_held[0] && !ctx_native_class[0] && !inv_err,
        "S8a: the hold stands and the mover class stays low while the range table is missing");
    // the sealed range table lands late: the launch qualifies by itself
    slot_rng_active <= 3'b001;
    wait_entry(0, 1, 40);
    chk(!native_launch_held[0] && ctx_native_class[0] && ctx_slot_valid[0] &&
        (int'(ctx_slot[0]) == 0) && ctx_native_vme[0],
        "S8a: the grant ended the hold and captured the resolved slot's live VME class");
    check_ctx(0);
    close_ctx(0);
    wait_cycles(4);
    check_refs_clear("S8a");
    scenario_done("S8a_attach_no_policy_hold");

    // S8a2 (independent reset flow): the sealed range table lands FIRST and
    // the policy stream is still missing — the other half of the same gate:
    // nothing but an active policy with the VME class ever releases a
    // required-VME launch
    reset_all();
    native_mode <= 1'b1;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h28, 32'h208, 32'h8800, 1'b1, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    slot_rng_active <= 3'b001;
    wait_cycles(40);
    chk((entry_n[0] == 0) && !ctx_accepted[0] && (inc_n == 0) &&
        native_launch_held[0] && !ctx_native_class[0] && !inv_err,
        "S8a2: the range table alone releases neither the gate nor the mover class");
    slot_pol_active <= 3'b001;
    slot_is_vme     <= 3'b001;
    wait_entry(0, 1, 40);
    check_ctx(0);
    close_ctx(0);
    wait_cycles(4);
    check_refs_clear("S8a2");
    scenario_done("S8a2_range_only_hold");

    // S8b: ATTACHED while the policy is already active with a NON-VME class:
    // a definite trusted-facts conflict — fail-closed invariant, never a hold
    reset_all();
    native_mode     <= 1'b1;
    slot_pol_active <= 3'b001;
    slot_is_vme     <= 3'b000;
    slot_rng_active <= 3'b001;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h21, 32'h201, 32'h8100, 1'b1, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_cycles(60);
    chk(inv_err && (entry_n[0] == 0) && !ctx_accepted[0] && !native_launch_held[0],
        "S8b: attached + active non-VME policy class is the fail-closed invariant, not a hold");
    scenario_done("S8b_class_conflict_attached");

    // S8b2: UNATTACHED while the same slot's policy is already active WITH
    // the VME class: the disagreement in the other direction — also a
    // definite conflict, never a mover launch off the policy table alone
    reset_all();
    native_mode     <= 1'b1;
    slot_pol_active <= 3'b001;
    slot_is_vme     <= 3'b001;
    slot_rng_active <= 3'b001;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h27, 32'h207, 32'h8700, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_cycles(60);
    chk(inv_err && (entry_n[0] == 0) && !ctx_accepted[0] && !ctx_native_class[0],
        "S8b2: unattached + active VME policy class is the fail-closed invariant in the other direction");
    scenario_done("S8b2_class_conflict_unattached");

    // S8b3: the HELD -> definite-conflict TRANSITION (S8b starts with the
    // policy already active; this case reaches the conflict from a hold): a
    // non-VME policy activates while the launch is already held. The
    // sticky HELD bit is NOT cleared by the conflict branch — it only
    // records that the Task waited; the launch-setup invariant (fatal=2)
    // is the authoritative terminal reason and the entry never fires.
    reset_all();
    native_mode <= 1'b1;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h29, 32'h209, 32'h8900, 1'b1, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_cycles(20);
    chk(native_launch_held[0] && (entry_n[0] == 0) && !inv_err,
        "S8b3: the Task is first held waiting for its tables");
    slot_pol_active <= 3'b001;
    slot_is_vme     <= 3'b000;
    wait_cycles(30);
    chk(inv_err && (entry_n[0] == 0) && !ctx_accepted[0],
        "S8b3: a non-VME policy activating during the hold is the fail-closed invariant");
    chk(native_launch_held[0],
        "S8b3: the sticky HELD survives the transition and is historical only — the invariant is authoritative");
    chk((inc_n == 0) && (dec_n == 0), "S8b3: no exec reference was ever taken");
    scenario_done("S8b3_held_to_class_conflict");

    // S8c: an unattached scalar/RVV launch of the same library is never
    // gated — no attach bit, no policy, no range — even with live VME facts
    // on OTHER slots; and with native_mode low the whole gate is inert
    reset_all();
    native_mode     <= 1'b0;
    slot_pol_active <= 3'b110;
    slot_rng_active <= 3'b110;
    slot_is_vme     <= 3'b110;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h22, 32'h202, 32'h8200, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    admit(0);
    wait_entry(0, 1, 60);
    chk(!ctx_native_vme[0] && !ctx_native_class[0] && !native_launch_held[0] && !inv_err,
        "S8c: an unattached scalar launch is never gated and never mover-qualified");
    check_ctx(0);
    close_ctx(0);
    wait_cycles(4);
    check_refs_clear("S8c");
    scenario_done("S8c_scalar_ungated");

    // S8d (dual): one Context's held VME launch never blocks the other
    // Context's unattached scalar launch; the held one recovers on its own
    if (DUAL) begin
      reset_all();
      native_mode <= 1'b1;
      set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
      clear_descs(0);
      set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
      set_prog(0, 0, 8'h23, 32'h203, 32'h8300, 1'b1);
      set_ctx(PEER, 64'd0, 64'hB0, 64'd2048, 64'd32);
      clear_descs(PEER);
      set_desc(PEER, 0, 1'b1, 64'd4, 64'd2, 64'd0, 64'd64, 64'd0);
      set_prog(PEER, 1, 8'h24, 32'h204, 32'h8400, 1'b1, 1'b1);
      apply_endpoint();
      apply_slots();
      wait_cycles(1);
      admit(0);
      admit(PEER);
      wait_entry(0, 1, 60);
      wait_cycles(40);
      chk((entry_n[PEER] == 0) && native_launch_held[PEER] && !ctx_native_class[PEER] &&
          !native_launch_held[0] && !inv_err,
          "S8d: one Context's held VME launch never blocks the other's scalar launch");
      close_ctx(0);
      // policy/class land first; the delayed range table keeps the hold
      slot_pol_active <= 3'b010;
      slot_is_vme     <= 3'b010;
      wait_cycles(20);
      chk((entry_n[PEER] == 0) && native_launch_held[PEER] && !ctx_native_class[PEER] &&
          !inv_err,
          "S8d: policy/class live with the range table still missing keeps the hold and the mover low");
      slot_rng_active <= 3'b010;
      wait_entry(PEER, 1, 40);
      chk(ctx_slot_valid[PEER] && (int'(ctx_slot[PEER]) == 1) && ctx_native_vme[PEER] &&
          ctx_native_class[PEER],
          "S8d: the held Context launched on its own slot once activation completed");
      check_ctx(PEER);
      close_ctx(PEER);
      wait_cycles(4);
      check_refs_clear("S8d");
      scenario_done("S8d_dual_hold_scalar_pass");
    end

    // S8e: the trusted placement is part of the join — a ready identity
    // reporting another address never launches and never borrows another
    // slot's policy/class
    reset_all();
    native_mode     <= 1'b1;
    slot_pol_active <= 3'b001;
    slot_rng_active <= 3'b001;
    slot_is_vme     <= 3'b001;
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    clear_descs(0);
    set_desc(0, 0, 1'b1, 64'd3, 64'd2, 64'd0, 64'd128, 64'd0);
    set_prog(0, 0, 8'h25, 32'h205, 32'h8500, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    s_addr[0] = 64'(SLOT_BYTES);
    apply_slots();
    admit(0);
    wait_cycles(60);
    chk(inv_err && (entry_n[0] == 0) && !ctx_accepted[0] && !ctx_native_class[0],
        "S8e: a ready identity off the trusted placement is the fail-closed invariant");
    scenario_done("S8e_placement_mismatch");

    // S8f: a replay of the same identity with a flipped attach bit is the
    // mirror invariant (the attach fact is trusted setup data)
    reset_all();
    set_ctx(0, 64'd0, 64'hA0, 64'd4096, 64'd64);
    set_prog(0, 0, 8'h26, 32'h206, 32'h8600, 1'b1, 1'b1);
    apply_endpoint();
    apply_slots();
    wait_cycles(1);
    chk(!inv_err, "S8f: clean attach before the conflicting replay");
    setup_beat(8'h26, 64'h3, m_hash[0], 32'h206, 64'd0, 32'h8600);
    wait_cycles(2);
    chk(inv_err, "S8f: an attach-bit replay conflict is reported invariant");
    scenario_done("S8f_attach_replay_conflict");
  endtask
  initial begin
    s6_relaunch();
    s5_owner_exact_reject();
    s7_mirror_capacity();
    s8_native_gate();
    if (DUAL) begin
      s1_dual_setup_race();
      s2_warm_start_edge();
      s3_start_vs_retire();
      s4_cancel_withdraw();
    end
    fail_if_errors("end of bench");
    $display("C041L_PASS tb_launch_ctl_setup contexts=%0d checks=%0d", CONTEXT_COUNT, checks);
    $finish;
  end

  initial begin
    #3000000;
    $fatal(1, "C041L_ASSERT tb_launch_ctl_setup watchdog: no progress");
    $finish;
  end
endmodule
