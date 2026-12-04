// C032: MFE direct-move engine against the real C023 MemoryService peer AND
// the real shared L1.
//
// External leg: every byte, response and terminal closure comes from the host
// Python service (c032_mfe_peer.py) over the FIFO endpoint given by
// +SERVICE=<path>. Transport delays below affect delivery timing only.
//
// Local leg: no lpeek and no shadow array. The engine's local port drives the
// real mfe_l1_port -> lsu_mslot -> l1_bank chain (the only bank instance),
// and the bench observes every local byte through scalar LSU loads of a
// window that aliases the Frame placement (same per-bank SPM base and stripe),
// or seeds local bytes with scalar LSU stores that the MFE must then carry to
// its external write. A bench-only interposer on the engine's local port can
// withhold request acceptance, hold the adapter's response and inject stale
// responses; it never alters a byte.
//
// What the bench proves:
//   * inbound bytes: real external response -> real local write -> scalar LSU
//     load equality, including multi-segment transactions at LINE_BYTES
//     boundaries;
//   * outbound bytes: scalar LSU store -> real local read -> external write
//     payload equality, and those external bytes read back into another
//     local range and compared through scalar LSU loads;
//   * leg ordering: an external write is accepted only after its local read
//     completed with exactly those bytes; an inbound wire TERMINAL_ACK fires
//     only after its local write completed and is never even offered while
//     that write is outstanding;
//   * permission/range/binding/kind authorize faults settle FAULTED with a
//     code and ZERO external and ZERO local requests;
//   * cancel: on an accepted write leg settles COMPLETED with the effect
//     readable from the destination binding, and issues no further write
//     after the mark; before any write leg is accepted settles ISOLATED with
//     zero writes; a cancelled inbound step absorbs its late response; a
//     local leg stalled before acceptance is retracted (inbound absorbed,
//     outbound never issued); an already ACCEPTED local read/write runs to
//     its real completion, the cancelled inbound write stays visible
//     (physical partial visibility) and the transaction settles ISOLATED;
//     same-edge cancel+local completion produces exactly one terminal;
//   * local port: request stable under withheld acceptance, adapter response
//     stable while its consumption is held, stale responses (never issued,
//     duplicate) counted and never applied, one response per accepted request;
//   * a descriptor whose Context/arena generation is not its entry's owner
//     authorizes nothing (zero requests); a placement that moved under a live
//     entry still faults on the local leg without a bank side effect; the
//     previous Task's matched retire releases its entries and the relaunched
//     generation installs its own and moves real bytes without any reset;
//   * never-written local bytes are uninitialized for the scalar LSU and for
//     an MFE outbound read until the scalar LSU writes them;
//   * bank contention: an MFE write accepted behind scalar stores to the same
//     bank completes with both byte ranges intact while the other Context
//     runs; at C1 the contender is the MFE's own Context;
//   * duplicate terminal / release-without-ACK / duplicate release /
//     terminal-after-release are refused with distinct codes (injected on a
//     standalone tracker instance);
//   * poison refuses new starts until a quiescent reset, and a reset while a
//     transaction is live is refused without clearing anything;
//   * the ledgers close: one TERMINAL_ACK per accepted request obligation,
//     zero stale external responses, zero refused engine commands, one
//     response per accepted local request, every scalar and MFE bank
//     reference released, service drained.
`timescale 1ns/1ps
module tb_mfe_top;
  import c029_params_pkg::*;
  import c031_lsu_pkg::cache_response_t;
  import c031_lsu_pkg::completion_t;
  import c031_lsu_pkg::mfe_frame_t;
  import c031_lsu_pkg::request_t;
  import c031_lsu_pkg::spm_request_t;
  import c031_lsu_pkg::spm_response_t;
  import c031_lsu_pkg::window_t;
  import c032_mfe_pkg::*;

  // The harness injects -GCONTEXT_COUNT=N (C1/C2). The MFE engine itself has
  // no Context dimension; the shared L1 has, and Context PEER runs the scalar
  // contender traffic (at C1 it is the MFE's own Context).
  parameter int unsigned CONTEXT_COUNT = C2_CONTEXTS;
  localparam int unsigned PEER = (CONTEXT_COUNT > 1) ? 1 : 0;

  // One Frame placement, aliased by a scalar window: Frame byte `off` lives in
  // bank off/STRIPE at SPM_BASE + off%STRIPE, and scalar address
  // WIN_BASE + off names the same physical byte.
  localparam int unsigned FRAME_BYTES = 1024;   // Frame-local arena bytes (mfe_top LOCAL_BYTES)
  localparam int unsigned STRIPE = LINE_BYTES;  // one bank per stripe
  localparam int unsigned SPM_BASE = SYSTEM_RESERVED_BYTES;
  localparam logic [31:0] WIN_BASE = 32'h1000;
  localparam logic [31:0] MFE_CTX = 32'd0;      // every descriptor's Context slot
  localparam logic [63:0] LIVE_CGEN = 64'd1, LIVE_ARENA = 64'd99;
  localparam logic [15:0] LSU_GEN = 16'd7;
  localparam logic [1:0] L_COMPLETED = c031_lsu_pkg::COMPLETED, L_FAULTED = c031_lsu_pkg::FAULTED;
  localparam logic [3:0] L_ERR_NONE = c031_lsu_pkg::ERR_NONE,
                         L_ERR_UNINIT = c031_lsu_pkg::ERR_UNINITIALIZED;

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  // ---- engine side ----
  logic desc_valid = 0, desc_ready;
  mfe_desc_t desc;
  logic bind_valid = 0, bind_ready;
  mfe_binding_t bindin;

  // owner-keyed binding table: the per-Task release pulse (the endpoint's
  // matched RETIRE) and the table's observability
  localparam int unsigned TABLE = 4;  // mfe_top BINDINGS
  logic rel_valid = 0;
  mfe_binding_owner_t rel_owner;
  logic [TABLE-1:0] bind_live;
  logic bind_conflict;
  logic [63:0] bind_released, bind_refused;
  logic cancel_valid = 0;
  logic [31:0] cancel_txn = 0;
  logic isolation_failed = 0, quiescent_reset = 0, poisoned;
  logic term_valid, term_ready = 1;
  mfe_terminal_t term;
  logic mem_valid, mem_ready, mr_valid = 0, mr_ready, ack_valid, ack_ready;
  mfe_mem_req_t mem;
  mfe_mem_rsp_t mr;
  mfe_term_ack_t ack;
  logic lreq_valid, lreq_ready, lrsp_valid, lrsp_ready;
  mfe_local_req_t lreq;
  mfe_local_rsp_t lrsp;
  logic [$clog2(MFE_INFLIGHT+1)-1:0] outstanding;
  logic [63:0] sent_c, rsps_c, acks_c, absorbed_c, stale_c;
  logic [63:0] lsent_c, lrsps_c, lstale_c, lfault_c, lretr_c;
  logic [63:0] trk_terminals, trk_stale_cancel, trk_refused;
  logic [3:0] dut_err;
  logic dut_inv;

  // ---- bench-only interposer on the engine's local port ----
  // req_stall withholds acceptance; rsp_hold holds the adapter's response
  // away from the engine; inject_* presents one stale response. The real
  // adapter sits behind all three and sees a protocol-clean channel.
  logic          port_req_valid, port_req_ready, port_rsp_valid, port_rsp_ready;
  mfe_local_req_t port_req;
  mfe_local_rsp_t port_rsp;
  logic          req_stall = 0, rsp_hold = 0, inject_valid = 0;
  mfe_local_rsp_t inject_rsp;
  assign port_req_valid = lreq_valid && !req_stall;
  assign port_req = lreq;
  assign lreq_ready = port_req_ready && !req_stall;
  assign lrsp_valid = inject_valid || (port_rsp_valid && !rsp_hold);
  assign lrsp = inject_valid ? inject_rsp : port_rsp;
  assign port_rsp_ready = lrsp_ready && !rsp_hold && !inject_valid;

  mfe_top #(.LOCAL_BYTES(FRAME_BYTES), .BINDINGS(TABLE)) dut (
    .clk, .rst_n,
    .desc_valid_i(desc_valid), .desc_ready_o(desc_ready), .desc_i(desc),
    .bind_valid_i(bind_valid), .bind_ready_o(bind_ready), .bind_i(bindin),
    .rel_valid_i(rel_valid), .rel_i(rel_owner),
    .cancel_valid_i(cancel_valid), .cancel_txn_i(cancel_txn),
    .isolation_failed_i(isolation_failed), .quiescent_reset_i(quiescent_reset),
    .poisoned_o(poisoned),
    .term_valid_o(term_valid), .term_ready_i(term_ready), .term_o(term),
    .mem_req_valid_o(mem_valid), .mem_req_ready_i(mem_ready), .mem_req_o(mem),
    .mem_rsp_valid_i(mr_valid), .mem_rsp_ready_o(mr_ready), .mem_rsp_i(mr),
    .term_ack_valid_o(ack_valid), .term_ack_ready_i(ack_ready), .term_ack_o(ack),
    .local_req_valid_o(lreq_valid), .local_req_ready_i(lreq_ready), .local_req_o(lreq),
    .local_rsp_valid_i(lrsp_valid), .local_rsp_ready_o(lrsp_ready), .local_rsp_i(lrsp),
    .outstanding_o(outstanding),
    .sent_o(sent_c), .rsps_o(rsps_c), .acks_o(acks_c), .absorbed_o(absorbed_c),
    .stale_rsp_o(stale_c),
    .local_sent_o(lsent_c), .local_rsps_o(lrsps_c), .local_stale_o(lstale_c),
    .local_fault_o(lfault_c), .local_retracted_o(lretr_c),
    .tracker_terminals_o(trk_terminals), .tracker_stale_cancel_o(trk_stale_cancel),
    .tracker_refused_o(trk_refused),
    .bind_live_o(bind_live), .bind_conflict_o(bind_conflict),
    .bind_released_o(bind_released), .bind_release_refused_o(bind_refused),
    .err_code_o(dut_err), .invariant_error_o(dut_inv)
  );

  // ---- the real shared L1: lsu_mslot owns the only l1_bank; mfe_l1_port is
  // the engine's second SPM requester on it ----
  logic [CONTEXT_COUNT-1:0] lsu_valid, lsu_ready, lsu_rsp_valid;
  logic [CONTEXT_COUNT-1:0] lsu_rsp_ready = '1;
  request_t lsu_req [CONTEXT_COUNT];
  completion_t lsu_rsp [CONTEXT_COUNT];
  window_t lsu_windows [SLOT_COUNT];
  logic lsu_cfg_valid = 0, lsu_cfg_ready, lsu_cfg_reject;
  logic [31:0] lsu_cfg_ctx = 0;
  logic [15:0] lsu_cfg_gen = LSU_GEN;
  logic [CONTEXT_COUNT-1:0] cr_valid, cs_ready;
  logic [15:0] lsu_cancel_gen [CONTEXT_COUNT];
  cache_response_t cache_rsp_in [CONTEXT_COUNT];
  logic [31:0] lsu_outstanding [CONTEXT_COUNT];
  logic [63:0] lsu_accepted [CONTEXT_COUNT], lsu_terminal [CONTEXT_COUNT];
  logic [63:0] lsu_wait_bank [CONTEXT_COUNT], lsu_wait_mshr [CONTEXT_COUNT];
  logic [63:0] lsu_stale [CONTEXT_COUNT];
  logic [63:0] spm_acc [CONTEXT_COUNT], spm_term [CONTEXT_COUNT];
  logic [BANK_COUNT-1:0] bank_busy;
  logic lsu_inv;
  logic [$clog2(PROFILE_COUNT)-1:0] bank_profile;
  logic profile_ack, profile_reject;
  spm_request_t spm_req [CONTEXT_COUNT];
  spm_response_t spm_rsp [CONTEXT_COUNT];
  // No scalar cancel, no cached window and no cache data traffic in this
  // bench: the cache side of lsu_mslot is tied off explicitly.
  always_comb begin
    for (int c = 0; c < CONTEXT_COUNT; c++) begin
      lsu_cancel_gen[c] = '0;
      cache_rsp_in[c] = '0;
    end
  end

  lsu_mslot #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_lsu (
    .clk, .rst_n,
    .req_valid_i(lsu_valid), .req_ready_o(lsu_ready), .req_i(lsu_req),
    .rsp_valid_o(lsu_rsp_valid), .rsp_ready_i(lsu_rsp_ready), .rsp_o(lsu_rsp),
    .cancel_i('0), .cancel_generation_i(lsu_cancel_gen),
    .config_valid_i(lsu_cfg_valid), .config_ready_o(lsu_cfg_ready),
    .config_reject_o(lsu_cfg_reject),
    .config_context_i(lsu_cfg_ctx), .config_generation_i(lsu_cfg_gen),
    .config_windows_i(lsu_windows),
    .issue_enable_i(1'b1), .cp_i('0), .cp_o(), .cache_quiescent_i(1'b1),
    .profile_valid_i(1'b0), .profile_index_i('0), .profile_generation_i('0),
    .profile_ack_o(profile_ack), .profile_reject_o(profile_reject),
    .bank_profile_o(bank_profile),
    .cache_req_valid_o(cr_valid), .cache_req_ready_i('0), .cache_req_o(),
    .cache_rsp_valid_i('0), .cache_rsp_ready_o(cs_ready), .cache_rsp_i(cache_rsp_in),
    .outstanding_o(lsu_outstanding), .accepted_o(lsu_accepted), .terminal_o(lsu_terminal),
    .wait_bank_o(lsu_wait_bank), .wait_mshr_o(lsu_wait_mshr), .stale_o(lsu_stale),
    .spm_req_i(spm_req), .spm_rsp_o(spm_rsp),
    .vec_req_valid_i('0), .vec_req_ready_o(), .vec_req_i(),
    .vec_rsp_valid_o(), .vec_rsp_ready_i('0), .vec_rsp_o(),
    .vec_accepted_o(), .vec_terminal_o(), .vec_fault_o(), .vec_busy_o(),
    .inv_valid_i('0), .inv_ready_o(), .inv_bank_i('0), .inv_addr_i('0), .inv_len_i('0),
    .inv_ack_o(), .inv_rej_o(), .inv_rej_code_o(),
    .spm_accepted_o(spm_acc), .spm_terminal_o(spm_term),
    .bank_busy_o(bank_busy), .invariant_error_o(lsu_inv)
  );

  logic placement_valid = 0, placement_ready, placement_reject;
  mfe_frame_t placement = '0;
  logic [63:0] port_acc, port_term, port_fault, port_stale;
  logic port_inv;

  mfe_l1_port #(.CONTEXT_COUNT(CONTEXT_COUNT)) u_port (
    .clk, .rst_n,
    .local_req_valid_i(port_req_valid), .local_req_ready_o(port_req_ready),
    .local_req_i(port_req),
    .local_rsp_valid_o(port_rsp_valid), .local_rsp_ready_i(port_rsp_ready),
    .local_rsp_o(port_rsp),
    .placement_valid_i(placement_valid), .placement_ready_o(placement_ready),
    .placement_reject_o(placement_reject),
    .placement_context_i(MFE_CTX), .placement_i(placement),
    .spm_req_o(spm_req), .spm_rsp_i(spm_rsp),
    .accepted_o(port_acc), .terminal_o(port_term), .fault_o(port_fault),
    .stale_o(port_stale), .invariant_error_o(port_inv)
  );

  // Standalone tracker: the bench injects protocol violations here that the
  // engine itself must never produce (the dut's refused count stays zero).
  localparam int unsigned T2 = MFE_INFLIGHT;
  logic t2_alloc_valid = 0, t2_alloc_ready;
  logic [31:0] t2_alloc_txn = 0;
  logic [$clog2(T2)-1:0] t2_alloc_slot;
  logic t2_obligate_valid = 0, t2_ack_valid = 0, t2_settle_valid = 0, t2_release_valid = 0;
  logic [$clog2(T2)-1:0] t2_slot = 0;
  logic [1:0] t2_settle_final = MFE_COMPLETED;
  logic t2_term_valid, t2_quiescent_reset = 0;
  logic [31:0] t2_term_txn;
  logic [1:0] t2_term_final;
  logic [3:0] t2_term_err, t2_err;
  logic [T2-1:0] t2_free, t2_live, t2_marked, t2_settled, t2_acks_open;
  logic t2_poisoned, t2_inv;
  logic [63:0] t2_terminals, t2_stale_cancel, t2_refused;

  transfer_cancel_tracker #(.ENTRIES(T2)) trk2 (
    .clk, .rst_n,
    .alloc_ready_o(t2_alloc_ready), .alloc_valid_i(t2_alloc_valid),
    .alloc_txn_i(t2_alloc_txn), .alloc_slot_o(t2_alloc_slot),
    .cancel_valid_i(1'b0), .cancel_txn_i(32'd0),
    .obligate_valid_i(t2_obligate_valid), .obligate_slot_i(t2_slot),
    .ack_valid_i(t2_ack_valid), .ack_slot_i(t2_slot),
    .settle_valid_i(t2_settle_valid), .settle_slot_i(t2_slot),
    .settle_final_i(t2_settle_final), .settle_err_i(ERR_NONE),
    .release_valid_i(t2_release_valid), .release_slot_i(t2_slot),
    .term_valid_o(t2_term_valid), .term_ready_i(1'b1),
    .term_txn_o(t2_term_txn), .term_final_o(t2_term_final), .term_err_o(t2_term_err),
    .free_o(t2_free), .live_o(t2_live), .marked_o(t2_marked),
    .settled_o(t2_settled), .acks_open_o(t2_acks_open),
    .poisoned_o(t2_poisoned), .isolation_failed_i(1'b0),
    .quiescent_reset_i(t2_quiescent_reset),
    .err_code_o(t2_err), .invariant_error_o(t2_inv),
    .terminals_o(t2_terminals), .stale_cancel_o(t2_stale_cancel), .refused_o(t2_refused)
  );

  int checks = 0, cycles = 0, issued_count = 0;
  logic [1:0] final_exp [1024];
  logic [3:0] err_exp [1024];
  mfe_terminal_t last_terminal;
  logic got_term [1024], issued [1024];
  int term_count [1024];
  task automatic require(input logic ok, input string why);
    checks++;
    if (ok !== 1'b1) $fatal(1, "C032_ASSERT tb_mfe_top %s cycle=%0d", why, cycles);
  endtask

  // ---- per-wire-segment ledger (indexed by the engine's wire txn id) ----
  // Every leg handshake of a segment is stamped with the cycle it fired on,
  // so leg ordering is checked on observed handshakes, never on state.
  int lreq_cycle [1024], lrsp_cycle [1024];
  logic lwr [1024], lok [1024], ewr [1024], e_seen [1024], mem_acked [1024], p_seen [1024];
  mfe_local_rsp_t lrsp_seen [1024];
  logic [31:0] p_ctx [1024], p_cgen [1024], p_arena [1024];
  int l_open;                 // wire id of the accepted local request awaiting its response
  logic contend_watch = 0;    // the next local request must enter behind scalar traffic
  int mon_t, mon_sq;

  mfe_mem_req_t held_mem;
  mfe_term_ack_t held_ack;
  mfe_terminal_t held_lt;
  mfe_local_req_t lreq_snapshot;
  mfe_local_rsp_t port_held_v;
  logic mem_held = 0, ack_held = 0, lt_held = 0, lreq_held = 0, port_held = 0;
  logic cancelled_offer = 0;
  logic [31:0] retract_parent = 0, retract_wire = 0, withdrawn_wire = 0;

  // ---- scalar LSU driver state (the same bank bytes through lsu_mslot) ----
  completion_t lsu_got [CONTEXT_COUNT][4096];
  logic [1:0] lsu_exp_final [CONTEXT_COUNT][4096];
  logic [3:0] lsu_exp_err [CONTEXT_COUNT][4096];
  logic lsu_want [CONTEXT_COUNT][4096], lsu_seen [CONTEXT_COUNT][4096];
  int lsu_seq = 0;

  // Provenance tuples the bench issued descriptors with.
  logic [31:0] prov_cgen [8], prov_arena [8];
  int prov_n = 0;
  function automatic logic prov_known(input logic [31:0] cgen, input logic [31:0] arena);
    prov_known = 1'b0;
    for (int k = 0; k < 8; k++)
      if (k < prov_n && prov_cgen[k] == cgen && prov_arena[k] == arena) prov_known = 1'b1;
  endfunction

  // Exactly the segment's bytes, zero padded beyond the length.
  function automatic logic [LINE_BYTES*8-1:0] seg_mask(
      input logic [LINE_BYTES*8-1:0] data, input logic [31:0] len);
    logic [LINE_BYTES*8-1:0] m;
    m = '0;
    for (int unsigned b = 0; b < LINE_BYTES; b++)
      if (b < len) m[b*8 +: 8] = data[b*8 +: 8];
    return m;
  endfunction

  always @(posedge clk) begin
    cycles++;
    if (rst_n) begin
      require(!dut_inv && !lsu_inv && !port_inv, "live invariants");
      require(trk_refused == 64'd0, "engine never refuses a tracker command");
      require(trk_stale_cancel == 64'd0 && t2_stale_cancel == 64'd0,
              "every cancel matched a live transaction");
      if (mem_held && mem_valid) require(mem == held_mem, "MEM_REQ stable under backpressure");
      if (ack_held) require(ack_valid && ack == held_ack, "TERMINAL_ACK stable under backpressure");
      if (lt_held) require(term_valid && term == held_lt, "local terminal stable under backpressure");
      mem_held = mem_valid && !mem_ready; held_mem = mem;
      ack_held = ack_valid && !ack_ready; held_ack = ack;
      lt_held = term_valid && !term_ready; held_lt = term;
      if (lreq_held) begin
        if (lreq_valid)
          require(lreq == lreq_snapshot, "local payload stable while presented");
        else begin
          require(cancelled_offer && lreq_snapshot.txn_id == retract_wire,
                  "only the explicitly cancelled, unaccepted offer may withdraw");
          withdrawn_wire = lreq_snapshot.txn_id;
        end
      end
      if (!lreq_valid || lreq_ready) cancelled_offer = 0;
      if (cancel_valid && cancel_txn == retract_parent && lreq_valid && !lreq_ready &&
          lreq.txn_id == retract_wire) cancelled_offer = 1;
      lreq_held = lreq_valid && !lreq_ready; lreq_snapshot = lreq;
      if (port_held) require(port_rsp_valid && port_rsp == port_held_v,
                             "adapter response stable while its consumption is held");
      port_held = rsp_hold && port_rsp_valid; port_held_v = port_rsp;
      if (term_valid && term_ready) begin
        require(term.txn_id < 32'd1024, "terminal txn range");
        require(!got_term[term.txn_id], "exactly one terminal per transaction");
        require(term.final_state == final_exp[term.txn_id] &&
                term.error == err_exp[term.txn_id], "real terminal class and error");
        got_term[term.txn_id] = 1;
        last_terminal = term;
        term_count[term.txn_id]++;
      end

      // Scalar completions: exactly one per accepted scalar request, with
      // the class the real bank bytes imply.
      for (int c = 0; c < CONTEXT_COUNT; c++)
        if (lsu_rsp_valid[c] && lsu_rsp_ready[c]) begin
          mon_sq = int'(lsu_rsp[c].owner.owner_op_seq);
          require(mon_sq >= 0 && mon_sq < 4096, "scalar request sequence range");
          require(lsu_want[c][mon_sq] && !lsu_seen[c][mon_sq],
                  "exactly one completion per scalar request");
          require(lsu_rsp[c].owner.ctx_slot == 32'(c) &&
                  lsu_rsp[c].owner.ctx_generation == LSU_GEN, "scalar completion Context identity");
          require(lsu_rsp[c].final_state == lsu_exp_final[c][mon_sq] &&
                  lsu_rsp[c].error == lsu_exp_err[c][mon_sq], "real scalar terminal class and error");
          if (lsu_rsp[c].write || lsu_rsp[c].final_state != L_COMPLETED)
            require(lsu_rsp[c].data == 32'd0, "stores and faults complete without data bytes");
          lsu_seen[c][mon_sq] = 1;
          lsu_got[c][mon_sq] = lsu_rsp[c];
        end

      // Local leg accepted: at most one outstanding, bounded, inside the
      // Frame, and carrying the provenance of a real descriptor.
      if (lreq_valid && lreq_ready) begin
        mon_t = int'(lreq.txn_id);
        require(mon_t > 0 && mon_t < 1024, "wire segment id range");
        require(lreq_cycle[mon_t] == 0, "one local request per wire segment");
        require(lreq.length != 32'd0 && lreq.length <= 32'(LINE_BYTES), "bounded local segment length");
        require(lreq.local_offset + lreq.length <= 32'(FRAME_BYTES), "local segment inside the Frame");
        require(lreq.ctx_slot == MFE_CTX &&
                prov_known(lreq.ctx_generation, lreq.arena_generation),
                "local request carries a real descriptor provenance");
        require(l_open == 0, "at most one accepted local request outstanding");
        if (p_seen[mon_t])
          require(p_ctx[mon_t] == lreq.ctx_slot && p_cgen[mon_t] == lreq.ctx_generation &&
                  p_arena[mon_t] == lreq.arena_generation,
                  "both legs of a wire segment carry one provenance");
        else begin
          p_seen[mon_t] = 1;
          p_ctx[mon_t] = lreq.ctx_slot;
          p_cgen[mon_t] = lreq.ctx_generation;
          p_arena[mon_t] = lreq.arena_generation;
        end
        if (!lreq.write) require(lreq.data == '0, "a local read carries no payload");
        lreq_cycle[mon_t] = cycles;
        lwr[mon_t] = lreq.write;
        l_open = mon_t;
        if (contend_watch) begin
          require(lsu_outstanding[PEER] != 0,
                  "the MFE local write entered the LSU behind scalar stores to the same bank");
          contend_watch = 0;
        end
      end
      // Local response consumed by the engine (only the real outstanding
      // request's response is ledgered; an injected one is not).
      if (lrsp_valid && lrsp_ready && l_open != 0 && int'(lrsp.txn_id) == l_open) begin
        if (lrsp.status != 4'd0) require(lrsp.data == '0, "a faulted local response carries no bytes");
        lrsp_cycle[l_open] = cycles;
        lok[l_open] = (lrsp.status == 4'd0);
        lrsp_seen[l_open] = lrsp;
        l_open = 0;
      end

      // External leg accepted.
      if (mem_valid && mem_ready) begin
        mon_t = int'(mem.txn_id);
        require(mon_t > 0 && mon_t < 1024, "wire segment id range");
        require(!e_seen[mon_t], "one external request per wire segment");
        e_seen[mon_t] = 1;
        ewr[mon_t] = mem.write;
        if (p_seen[mon_t])
          require(p_ctx[mon_t] == mem.ctx_slot && p_cgen[mon_t] == mem.ctx_generation &&
                  p_arena[mon_t] == mem.arena_generation,
                  "both legs of a wire segment carry one provenance");
        else begin
          p_seen[mon_t] = 1;
          p_ctx[mon_t] = mem.ctx_slot;
          p_cgen[mon_t] = mem.ctx_generation;
          p_arena[mon_t] = mem.arena_generation;
        end
        if (mem.write) begin
          require(lrsp_cycle[mon_t] != 0 && !lwr[mon_t] && lok[mon_t],
                  "outbound external write only after its real local read completed");
          require(mem.payload == seg_mask(lrsp_seen[mon_t].data, mem.length),
                  "outbound payload is exactly the bytes the bank returned");
        end else
          require(lreq_cycle[mon_t] == 0, "an inbound segment reads externally before its local leg");
      end
      // Wire TERMINAL_ACK fired.
      if (ack_valid && ack_ready) begin
        mon_t = int'(ack.txn_id);
        require(mon_t > 0 && mon_t < 1024, "wire segment id range");
        require(e_seen[mon_t] && !mem_acked[mon_t], "exactly one TERMINAL_ACK per accepted request");
        mem_acked[mon_t] = 1;
        if (!ewr[mon_t]) begin
          if (ack.final_state == MFE_COMPLETED)
            require(lwr[mon_t] && lok[mon_t] && lrsp_cycle[mon_t] != 0,
                    "inbound TERMINAL_ACK only after its real local write completed");
          else if (ack.final_state == MFE_ISOLATED)
            require(lreq_cycle[mon_t] == 0, "an absorbed inbound leg never touches the local port");
          else
            require(!lok[mon_t], "a faulted inbound leg completed no local write");
        end
      end
      // While a local write is outstanding its wire ACK is not even offered.
      if (l_open != 0 && lwr[l_open])
        require(!(ack_valid && int'(ack.txn_id) == l_open),
                "no TERMINAL_ACK is offered while the local write is outstanding");
    end
  end

  // Python C023 peer: synchronous calls at real external handshakes only.
  integer request_file, response_file, scan_status;
  string endpoint;
  logic deliver = 1, request_enable = 1, fault_next = 0, ack_enable = 1;
  // Release the second of two queued responses, withholding the first.
  logic younger_only = 0;
  logic [31:0] service_status, service_vis;
  logic [LINE_BYTES*8-1:0] service_data;
  mfe_mem_rsp_t queued [8];
  int qhead = 0, qtail = 0, qcount = 0, sent = 0, acked = 0;
  int seg_off [64], seg_len [64];
  logic seg_wr [64];
  logic request_allow = 0;
  // Captured external write (bench-selected) for the LSU-store cross-check.
  logic lsu_capture = 0;
  int lsu_wire = 0;
  logic [LINE_BYTES*8-1:0] lsu_payload;
  string lsu_hex;
  always @(negedge clk) request_allow = cycles % 7 != 0 && request_enable;
  always_comb mem_ready = request_allow;
  assign ack_ready = ack_enable;

  always @(posedge clk) begin
    if (!rst_n) begin
      qhead = 0; qtail = 0; qcount = 0; mr_valid <= 0; mr <= '0;
    end else begin
      if (mem_valid && mem_ready) begin
        require(mem.slice_id == 32'd0 && mem.slice_count == 32'd1, "single-slice request");
        require(mem.length != 32'd0 && mem.length <= 32'(LINE_BYTES), "bounded segment length");
        require(mem.ctx_slot == MFE_CTX && mem.scope_epoch == 32'd77 &&
                prov_known(mem.ctx_generation, mem.arena_generation),
                "external request retains full provenance");
        if (mem.write) begin
          $fdisplay(request_file, "W %h %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id,
            mem.binding_generation, mem.binding_offset, mem.length,
            mem.ctx_slot, mem.ctx_generation, mem.arena_generation, mem.scope_epoch,
            mem.payload);
          $fflush(request_file);
          scan_status = $fscanf(response_file, "%h %h", service_status, service_vis);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService write accepted");
          require(service_vis == 32'd2, "write visibility is HBM-persisted");
          service_data = '0;
          if (lsu_capture) begin
            lsu_wire = int'(mem.txn_id);
            lsu_payload = mem.payload;
            lsu_hex = "";
            // ascending byte order: the service transcript's own hex order
            for (int b = 0; b < LINE_BYTES; b++)
              lsu_hex = {lsu_hex, $sformatf("%02x", mem.payload[b*8 +: 8])};
          end
        end else begin
          $fdisplay(request_file, "R %h %h %h %h %h %h %h %h %h %h %h",
            mem.txn_id, mem.slice_id, mem.slice_count, mem.binding_id,
            mem.binding_generation, mem.binding_offset, mem.length,
            mem.ctx_slot, mem.ctx_generation, mem.arena_generation, mem.scope_epoch);
          $fflush(request_file);
          scan_status = $fscanf(response_file, "%h %h", service_status, service_data);
          require(scan_status == 2 && service_status == 32'd0, "real MemoryService read accepted");
          service_vis = 32'd0;
        end
        queued[qtail] = '{txn_id: mem.txn_id, slice_id: 32'd0,
          binding_generation: mem.binding_generation, status: service_status,
          data: service_data};
        qtail = (qtail + 1) % 8; qcount++;
        seg_off[sent] = int'(mem.binding_offset);
        seg_len[sent] = int'(mem.length);
        seg_wr[sent] = mem.write;
        sent++;
      end
      if (mr_valid && mr_ready) mr_valid <= 0;
      else if (!mr_valid && deliver && qcount > (younger_only ? 1 : 0)) begin
        mfe_mem_rsp_t next_rsp;
        if (younger_only) begin
          qtail = (qtail + $size(queued) - 1) % $size(queued);
          next_rsp = queued[qtail];
        end else begin
          next_rsp = queued[qhead];
          qhead = (qhead + 1) % $size(queued);
        end
        if (fault_next) begin
          next_rsp.status = 32'd1;
          fault_next = 0;
        end
        mr <= next_rsp; mr_valid <= 1; qcount--;
      end
      if (ack_valid && ack_ready) begin
        $fdisplay(request_file, "T %h %h %h %h", ack.txn_id, ack.slice_id,
                  ack.slice_count, {30'd0, ack.final_state});
        $fflush(request_file);
        scan_status = $fscanf(response_file, "%h", service_status);
        require(scan_status == 1 && service_status == 32'd0, "real MemoryService terminal closed");
        acked++;
      end
    end
  end

  // ---- real shared L1 setup and scalar access ----
  task automatic lsu_configure(input int c);
    @(negedge clk);
    for (int s = 0; s < SLOT_COUNT; s++) lsu_windows[s] = '0;
    // Same per-bank SPM base and stripe as the Frame placement: scalar
    // address WIN_BASE + off IS Frame byte off.
    lsu_windows[0] = '{valid: 1'b1, readable: 1'b1, writable: 1'b1, cached: 1'b0,
      base: WIN_BASE, size: 32'd4096, spm_base: 32'(SPM_BASE), stripe_bytes: 32'(STRIPE),
      binding_id: '0, binding_generation: '0, binding_offset: '0, arena_generation: '0,
      scope_epoch: '0};
    lsu_cfg_ctx = 32'(c); lsu_cfg_gen = LSU_GEN; lsu_cfg_valid = 1;
    #1;
    require(lsu_cfg_ready, "scalar window install accepted");
    @(posedge clk);
    @(negedge clk); lsu_cfg_valid = 1'b0;
    require(!lsu_cfg_reject, "scalar window installed while the Context has no records");
  endtask

  task automatic place(input logic [63:0] cgen, input logic [63:0] arena);
    int bound;
    @(negedge clk);
    placement = '0;
    placement.valid = 1'b1;
    placement.ctx_generation = cgen;
    placement.arena_generation = arena;
    placement.reserved_bytes = 32'(FRAME_BYTES);
    placement.stripe_bytes = 32'(STRIPE);
    for (int b = 0; b < BANK_COUNT; b++) placement.spm_base[b] = 32'(SPM_BASE);
    placement_valid = 1;
    bound = 0;
    #1;
    while (!placement_ready && bound < 5000) begin @(negedge clk); #1; bound++; end
    require(placement_ready, "frame placement accepted while the local port is idle");
    @(posedge clk);
    @(negedge clk); placement_valid = 1'b0;
    require(!placement_reject, "frame placement installed");
  endtask

  task automatic lsu_expect(input int c, input logic [1:0] fin, input logic [3:0] err);
    lsu_exp_final[c][lsu_seq] = fin;
    lsu_exp_err[c][lsu_seq] = err;
  endtask

  // Present one scalar access until accepted (drive at negedge, settle #1
  // before the first poll, drop at the next negedge).
  task automatic lsu_send(input int c, input logic wr, input int off, input logic [31:0] data);
    int bound;
    @(negedge clk);
    lsu_req[c] = '{owner: '{ctx_slot: 32'(c), ctx_generation: LSU_GEN,
                            owner_op_seq: 32'(lsu_seq), subop_id: 8'd0},
                  pc: 32'd0, address: WIN_BASE + 32'(off), data: data, rd: 5'd0,
                  byte_count: 3'd4, write: wr, unsigned_load: 1'b0, float_reg: 1'b0,
                  fence: 1'b0};
    lsu_want[c][lsu_seq] = 1;
    lsu_valid[c] = 1;
    bound = 0;
    #1;
    while (!lsu_ready[c] && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(lsu_ready[c], "bounded scalar LSU acceptance");
    @(posedge clk);
    @(negedge clk); lsu_valid[c] = 1'b0;
    lsu_seq++;
  endtask

  task automatic lsu_wait(input int c, input int seq, output logic [31:0] word);
    int bound;
    bound = 0;
    while (!lsu_seen[c][seq] && bound < 4000) begin @(negedge clk); #1; bound++; end
    require(lsu_seen[c][seq], "bounded scalar LSU completion");
    word = lsu_got[c][seq].data;
  endtask

  // One 4-byte scalar load at Frame byte offset `off`; `fin` is the class the
  // real bank bytes must produce (L_FAULTED for never-written bytes).
  task automatic lsu_load(input int c, input int off, input logic [1:0] fin,
                          output logic [31:0] word);
    int seq;
    lsu_expect(c, fin, (fin == L_COMPLETED) ? L_ERR_NONE : L_ERR_UNINIT);
    seq = lsu_seq;
    lsu_send(c, 1'b0, off, 32'd0);
    lsu_wait(c, seq, word);
  endtask

  task automatic lsu_store(input int c, input int off, input logic [31:0] word);
    int seq;
    logic [31:0] unused;
    lsu_expect(c, L_COMPLETED, L_ERR_NONE);
    seq = lsu_seq;
    lsu_send(c, 1'b1, off, word);
    lsu_wait(c, seq, unused);
  endtask

  function automatic logic [31:0] seed_word(input int off, input int salt);
    logic [31:0] w;
    for (int b = 0; b < 4; b++)
      w[b*8 +: 8] = 8'((off + b) * 17 + ((off + b) / 64) * 13 + 3 + salt);
    return w;
  endfunction

  // Bench-chosen scalar store patterns (the external side never sees a
  // fabricated expectation: the service returns whatever really moved).
  function automatic logic [31:0] stored_word(input int off);
    stored_word = (32'(off) * 32'h9E37_79B9) ^ 32'hA5A5_5A5A;
  endfunction
  function automatic logic [31:0] contender_word(input int k);
    contender_word = 32'hC0DE_0000 + 32'(k) * 32'h0101_0101;
  endfunction

  task automatic require_local_word(input int c, input int off, input logic [31:0] expected,
                                    input string why);
    logic [31:0] w;
    lsu_load(c, off, L_COMPLETED, w);
    require(w == expected, why);
  endtask

  task automatic require_local_seed(input int a, input int n, input int binding_off,
                                    input int salt, input string why);
    logic [31:0] w;
    for (int k = 0; k < n; k += 4) begin
      lsu_load(0, a + k, L_COMPLETED, w);
      require(w == seed_word(binding_off + k, salt), why);
    end
  endtask

  task automatic require_local_equal(input int a, input int b, input int n, input string why);
    logic [31:0] wa, wb;
    for (int k = 0; k < n; k += 4) begin
      lsu_load(0, a + k, L_COMPLETED, wa);
      lsu_load(0, b + k, L_COMPLETED, wb);
      require(wa == wb, why);
    end
  endtask

  task automatic require_local_unwritten(input int a, input int n, input string why);
    logic [31:0] w;
    for (int k = 0; k < n; k += 4) begin
      lsu_load(0, a + k, L_FAULTED, w);
      require(w == 32'd0, why);
    end
  endtask

  // One owner-keyed install (default owner: the live placement's triple). An
  // exact re-presentation is accepted as idempotent.
  task automatic install(input int bid, input int gen, input int size,
                         input logic r, input logic w,
                         input logic [31:0] ctx = MFE_CTX,
                         input logic [31:0] cgen = 32'(LIVE_CGEN),
                         input logic [31:0] arena = 32'(LIVE_ARENA));
    @(negedge clk);
    bindin = '{id: 32'(bid), generation: 32'(gen), size: 32'(size),
               ctx_slot: ctx, ctx_generation: cgen, arena_generation: arena,
               readable: r, writable: w};
    bind_valid = 1;
    begin : acc
      int bound;
      bound = 0;
      #1;
      while (!bind_ready && bound < 5000) begin @(negedge clk); #1; bound++; end
      require(bind_ready, "binding table install accepted");
    end
    @(posedge clk);
    @(negedge clk); bind_valid = 0;
  endtask

  // The matched local retire of one owner: the endpoint's one-cycle pulse.
  task automatic retire(input logic [31:0] ctx, input logic [31:0] cgen,
                         input logic [31:0] arena);
    @(negedge clk);
    rel_owner = '{ctx_slot: ctx, ctx_generation: cgen, arena_generation: arena};
    rel_valid = 1;
    @(posedge clk);
    @(negedge clk); rel_valid = 0;
    #1;
  endtask

  task automatic issue_prov(input int t, input logic [1:0] srck, input logic [1:0] dstk,
                            input int bid, input int bgen, input int boff, input int loff,
                            input int nbytes, input logic [31:0] cgen, input logic [31:0] arena,
                            input logic [1:0] fin, input logic [3:0] err);
    final_exp[t] = fin; err_exp[t] = err;
    issued[t] = 1; issued_count++;
    if (!prov_known(cgen, arena)) begin
      prov_cgen[prov_n] = cgen; prov_arena[prov_n] = arena; prov_n++;
    end
    @(negedge clk);
    desc = '{txn_id: 32'(t), src_kind: srck, dst_kind: dstk,
             binding_id: 32'(bid), binding_generation: 32'(bgen),
             binding_offset: 32'(boff), local_offset: 32'(loff), bytes: 32'(nbytes),
             ctx_slot: MFE_CTX, ctx_generation: cgen, arena_generation: arena,
             scope_epoch: 32'd77};
    desc_valid = 1;
    begin : acc
      int bound;
      bound = 0;
      #1;
      while (!desc_ready && bound < 20000) begin @(negedge clk); #1; bound++; end
      require(desc_ready, "bounded descriptor acceptance");
    end
    @(posedge clk);
    @(negedge clk); desc_valid = 0;
  endtask

  task automatic issue(input int t, input logic [1:0] srck, input logic [1:0] dstk,
                       input int bid, input int bgen, input int boff, input int loff,
                       input int nbytes, input logic [1:0] fin, input logic [3:0] err);
    issue_prov(t, srck, dstk, bid, bgen, boff, loff, nbytes, 32'd1, 32'd99, fin, err);
  endtask

  task automatic await_term(input int t);
    int bound;
    bound = 0;
    while (!got_term[t] && bound < 30000) begin @(negedge clk); #1; bound++; end
    require(got_term[t], "watchdog waiting for descriptor terminal");
  endtask

  task automatic drain;
    int bound;
    bound = 0;
    while ((outstanding != 0 || sent != acked || qcount != 0 || mr_valid || l_open != 0) &&
           bound < 40000) begin @(negedge clk); #1; bound++; end
    require(outstanding == 0 && sent == acked && qcount == 0 && !mr_valid && l_open == 0,
            "all real obligations closed");
  endtask

  task automatic cancel_at(input int t);
    @(negedge clk); cancel_txn = 32'(t); cancel_valid = 1;
    @(posedge clk);
    @(negedge clk); cancel_valid = 0;
  endtask

  // Wait until the engine offers a local request that is not accepted.
  task automatic wait_local_stalled;
    int bound;
    bound = 0;
    #1;
    while (!(lreq_valid && !lreq_ready) && bound < 5000) begin @(negedge clk); #1; bound++; end
    require(lreq_valid && !lreq_ready, "local request parks under withheld acceptance");
  endtask

  // One stale local response (never issued id, or a duplicate): one cycle of
  // valid on the engine's response input while the real adapter is blocked.
  task automatic inject_local_rsp(input logic [31:0] id, input logic [3:0] status,
                                  input logic [LINE_BYTES*8-1:0] data);
    @(negedge clk);
    inject_rsp = '{txn_id: id, status: status, data: data};
    inject_valid = 1;
    @(posedge clk);
    @(negedge clk); inject_valid = 0;
  endtask

  task automatic t2_cmd(input logic ob, input logic ac, input logic st, input logic rel,
                        input logic [1:0] fin);
    @(negedge clk);
    t2_obligate_valid = ob; t2_ack_valid = ac; t2_settle_valid = st;
    t2_release_valid = rel; t2_settle_final = fin;
    @(posedge clk);
    @(negedge clk);
    t2_obligate_valid = 0; t2_ack_valid = 0; t2_settle_valid = 0; t2_release_valid = 0;
  endtask

  task automatic t2_alloc(input int t);
    @(negedge clk); t2_alloc_txn = 32'(t); t2_alloc_valid = 1;
    begin : acc
      int bound;
      bound = 0;
      #1;
      while (!t2_alloc_ready && bound < 1000) begin @(negedge clk); #1; bound++; end
      require(t2_alloc_ready, "standalone tracker allocation");
      t2_slot = t2_alloc_slot;
    end
    @(posedge clk);
    @(negedge clk); t2_alloc_valid = 0;
  endtask

  task automatic poison_pulse;
    @(negedge clk); isolation_failed = 1;
    @(posedge clk);
    @(negedge clk); isolation_failed = 0;
    #1;
  endtask

  task automatic reset_pulse;
    @(negedge clk); quiescent_reset = 1;
    @(posedge clk);
    @(negedge clk); quiescent_reset = 0;
    #1;
  endtask

  task automatic t2_reset_pulse;
    @(negedge clk); t2_quiescent_reset = 1;
    @(posedge clk);
    @(negedge clk); t2_quiescent_reset = 0;
    #1;
  endtask

  initial begin : run
    int baseline, b0, id, seq0, k, n;
    logic [63:0] ls0, la0, lf0;
    logic [63:0] r0, absb;
    logic [31:0] w, race_wire_id;
    logic [LINE_BYTES*8-1:0] race_payload;
    require($value$plusargs("SERVICE=%s", endpoint), "service endpoint provided");
    request_file = $fopen({endpoint, ".req"}, "w");
    response_file = $fopen({endpoint, ".rsp"}, "r");
    require(request_file != 0 && response_file != 0, "open real service FIFOs");
    for (int t = 0; t < 1024; t++) begin
      final_exp[t] = MFE_COMPLETED; err_exp[t] = ERR_NONE;
      got_term[t] = 0; issued[t] = 0; term_count[t] = 0;
      lreq_cycle[t] = 0; lrsp_cycle[t] = 0;
      lwr[t] = 0; lok[t] = 0; ewr[t] = 0; e_seen[t] = 0; mem_acked[t] = 0; p_seen[t] = 0;
    end
    for (int c = 0; c < CONTEXT_COUNT; c++)
      for (int s = 0; s < 4096; s++) begin
        lsu_want[c][s] = 0; lsu_seen[c][s] = 0;
      end
    for (int s = 0; s < 64; s++) begin
      seg_off[s] = 0; seg_len[s] = 0; seg_wr[s] = 0;
    end
    l_open = 0; mon_t = 0; mon_sq = 0; lsu_seq = 0; prov_n = 0;
    repeat (4) @(negedge clk); rst_n = 1;

    // The real shared L1: scalar windows aliasing the Frame placement, and
    // the placement itself (live Context generation 1, arena 99).
    lsu_configure(0);
    if (PEER != 0) lsu_configure(PEER);
    place(LIVE_CGEN, LIVE_ARENA);

    // Never-written Frame bytes are not valid data: the real bank reports
    // them uninitialized to the scalar LSU.
    require_local_unwritten(0, 32, "never-written Frame bytes are uninitialized");

    install(17, 1, 4096, 1, 0);  // peer c032_src:   read-only source
    install(18, 1, 4096, 1, 1);  // peer c032_dst:   read-write destination
    install(17, 2, 4096, 1, 0);  // peer c032_gen2:  alternate generation
    // An exact re-presentation is idempotent: accepted, the table is unchanged.
    install(18, 1, 4096, 1, 1);
    require(bind_live == 4'b0111 && bind_released == 64'd0,
            "an exact re-presentation adds no entry");

    // Real bytes both directions: external read -> real local write -> LSU
    // readback; LSU-visible local bytes -> real local read -> external write
    // -> read back, with multi-segment boundaries at LINE_BYTES.
    issue(100, KIND_EXT, KIND_LOCAL, 17, 1, 96, 0, 160, MFE_COMPLETED, ERR_NONE);
    await_term(100); drain();
    require(sent == 3, "multi-segment inbound read count");
    require(seg_off[0] == 96 && seg_len[0] == 64 && !seg_wr[0], "segment 0 bounds");
    require(seg_off[1] == 160 && seg_len[1] == 64, "segment 1 bounds");
    require(seg_off[2] == 224 && seg_len[2] == 32, "tail segment bounds");
    require(lsent_c == 64'd3 && lrsps_c == 64'd3, "one real local write per inbound segment");
    require_local_seed(0, 160, 96, 0, "inbound bytes are the real service bytes");

    ack_enable = 0;
    issue(101, KIND_LOCAL, KIND_EXT, 18, 1, 32, 0, 160, MFE_COMPLETED, ERR_NONE);
    repeat (20) @(negedge clk);
    ack_enable = 1;
    await_term(101); drain();
    require(sent == 6, "multi-segment outbound write count");
    require(seg_wr[3] && seg_wr[4] && seg_wr[5], "outbound legs are writes");
    require(seg_off[3] == 32 && seg_off[4] == 96 && seg_off[5] == 160,
            "write segment offsets");
    require(seg_len[3] == 64 && seg_len[4] == 64 && seg_len[5] == 32,
            "write segment lengths");
    require(lsent_c == 64'd6, "one real local read per outbound segment");

    issue(102, KIND_EXT, KIND_LOCAL, 18, 1, 32, 512, 160, MFE_COMPLETED, ERR_NONE);
    await_term(102); drain();
    require_local_equal(0, 512, 160, "read-back equals the bytes written");
    require_local_seed(512, 160, 96, 0, "written bytes are the bytes actually read");

    // Scalar LSU stores seed the Frame; the MFE must carry exactly those
    // bank bytes to its external write (the engine holds no copy of them).
    for (k = 0; k < 16; k++) lsu_store(0, 160 + 4 * k, stored_word(160 + 4 * k));
    for (k = 0; k < 16; k++)
      require_local_word(0, 160 + 4 * k, stored_word(160 + 4 * k),
                         "scalar stores are readable before the MFE reads them");
    lsu_capture = 1;
    issue(140, KIND_LOCAL, KIND_EXT, 18, 1, 1024, 160, 64, MFE_COMPLETED, ERR_NONE);
    await_term(140); drain();
    lsu_capture = 0;
    require(lsu_wire != 0, "the LSU-seeded outbound write reached the service");
    for (k = 0; k < 16; k++)
      require(lsu_payload[32*k +: 32] == stored_word(160 + 4 * k),
              "outbound payload is the scalar LSU store");
    $display("C032_LSU_WRITE wire=%0d offset=%0d bytes=%s", lsu_wire, 1024, lsu_hex);
    issue(141, KIND_EXT, KIND_LOCAL, 18, 1, 1024, 224, 64, MFE_COMPLETED, ERR_NONE);
    await_term(141); drain();
    require_local_equal(160, 224, 64, "external bytes read back equal the LSU-stored bytes");

    // Authorize faults: per-field violation, zero external requests and zero
    // local requests.
    baseline = sent; ls0 = lsent_c;
    issue(103, KIND_LOCAL, KIND_EXT, 17, 1, 0, 0, 64, MFE_FAULTED, ERR_PERMISSION);
    await_term(103);
    issue(104, KIND_EXT, KIND_LOCAL, 17, 1, 4090, 0, 100, MFE_FAULTED, ERR_RANGE);
    await_term(104);
    issue(105, KIND_EXT, KIND_LOCAL, 17, 3, 0, 0, 64, MFE_FAULTED, ERR_BINDING);
    await_term(105);
    issue(106, KIND_LOCAL, KIND_LOCAL, 18, 1, 0, 0, 64, MFE_FAULTED, ERR_KIND);
    await_term(106);
    issue(107, KIND_EXT, KIND_EXT, 18, 1, 0, 0, 64, MFE_FAULTED, ERR_KIND);
    await_term(107);
    issue(108, KIND_EXT, KIND_LOCAL, 17, 1, 0, 1000, 100, MFE_FAULTED, ERR_RANGE);
    await_term(108);
    drain();
    require(sent == baseline, "authorization faults issue zero external requests");
    require(lsent_c == ls0, "authorization faults issue zero local requests");
    require(absorbed_c == 64'd0, "faulted transactions absorb nothing");

    // Cancel landing on an accepted write leg: the effect happened, so the
    // transaction reports COMPLETED after that write's ACK and stops there.
    deliver = 0; baseline = sent;
    issue(110, KIND_LOCAL, KIND_EXT, 18, 1, 2048, 0, 128, MFE_COMPLETED, ERR_NONE);
    while (sent == baseline) @(negedge clk);
    cancel_at(110);
    b0 = sent;
    deliver = 1;
    await_term(110); drain();
    require(b0 == baseline + 1, "cancelled outbound transaction stops after its accepted write");

    // The accepted write's effect is readable from the destination binding.
    issue(111, KIND_EXT, KIND_LOCAL, 18, 1, 2048, 640, 64, MFE_COMPLETED, ERR_NONE);
    await_term(111); drain();
    require_local_equal(0, 640, 64, "accepted write effect is readable");

    // Cancel before any write leg is accepted: ISOLATED, zero writes issued.
    // The outbound segment's local read was already accepted and runs to its
    // completion; the external write is retracted before any handshake.
    request_enable = 0; baseline = sent; ls0 = lsent_c;
    issue(112, KIND_LOCAL, KIND_EXT, 18, 1, 3000, 0, 64, MFE_ISOLATED, ERR_NONE);
    begin : park
      int bound;
      bound = 0;
      while (!mem_valid && bound < 5000) begin @(negedge clk); bound++; end
      require(mem_valid && !mem_ready, "outbound request parks under withheld acceptance");
    end
    cancel_at(112);
    await_term(112);
    require(sent == baseline, "isolated outbound transaction issued zero writes");
    request_enable = 1; drain();
    require(lsent_c == ls0 + 64'd1 && lrsps_c == lsent_c && lretr_c == 64'd0,
            "the retracted segment's accepted local read completed exactly once");

    // Cancel parked between segments (request accepted+ACKed, next segment
    // not yet granted). Outbound with a completed write leg must settle
    // COMPLETED (the effect is bound); inbound is retractable and settles
    // ISOLATED. The mark is observed in S_SEGMENT after the parked ACK.
    ack_enable = 0;
    issue(116, KIND_LOCAL, KIND_EXT, 18, 1, 3200, 0, 128, MFE_COMPLETED, ERR_NONE);
    begin : parkseg
      int bound;
      bound = 0;
      while (!ack_valid && bound < 5000) begin @(negedge clk); bound++; end
      require(ack_valid, "first leg terminal ACK parks under backpressure");
    end
    cancel_at(116);
    ack_enable = 1;
    await_term(116); drain();
    require(term_count[116] == 1, "mid-segment outbound cancel settles once");

    ack_enable = 0;
    issue(117, KIND_EXT, KIND_LOCAL, 17, 1, 1024, 704, 128, MFE_ISOLATED, ERR_NONE);
    begin : parkseg2
      int bound;
      bound = 0;
      while (!ack_valid && bound < 5000) begin @(negedge clk); bound++; end
      require(ack_valid, "first inbound leg terminal ACK parks");
    end
    cancel_at(117);
    ack_enable = 1;
    await_term(117); drain();
    require(term_count[117] == 1, "mid-segment inbound cancel settles once");
    // Physical partial visibility: the segment delivered before the mark is
    // in the bank, the segment after it never touched the local port.
    require_local_seed(704, 64, 1024, 0, "the segment delivered before the cancel is visible");
    require_local_unwritten(768, 64, "the segment after the cancel delivered nothing");

    // Cancelled inbound step: the late response is absorbed, nothing delivered.
    deliver = 0; baseline = sent; absb = absorbed_c; ls0 = lsent_c;
    issue(113, KIND_EXT, KIND_LOCAL, 17, 1, 512, 0, 128, MFE_ISOLATED, ERR_NONE);
    while (sent == baseline) @(negedge clk);
    cancel_at(113);
    deliver = 1;
    await_term(113); drain();
    require(absorbed_c == absb + 64'd1, "cancelled inbound response absorbed exactly once");
    require(lsent_c == ls0, "an absorbed response issues no local request");
    require_local_seed(0, 128, 96, 0, "absorbed response delivers no local bytes");

    // Same-edge cancel and local completion: exactly one terminal, the
    // completion wins. The adapter's response is held until the cancel edge.
    deliver = 0; baseline = sent;
    issue(115, KIND_EXT, KIND_LOCAL, 17, 1, 800, 896, 64, MFE_COMPLETED, ERR_NONE);
    while (sent == baseline) @(negedge clk);
    @(negedge clk); deliver = 1;
    while (l_open == 0) @(negedge clk);
    id = l_open;
    rsp_hold = 1;
    while (!port_rsp_valid) @(negedge clk);
    repeat (3) @(negedge clk);
    require(!(ack_valid && ack.txn_id == 32'(id)), "no TERMINAL_ACK while the local completion is held");
    race_wire_id = 32'(id);
    @(negedge clk); cancel_txn = 32'd115; cancel_valid = 1; rsp_hold = 0;
    #1;
    require(lrsp_valid && lrsp_ready && lrsp.status == 4'd0,
            "cancel coincides with the local completion");
    race_payload = lrsp.data;
    @(posedge clk);
    @(negedge clk); cancel_valid = 0;
    await_term(115); drain();
    require(term_count[115] == 1 && last_terminal.txn_id == 115,
            "same-edge cancel and completion settle once");
    require_local_seed(896, LINE_BYTES, 800, 0, "same-edge completion delivered the response bytes");
    $display("C032_INBOUND_RACE wire=%0d local_final=%0d payload=%h",
             race_wire_id, last_terminal.final_state, race_payload);

    // Transport fault on the external leg: FAULTED, never ISOLATED.
    fault_next = 1;
    issue(114, KIND_EXT, KIND_LOCAL, 17, 1, 700, 0, 64, MFE_FAULTED, ERR_MEMORY);
    await_term(114); drain();
    require_local_seed(0, 64, 96, 0, "faulted response delivers no local bytes");

    // Injected tracker protocol violations are refused with distinct codes.
    t2_alloc(500);
    require(!t2_free[t2_slot] && t2_live[t2_slot] && !t2_settled[t2_slot] &&
            !t2_marked[t2_slot] && !t2_acks_open[t2_slot], "tracker entry live");
    t2_cmd(1, 0, 0, 0, MFE_COMPLETED);
    require(t2_acks_open[t2_slot], "wire obligation tracked open");
    t2_cmd(0, 0, 1, 0, MFE_COMPLETED);
    require(t2_settled[t2_slot] && t2_term_valid && t2_term_txn == 32'd500 &&
            t2_term_final == MFE_COMPLETED && t2_term_err == ERR_NONE,
            "settled terminal carries txn and final state");
    @(negedge clk);  // let the parked terminal reach its consumer
    require(t2_terminals == 64'd1 && !t2_term_valid, "single terminal emitted");
    r0 = t2_refused;
    t2_cmd(0, 0, 1, 0, MFE_COMPLETED);
    require(t2_refused == r0 + 64'd1 && t2_err == ERR_DUPLICATE_TERMINAL && t2_inv,
            "duplicate terminal refused");
    require(t2_terminals == 64'd1, "refused settle emits no second terminal");
    r0 = t2_refused;
    t2_cmd(0, 0, 0, 1, MFE_COMPLETED);
    require(t2_refused == r0 + 64'd1 && t2_err == ERR_RELEASE_WITHOUT_ACK,
            "release without ACK refused");
    t2_cmd(0, 1, 0, 0, MFE_COMPLETED);
    t2_cmd(0, 0, 0, 1, MFE_COMPLETED);
    r0 = t2_refused;
    t2_cmd(0, 0, 0, 1, MFE_COMPLETED);
    require(t2_refused == r0 + 64'd1 && t2_err == ERR_DUPLICATE_RELEASE,
            "duplicate release refused");
    r0 = t2_refused;
    t2_cmd(0, 0, 1, 0, MFE_COMPLETED);
    require(t2_refused == r0 + 64'd1 && t2_err == ERR_TERMINAL_AFTER_RELEASE,
            "terminal after release refused");
    require(t2_poisoned, "refused commands poison the tracker");
    @(negedge clk); t2_alloc_txn = 32'd502; t2_alloc_valid = 1; #1;
    repeat (4) begin
      @(negedge clk); #1;
      require(!t2_alloc_ready, "poison refuses new tracker entries");
    end
    @(negedge clk); t2_alloc_valid = 0;
    t2_reset_pulse;
    require(!t2_poisoned, "quiescent reset clears tracker poison");
    t2_alloc(501);
    t2_cmd(1, 0, 0, 0, MFE_COMPLETED);
    r0 = t2_refused;
    t2_cmd(0, 0, 0, 1, MFE_COMPLETED);
    require(t2_refused == r0 + 64'd1 && t2_err == ERR_RELEASE_EARLY,
            "release before terminal refused");
    t2_cmd(0, 0, 1, 0, MFE_COMPLETED);
    t2_cmd(0, 1, 0, 0, MFE_COMPLETED);
    t2_cmd(0, 0, 0, 1, MFE_COMPLETED);
    require(t2_terminals == 64'd2 && t2_free == '1 && !t2_term_valid,
            "both injected transactions settled once and closed");

    // Poison refuses new engine starts until a quiescent reset clears it.
    poison_pulse;
    require(poisoned, "isolation failure poisons the engine");
    @(negedge clk);
    desc = '{txn_id: 32'd119, src_kind: KIND_EXT, dst_kind: KIND_LOCAL,
             binding_id: 32'd17, binding_generation: 32'd1, binding_offset: 32'd256,
             local_offset: 32'd256, bytes: 32'd64,
             ctx_slot: MFE_CTX, ctx_generation: 32'd1, arena_generation: 32'd99,
             scope_epoch: 32'd77};
    desc_valid = 1; #1;
    repeat (8) begin
      @(negedge clk); #1;
      require(!desc_ready, "poison refuses new starts");
    end
    @(negedge clk); desc_valid = 0;
    reset_pulse;
    require(!poisoned, "quiescent reset clears poison when idle");
    term_ready = 0;
    issue(120, KIND_EXT, KIND_LOCAL, 17, 1, 0, 256, 64, MFE_COMPLETED, ERR_NONE);
    begin : parkterm
      int bound;
      bound = 0;
      while (!term_valid && bound < 5000) begin @(negedge clk); bound++; end
      require(term_valid, "terminal parks under consumer backpressure");
    end
    repeat (10) @(negedge clk);
    term_ready = 1;
    await_term(120); drain();

    // A live transaction survives poison; the reset is refused until closure.
    deliver = 0; baseline = sent;
    issue(121, KIND_EXT, KIND_LOCAL, 17, 1, 640, 768, 64, MFE_COMPLETED, ERR_NONE);
    while (sent == baseline) @(negedge clk);
    poison_pulse;
    require(poisoned, "poison set while a transaction is live");
    reset_pulse;
    require(poisoned && dut_err == ERR_RESET, "reset refused while not quiescent");
    deliver = 1;
    await_term(121); drain();
    reset_pulse;
    require(!poisoned, "reset clears poison after quiescence");

    // Both responses are real MemoryService replies. Return B first, stall
    // its ACK, then return A. Each response still has to complete its own
    // real local write; the ack_held monitor covers the release edge: neither
    // valid nor the complete ACK may change before fire.
    begin : reordered_acks
      logic [31:0] older, younger;
      int first_ack, bound;
      first_ack = acked; r0 = rsps_c;
      deliver = 0; ack_enable = 0;
      issue(122, KIND_EXT, KIND_LOCAL, 17, 1, 1536, 928, 8, MFE_COMPLETED, ERR_NONE);
      issue(123, KIND_EXT, KIND_LOCAL, 17, 1, 1600, 944, 8, MFE_COMPLETED, ERR_NONE);
      for (bound = 0; qcount < 2 && bound < 200; bound++) @(negedge clk);
      require(qcount == 2, "both independent read responses are queued");
      older = queued[qhead].txn_id;
      younger = queued[(qhead + 1) % $size(queued)].txn_id;
      require(older < younger, "responses have distinct ordered wire IDs");

      younger_only = 1; deliver = 1;
      for (bound = 0; !ack_valid && bound < 200; bound++) @(negedge clk);
      require(ack_valid && ack.txn_id == younger, "younger ACK offered first");
      @(negedge clk); younger_only = 0;
      for (bound = 0; rsps_c < r0 + 2 && bound < 200; bound++) @(negedge clk);
      require(rsps_c == r0 + 2 && acked == first_ack, "both responses accepted without any ACK fire");
      for (bound = 0; lrsp_cycle[int'(older)] == 0 && bound < 200; bound++) @(negedge clk);
      require(lrsp_cycle[int'(older)] != 0, "older local write completes while the younger ACK is held");
      repeat (2) @(negedge clk);
      require(ack_valid && ack.txn_id == younger, "younger ACK still offered before release");
      ack_enable = 1;
      @(posedge clk);
      require(ack_valid && ack_ready && ack.txn_id == younger, "first ACK fire consumes the stalled ID");
      @(negedge clk);
      for (bound = 0; !ack_valid && bound < 200; bound++) @(negedge clk);
      require(ack_valid && ack_ready && ack.txn_id == older, "older ACK served next");
      await_term(122); await_term(123); drain();
      require(acked == first_ack + 2, "each reordered wire obligation closed exactly once");
      require_local_seed(928, 8, 1536, 0, "older response reached its own local destination");
      require_local_seed(944, 8, 1600, 0, "younger response reached its own local destination");
    end

    // ---- cancel while an ACCEPTED local write runs: it finishes, stays
    // visible, and the cancelled transaction still reports ISOLATED ----
    la0 = lretr_c; absb = absorbed_c;
    issue(124, KIND_EXT, KIND_LOCAL, 17, 1, 2304, 320, 64, MFE_ISOLATED, ERR_NONE);
    while (l_open == 0) @(negedge clk);
    id = l_open;
    cancel_at(124);
    await_term(124); drain();
    require(lrsp_cycle[id] != 0 && lwr[id] && lok[id],
            "the accepted local write ran to its real completion");
    require(lretr_c == la0 && absorbed_c == absb,
            "an accepted local write is neither retracted nor absorbed");
    require_local_seed(320, 64, 2304, 0, "the accepted local write is visible after the cancel");

    // ---- cancel while an ACCEPTED local read runs: it finishes, its bytes
    // are dropped and no external write is issued ----
    for (k = 0; k < 16; k++) lsu_store(0, 384 + 4 * k, stored_word(384 + 4 * k));
    baseline = sent; la0 = lretr_c;
    issue(125, KIND_LOCAL, KIND_EXT, 18, 1, 2560, 384, 64, MFE_ISOLATED, ERR_NONE);
    while (l_open == 0) @(negedge clk);
    id = l_open;
    cancel_at(125);
    await_term(125); drain();
    require(lrsp_cycle[id] != 0 && !lwr[id] && lok[id],
            "the accepted local read ran to its real completion");
    require(sent == baseline && lretr_c == la0,
            "a cancelled accepted local read issues no external write");

    // ---- local request stalled under withheld acceptance, then retracted
    // by a cancel before any handshake (inbound: absorbed; outbound: never
    // issued) ----
    req_stall = 1; la0 = lretr_c; absb = absorbed_c; baseline = sent;
    issue(126, KIND_EXT, KIND_LOCAL, 17, 1, 2368, 448, 64, MFE_ISOLATED, ERR_NONE);
    wait_local_stalled;
    id = int'(lreq.txn_id);
    require(lreq.write, "an inbound local leg is a write");
    for (k = 0; k < LINE_BYTES; k++)
      require(lreq.data[k*8 +: 8] == 8'((2368 + k) * 17 + ((2368 + k) / 64) * 13 + 3),
              "the stalled local write carries the real external bytes");
    require(!(ack_valid && ack.txn_id == 32'(id)),
            "no TERMINAL_ACK for a local write that was never accepted");
    retract_parent = 32'd126; retract_wire = 32'(id);
    cancel_at(126);
    await_term(126);
    req_stall = 0; drain();
    require(lretr_c == la0 + 64'd1 && absorbed_c == absb + 64'd1,
            "the stalled local write was retracted and its bytes absorbed once");
    require(lreq_cycle[id] == 0, "a retracted local write was never accepted");
    require(withdrawn_wire == 32'(id), "the exact cancelled write offer withdrew");
    retract_parent = 0; retract_wire = 0;
    require_local_unwritten(448, 64, "a retracted local write stored nothing");

    req_stall = 1; la0 = lretr_c; baseline = sent;
    issue(127, KIND_LOCAL, KIND_EXT, 18, 1, 2624, 512, 64, MFE_ISOLATED, ERR_NONE);
    wait_local_stalled;
    require(!lreq.write && lreq.data == '0, "an outbound local leg is a read without payload");
    id = int'(lreq.txn_id);
    retract_parent = 32'd127; retract_wire = 32'(id);
    cancel_at(127);
    await_term(127);
    req_stall = 0; drain();
    require(sent == baseline && lretr_c == la0 + 64'd1,
            "the stalled local read was retracted with zero external requests");
    require(withdrawn_wire == 32'(id) && lreq_cycle[id] == 0,
            "the exact cancelled read offer withdrew before acceptance");
    retract_parent = 0; retract_wire = 0;

    // ---- local request stalled, then accepted and completed normally ----
    req_stall = 1;
    issue(128, KIND_LOCAL, KIND_EXT, 18, 1, 2688, 576, 64, MFE_COMPLETED, ERR_NONE);
    wait_local_stalled;
    repeat (4) @(negedge clk);
    req_stall = 0;
    await_term(128); drain();

    // ---- adapter response held: nothing completes before its handshake ----
    issue(129, KIND_EXT, KIND_LOCAL, 17, 1, 2432, 672, 64, MFE_COMPLETED, ERR_NONE);
    while (l_open == 0) @(negedge clk);
    id = l_open;
    rsp_hold = 1;
    while (!port_rsp_valid) @(negedge clk);
    repeat (4) @(negedge clk);
    require(!(ack_valid && ack.txn_id == 32'(id)), "no TERMINAL_ACK while the local completion is held");
    rsp_hold = 0;
    await_term(129); drain();
    require_local_seed(672, 64, 2432, 0, "the held local completion delivered its bytes once");

    // ---- stale local responses: a never-issued id while a real read is
    // outstanding, and a duplicate after a real write completed ----
    for (k = 0; k < 16; k++) lsu_store(0, 736 + 4 * k, stored_word(736 + 4 * k));
    lsu_capture = 1; lsu_wire = 0;
    issue(132, KIND_LOCAL, KIND_EXT, 18, 1, 2752, 736, 64, MFE_COMPLETED, ERR_NONE);
    while (l_open == 0) @(negedge clk);
    inject_local_rsp(32'h7FFF_0001, 4'd0, {LINE_BYTES{8'hDE}});
    await_term(132); drain();
    lsu_capture = 0;
    require(lsu_wire != 0, "the outbound write after a stale response reached the service");
    for (k = 0; k < 16; k++)
      require(lsu_payload[32*k +: 32] == stored_word(736 + 4 * k),
              "a stale response never supplies bytes");

    issue(133, KIND_EXT, KIND_LOCAL, 17, 1, 2496, 800, 64, MFE_COMPLETED, ERR_NONE);
    while (l_open == 0) @(negedge clk);
    id = l_open;
    await_term(133); drain();
    inject_local_rsp(32'(id), 4'd0, {LINE_BYTES{8'hAD}});
    repeat (4) @(negedge clk);
    require(outstanding == 0 && lstale_c == 64'd2, "both stale responses were consumed as stale");
    require_local_seed(800, 64, 2496, 0, "a duplicate stale response overwrote nothing");

    // ---- stale Context / arena generation against the real byte path ----
    // The owner-keyed table refuses a descriptor whose provenance owns no
    // entry before any leg; an entry whose owner generation the installed
    // placement no longer holds still authorizes, and the REAL local leg
    // then judges the placement (two independent layers).
    baseline = sent; lf0 = lfault_c; ls0 = lsent_c;
    issue_prov(134, KIND_LOCAL, KIND_EXT, 18, 1, 2816, 896, 64, 32'd7, 32'd99,
               MFE_FAULTED, ERR_BINDING);
    await_term(134); drain();
    require(sent == baseline && lsent_c == ls0 && lfault_c == lf0,
            "a stale Context generation owns no entry: zero external and zero local requests");
    issue_prov(136, KIND_LOCAL, KIND_EXT, 18, 1, 2880, 128, 64, 32'd1, 32'd98,
               MFE_FAULTED, ERR_BINDING);
    await_term(136); drain();
    require(sent == baseline && lsent_c == ls0 && lfault_c == lf0,
            "a stale arena generation owns no entry: zero requests");
    // The placement moves to generation 2 while the generation-1 entries
    // are live: the descriptor still names its entry, so AUTHORIZE passes and
    // the REAL local leg judges the placement (one local placement fault).
    place(64'd2, LIVE_ARENA);
    issue(137, KIND_LOCAL, KIND_EXT, 18, 1, 2944, 128, 64, MFE_FAULTED, ERR_BINDING);
    await_term(137); drain();
    require(sent == baseline && lsent_c == ls0 + 64'd1 && lfault_c == lf0 + 64'd1,
            "the previous Context generation is stale on the local leg once the placement moved");
    // The previous Task's matched local retire releases exactly its three
    // generation-1 entries without any reset.
    retire(MFE_CTX, 32'(LIVE_CGEN), 32'(LIVE_ARENA));
    require(bind_live == '0 && bind_released == 64'd3 && bind_refused == 64'd0,
            "a matched retire released exactly the previous owner's three entries");
    // The relaunched generation installs its entry while the placement is
    // brought back to generation 1: the table authorizes the inbound read,
    // the wire leg completes, and the local write is refused by the
    // placement; the wire obligation still closes, FAULTED.
    install(17, 1, 4096, 1, 0, MFE_CTX, 32'd2, 32'(LIVE_ARENA));
    require(bind_live == 4'b0001, "the relaunched owner's entry took the lowest place");
    place(LIVE_CGEN, LIVE_ARENA);
    issue_prov(135, KIND_EXT, KIND_LOCAL, 17, 1, 2176, 960, 64, 32'd2, 32'd99,
               MFE_FAULTED, ERR_BINDING);
    await_term(135); drain();
    require(sent == baseline + 1 && lsent_c == ls0 + 64'd2 && lfault_c == lf0 + 64'd2,
            "an inbound read of a generation the placement does not hold closes its wire leg and faults locally");
    require_local_unwritten(960, 64, "a refused local write stored nothing");
    // The placement moves to generation 2: binding 18 has no generation-2
    // entry, so the relaunched generation cannot use the previous Task's.
    place(64'd2, LIVE_ARENA);
    issue_prov(139, KIND_LOCAL, KIND_EXT, 18, 1, 3008, 128, 64, 32'd2, 32'd99,
               MFE_FAULTED, ERR_BINDING);
    await_term(139); drain();
    require(sent == baseline + 1 && lsent_c == ls0 + 64'd2 && lfault_c == lf0 + 64'd2,
            "a relaunched generation cannot use the previous Task's entries");
    // The relaunch completes its entries and real bytes move again.
    install(18, 1, 4096, 1, 1, MFE_CTX, 32'd2, 32'(LIVE_ARENA));
    issue_prov(138, KIND_LOCAL, KIND_EXT, 18, 1, 3008, 128, 64, 32'd2, 32'd99,
               MFE_COMPLETED, ERR_NONE);
    await_term(138); drain();
    require(sent == baseline + 2, "the relaunched Task's entry moves real bytes");
    retire(MFE_CTX, 32'd2, 32'(LIVE_ARENA));
    require(bind_live == '0 && bind_released == 64'd5,
            "the generation-2 owner's two entries were released with it");
    // Back to the generation-1 placement and entries for the rest of the bench.
    place(LIVE_CGEN, LIVE_ARENA);
    install(17, 1, 4096, 1, 0);
    install(18, 1, 4096, 1, 1);
    install(17, 2, 4096, 1, 0);

    // ---- never-written Frame bytes: uninitialized for an MFE outbound read
    // until the scalar LSU writes them ----
    issue(150, KIND_LOCAL, KIND_EXT, 18, 1, 3072, 968, 8, MFE_FAULTED, ERR_UNINITIALIZED);
    await_term(150); drain();
    require(sent == baseline + 2 && lfault_c == lf0 + 64'd3,
            "an outbound read of never-written bytes faults with zero external requests");
    for (k = 0; k < 2; k++) lsu_store(0, 968 + 4 * k, stored_word(968 + 4 * k));
    lsu_capture = 1; lsu_wire = 0;
    issue(151, KIND_LOCAL, KIND_EXT, 18, 1, 3072, 968, 8, MFE_COMPLETED, ERR_NONE);
    await_term(151); drain();
    lsu_capture = 0;
    require(lsu_wire != 0, "the outbound write of freshly stored bytes reached the service");
    for (k = 0; k < 2; k++)
      require(lsu_payload[32*k +: 32] == stored_word(968 + 4 * k),
              "once the scalar LSU wrote them the same bytes move");

    // ---- bank contention: the MFE write is accepted behind scalar stores
    // of the same bank (Frame bytes 128..192), other traffic keeps running ----
    seq0 = lsu_seq;
    for (k = 0; k < 16; k++) begin
      lsu_expect(PEER, L_COMPLETED, L_ERR_NONE);
      lsu_send(PEER, 1'b1, 160 + 4 * (k % 8), contender_word(k));
    end
    contend_watch = 1;
    issue(160, KIND_EXT, KIND_LOCAL, 17, 1, 2816, 128, 32, MFE_COMPLETED, ERR_NONE);
    for (k = 0; k < 16; k++) lsu_wait(PEER, seq0 + k, w);
    await_term(160); drain();
    require(!contend_watch, "the contended local write was observed behind scalar traffic");
    require_local_seed(128, 32, 2816, 0, "the contended MFE write is intact");
    for (k = 8; k < 16; k++)
      require_local_word(PEER, 160 + 4 * (k % 8), contender_word(k),
                         "the contended scalar stores are intact");
    if (PEER != 0)
      require_local_word(PEER, 128, seed_word(2816, 0),
                         "another Context's scalar load sees the same shared bytes");

    // the last owner's matched retire closes the table
    retire(MFE_CTX, 32'(LIVE_CGEN), 32'(LIVE_ARENA));
    // Ledger closure.
    drain();
    n = 0;
    for (int t = 0; t < 1024; t++) if (mem_acked[t]) n++;
    require(stale_c == 64'd0, "no stale external responses");
    require(rsps_c == sent_c && acks_c == sent_c, "one response and one ACK per request");
    require(64'(sent) == sent_c && 64'(acked) == acks_c,
            "bench and engine agree on wire traffic");
    require(trk_terminals == 64'(issued_count), "one terminal per accepted descriptor");
    for (int t = 0; t < 1024; t++)
      if (issued[t]) require(term_count[t] == 1, "exactly one terminal per issued txn");
    // Shared-L1 closure: every leg accounted for and every reference released.
    require(lsent_c == lrsps_c - lstale_c, "one response per accepted local request");
    require(lstale_c == 64'd2 && lretr_c == 64'd2 && lfault_c == 64'd3,
            "stale, retracted and faulted local legs are counted exactly");
    require(port_acc == port_term && port_term == lsent_c,
            "the adapter closed every local request the engine issued");
    require(port_fault == lfault_c && port_stale == 64'd2,
            "the engine and the adapter agree on three faults, two of them placement faults");
    require(spm_acc[0] == lsent_c - port_stale,
            "every local request reached the bank except the placement faults");
    require(bind_live == '0 && bind_released == 64'd8 && bind_refused == 64'd0 &&
            !bind_conflict,
            "every installed entry was released by its owner's retire, none refused");
    require(lsu_accepted[0] == lsu_terminal[0] && lsu_outstanding[0] == 0 &&
            lsu_stale[0] == 64'd0, "scalar LSU ledger closed");
    require(lsu_accepted[PEER] == lsu_terminal[PEER] && lsu_outstanding[PEER] == 0 &&
            lsu_stale[PEER] == 64'd0, "contender LSU ledger closed");
    require(bank_busy == '0 && bank_profile == 0 && lsu_wait_mshr[0] == 64'd0,
            "no bank holder left");
    $fdisplay(request_file, "D"); $fflush(request_file);
    scan_status = $fscanf(response_file, "%h", service_status);
    require(scan_status == 1 && service_status == 32'd0, "MemoryService zero leaks");
    $display("C032_PASS tb_mfe_top contexts=%0d checks=%0d external=%0d terminals=%0d absorbed=%0d",
             CONTEXT_COUNT, checks, sent, acked, absorbed_c);
    $display("C032_LOCAL sent=%0d rsps=%0d stale=%0d fault=%0d retracted=%0d wire_acked=%0d",
             lsent_c, lrsps_c, lstale_c, lfault_c, lretr_c, n);
    $display("C032_BIND released=%0d refused=%0d live=%0d", bind_released, bind_refused, bind_live);
    $fclose(request_file); $fclose(response_file); $finish;
  end

  initial begin
    #200_000_000;
    $fatal(1, "C032_ASSERT tb_mfe_top watchdog");
  end
endmodule
